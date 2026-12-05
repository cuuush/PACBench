"""Reserve a bounded request before dispatch and settle it using recorded upstream usage."""
from __future__ import annotations

import contextlib
from collections import Counter
from contextlib import closing
import json
import math
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .budget_ledger import Ledger
from .openrouter_route import ENDPOINT, MODEL, PROVIDER, with_route
from .receipt_costs import read_frames, safe_response_metadata


def response_validation(events, complete):
    pieces, reasons, errors = [], [], []
    for event in events:
        if event.get('error') is not None:
            errors.append('upstream_error')
        choices = event.get('choices', [])
        if not isinstance(choices, list):
            errors.append('malformed_choices')
            continue
        for choice in choices:
            if not isinstance(choice, dict):
                errors.append('malformed_choice')
                continue
            if choice.get('error') is not None:
                errors.append('choice_error')
            reason = choice.get('finish_reason')
            if reason is not None:
                reasons.append(reason if reason in ('stop', 'length', 'tool_calls', 'content_filter',
                                                     'function_call', 'error') else 'unknown')
            message = choice.get('message', choice.get('delta', {}))
            if not isinstance(message, dict):
                errors.append('malformed_message')
                continue
            content = message.get('content')
            if isinstance(content, str):
                pieces.append(content)
    return {'body_complete': complete, 'envelope_errors': errors, 'finish_reasons': reasons,
            'assistant_nonwhitespace_characters': len(''.join(pieces).strip())}


class BudgetRefused(ValueError):
    pass

class AuthBlocked(ValueError):
    pass


class ProjectClosed(ValueError):
    pass


def _money(value):
    if isinstance(value, bool):
        raise ValueError('invalid monetary value')
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError('invalid monetary value') from None
    if not result.is_finite() or result < 0:
        raise ValueError('invalid monetary value')
    return result


def _price_float(value):
    exact = _money(value)
    result = float(exact)
    if not math.isfinite(result):
        raise ValueError('invalid price')
    if Decimal(str(result)) > exact:
        result = math.nextafter(result, 0.0)
    return result


class Budget:
    """Reserve before dispatch and settle independently in durable transactions."""
    def __init__(self, path, *, cap, context_tokens, prompt_per_million,
                 completion_per_million, max_completion_tokens, new_run=False, shared_context=False):
        self.path = Path(path)
        if not isinstance(context_tokens, int) or isinstance(context_tokens, bool) or context_tokens <= 0:
            raise ValueError('invalid context length')
        if not isinstance(max_completion_tokens, int) or isinstance(max_completion_tokens, bool) or max_completion_tokens <= 0:
            raise ValueError('invalid completion limit')
        self.config = {'cap': str(_money(cap)), 'context_tokens': context_tokens,
                       'prompt_per_million': str(_money(prompt_per_million)),
                       'completion_per_million': str(_money(completion_per_million)),
                       'max_completion_tokens': max_completion_tokens,
                       'model': MODEL, 'endpoint': ENDPOINT}
        if shared_context:
            self.config['shared_context'] = True
        if _money(cap) <= 0:
            raise ValueError('positive explicit spending cap required')
        if _money(prompt_per_million) <= 0 or _money(completion_per_million) <= 0:
            raise ValueError('positive explicit input and output price ceilings required')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._run_owned = new_run
        self._input_traces = {}
        self._trace_lock = threading.Lock()
        self._dispatch = threading.local()
        self._settled = threading.Condition()
        self._active = Counter()  # Unsettled reservations by project.
        self._waiting_bounds = set()
        self._closed_projects = {}
        self.ledger = Ledger(self.path, self.config, new_run=new_run)

    def finish_projects(self, projects):
        """Close admission after native shutdown and settle requests already sent for this arm."""
        projects = frozenset(projects)
        with self._settled:
            for project in projects:
                self._closed_projects.setdefault(project, 'provider_finished')
            self._settled.notify_all()
            self._settled.wait_for(lambda: self._active.keys().isdisjoint(projects))

    @contextlib.contextmanager
    def input_trace(self, project, arm):
        if not self._run_owned or not re.fullmatch(r'[a-z0-9][a-z0-9_.-]{0,56}-driver', project):
            raise ValueError('API input observer requires a run-owned Hermes driver project')
        fd = os.open(arm, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with self._trace_lock:
                if project in self._input_traces:
                    raise ValueError('API input observer is already bound for this driver project')
                self._input_traces[project] = fd
            try:
                yield
            finally:
                with self._trace_lock:
                    del self._input_traces[project]
        finally:
            os.close(fd)

    def claim_dispatch(self, request):
        """Consume the sending thread's reservation for these exact request bytes."""
        if not self._run_owned or getattr(self._dispatch, 'request', None) is not request:
            raise RuntimeError('A durable run-owned reservation is required before inference')
        del self._dispatch.request

    def request(self, project, body, send, *, peer_ports=None, abandoned=None):
        if body.get('n', 1) not in (None, 1) or body.get('modalities') not in (None, ['text']):
            raise ValueError('unsupported paid feature')
        if any(k in body for k in ('audio', 'prediction', 'service_tier', 'web_search_options', 'max_output_tokens')):
            raise ValueError('unsupported paid feature')
        if any(not isinstance(tool, dict) or tool.get('type') != 'function' for tool in body.get('tools', [])):
            raise ValueError('only function tools are supported')
        for msg in body.get('messages', []):
            if not isinstance(msg, dict):
                raise ValueError('invalid messages')
            content = msg.get('content')
            if content is not None and not isinstance(content, str):
                if not isinstance(content, list) or any(not isinstance(x, dict) or x.get('type') != 'text' or not isinstance(x.get('text'), str) for x in content):
                    raise ValueError('only text content is supported')
        maximum = body.get('max_completion_tokens', body.get('max_tokens', self.config['max_completion_tokens']))
        if ('max_completion_tokens' in body and 'max_tokens' in body or
                not isinstance(maximum, int) or isinstance(maximum, bool) or
                not 0 < maximum <= self.config['max_completion_tokens']):
            raise ValueError('explicit bounded completion limit required')
        context = self.config['context_tokens']
        prompt_price = _money(self.config['prompt_per_million'])
        completion_price = _money(self.config['completion_per_million'])
        if self.config.get('shared_context'):
            # Each generated token uses one slot that could otherwise hold a prompt token.
            cost = context * prompt_price + min(context, maximum) * max(completion_price - prompt_price, 0)
        else:
            cost = context * prompt_price + maximum * completion_price
        bound = cost / 1_000_000
        request = dict(body)
        supplied = request.get('provider')
        if supplied is not None:
            if not isinstance(supplied, dict) or any(k not in PROVIDER or PROVIDER[k] != v for k, v in supplied.items()):
                raise ValueError('conflicting provider route')
            request['provider'] = dict(PROVIDER)
        request = with_route(request)
        # Hermes drops its configured effort on some loopback OpenRouter routes.
        # Set the declared answer condition on the final driver request.
        if self._run_owned and project.endswith('-driver'):
            request.pop('reasoning_effort', None)
            request['reasoning'] = {'effort': 'low'}
        request['provider']['max_price'] = {'prompt': _price_float(self.config['prompt_per_million']),
                                            'completion': _price_float(self.config['completion_per_million']), 'request': 0}
        if request.get('stream'):
            request['stream_options'] = {**(request.get('stream_options') or {}), 'include_usage': True}
        row = {'id': str(uuid.uuid4()), 'project': project, 'model': MODEL,
               'finished': None, 'reserved': str(bound), 'accounted': str(bound), 'state': 'uncertain',
               'provider_request': request['provider'], 'completion_bound_tokens': maximum,
               'input_tokens': None, 'output_tokens': None, 'http_status': None, 'error_label': None}
        reasoning = request.get('reasoning')
        effort = request.get('reasoning_effort') or (reasoning.get('effort') if isinstance(reasoning, dict) else None)
        if isinstance(effort, str) and effort in ('none', 'minimal', 'low', 'medium', 'high', 'xhigh'):
            row['request_reasoning_effort'] = effort
        queued = time.monotonic()
        with self._settled:
            while True:
                if abandoned and abandoned():
                    raise ConnectionAbortedError('Client closed before budget admission')
                if self._reserve(row, request, bound, peer_ports, queued):
                    break
                # A bound that just failed cannot fit until a reservation settles.
                self._waiting_bounds.add(bound)
                self._settled.wait_for(lambda: bound not in self._waiting_bounds or project in self._closed_projects)
            self._active[project] += bound
        stop = None
        try:
            self._dispatch.request = request
            status, data = send(request)
            row.update(http_status=status, error_label=None if status == 200 else 'upstream_request_failed')
            if status == 402 and self._run_owned:
                row['error_label'] = 'upstream_payment_required'
                stop = {'reason': row['error_label'], 'project': project, 'request_id': row['id']}
                raise BudgetRefused(row['error_label'])
            result = self._response(row, request, maximum, bound, status, data)
            if self._run_owned and row['error_label'] in ('cost_exceeds_reservation', 'context_window_exceeded'):
                stop = {'reason': row['error_label'], 'project': project, 'request_id': row['id']}
            return result
        except BaseException:
            if row['http_status'] is None:
                row['error_label'] = 'upstream_unavailable'
            raise
        finally:
            self._dispatch.request = None
            row['finished'] = datetime.now(timezone.utc).isoformat()
            with self._settled:
                try:
                    with self.ledger.write() as db:
                        total, finished = db.execute('SELECT accounted,finished FROM run').fetchone()
                        amount = _money(row['accounted'])
                        updated = db.execute('UPDATE calls SET data=? WHERE id=?', (json.dumps(row), row['id']))
                        if updated.rowcount != 1:
                            raise RuntimeError('Missing OpenRouter reservation during settlement')
                        db.execute('UPDATE run SET accounted=?,finished=?, auth_blocked=auth_blocked OR ?, '
                                   'stopped=COALESCE(stopped,?)',
                                   (str(_money(total) - bound + amount), str(_money(finished) + amount),
                                    row['http_status'] in (401,403),
                                    json.dumps({**stop, 'observed_at': row['finished']}) if stop else None))
                    if self._run_owned and project.endswith('-memory'):
                        self._check_provider_settlement(project, row)
                finally:
                    self._active[project] -= bound
                    if not self._active[project]:
                        del self._active[project]
                    self._waiting_bounds.clear()
                    self._settled.notify_all()

    def _check_provider_settlement(self, project, row):
        from .usage import PROVIDER_MODEL_FAILURE_LIMIT, provider_model_issue

        issue = provider_model_issue(row)
        if issue and project not in self._closed_projects:
            calls = self.ledger.capture([project], cursor='start')['calls']
            if sum(provider_model_issue(call) == issue for call in calls) >= PROVIDER_MODEL_FAILURE_LIMIT:
                self._closed_projects[project] = issue
                self._closed_projects[project.removesuffix('-memory') + '-driver'] = issue

    def _reserve(self, row, request, bound, peer_ports, queued):
        if row['project'] in self._closed_projects:
            raise ProjectClosed(self._closed_projects[row['project']])
        # Only this broker can free room in its run. Equal reservations can share the failed check.
        if self._run_owned and bound in self._waiting_bounds:
            return False
        cap = _money(self.config['cap'])
        with self.ledger.write() as db:
            total, stop, denied = db.execute('SELECT accounted,stopped,auth_blocked FROM run').fetchone()
            total = _money(total)
            if denied:
                raise AuthBlocked('upstream authentication blocked')
            if stop:
                raise BudgetRefused(json.loads(stop)['reason'])
            if total + bound <= cap:
                project = row['project']
                with self._trace_lock:
                    if project in self._input_traces:
                        from pacbench.context_isolation import record_proxy
                        record_proxy(project, {'request': request, 'id': row['id']}, self._input_traces[project],
                                     peer_ports=peer_ports)
                row['started'] = datetime.now(timezone.utc).isoformat()
                row['admission_wait_s'] = round(time.monotonic() - queued, 6)
                db.execute('INSERT INTO calls VALUES (?,?,?)', (row['id'], project, json.dumps(row)))
                db.execute('UPDATE run SET accounted=?', (str(total + bound),))
                return True
            if self._active and total - sum(self._active.values()) + bound <= cap:
                return False
            if self._run_owned:
                stop = {'reason': 'budget_refused', 'project': row['project'], 'accounted_usd': str(total),
                        'requested_bound_usd': str(bound), 'observed_at': datetime.now(timezone.utc).isoformat()}
                db.execute('UPDATE run SET stopped=?', (json.dumps(stop),))
                self._waiting_bounds.clear()
                self._settled.notify_all()
        raise BudgetRefused('budget_refused')

    def _response(self, row, request, maximum, bound, status, data):
        if status == 200:
            frames = read_frames(data)
            events = frames.events
            complete = bool(events) and not frames.errors and (
                frames.sse and frames.sse_done_observed if request.get('stream') else not frames.sse)
            row['response_validation'] = response_validation(events, complete)
            if any(event.get('model') not in (None, MODEL) for event in events):
                row['error_label'] = 'model_mismatch'
                return 502, b'{"error":{"type":"model_mismatch"}}'
            receipts = []
            for event in events:
                if event.get('usage'):
                    receipts.extend(safe_response_metadata(event)['cost_receipts'])
                for key, field in (('id', 'upstream_request_id'), ('model', 'served_model'),
                                   ('provider', 'served_provider')):
                    if isinstance(event.get(key), str):
                        row[field] = event[key][:256]
            reasons = row['response_validation']['finish_reasons']
            if reasons:
                row['finish_reason'] = reasons[-1]
            # An incomplete response can reveal additional exposure, never release a hold.
            usage = next((e['usage'] for e in reversed(events) if isinstance(e.get('usage'), dict)), {})
            if usage:
                from .usage import token_details
                row['usage_detail'] = token_details(usage)
            self._account_usage(row, usage, maximum, bound, complete)
            if receipts and row['state'] == 'settled':
                row['cost_receipts'] = receipts
        return status, data

    def _account_usage(self, row, usage, maximum, bound, complete):
        try:
            cost = _money(usage['cost'])
        except (KeyError, ValueError):
            return
        if cost > bound:
            row.update(accounted=str(cost), error_label='cost_exceeds_reservation')
        inp, out = usage.get('prompt_tokens'), usage.get('completion_tokens')
        if type(inp) is not int or inp < 0 or type(out) is not int or out < 0:
            return
        context = self.config['context_tokens']
        if self.config.get('shared_context') and inp + out > context:
            row['error_label'] = row['error_label'] or 'context_window_exceeded'
            return
        if complete and inp <= context and out <= maximum:
            row.update(accounted=str(cost), state='settled', input_tokens=inp, output_tokens=out)

    def health(self):
        with closing(self.ledger.connect()) as db:
            used, completed, stop, denied = db.execute('SELECT accounted,finished,stopped,auth_blocked FROM run').fetchone()
        return {'service': 'pacbench-openrouter', 'model': MODEL, 'endpoint': ENDPOINT,
                'limit_usd': self.config['cap'], 'accounted_usd': float(used),
                'budget_blocked': bool(stop) or _money(completed) >= _money(self.config['cap']),
                'spending_stop_reason': json.loads(stop)['reason'] if stop else None,
                'auth_blocked': bool(denied)}

    def snapshot(self, projects=None):
        return self.capture(projects)['calls']

    def capture(self, projects=None, cursor=None, pending=()):
        capture = self.ledger.capture(projects, cursor, pending)
        for call in capture['calls']:
            amount = _money(call['accounted'])
            call['accounted_upper_bound_usd'] = float(amount)
            if call['state'] == 'settled':
                call.update(actual_cost_usd=float(amount), actual_cost_usd_decimal=format(amount, 'f'),
                           actual_cost_source='openrouter.usage.cost')
        return capture
