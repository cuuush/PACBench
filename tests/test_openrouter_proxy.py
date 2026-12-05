import json
from decimal import Decimal
import pytest
from pacbench.run_budget import Budget
from pacbench.openrouter_route import MODEL, ENDPOINT


def budget(path, *, new_run=False):
    return Budget(path, cap='1', context_tokens=100, prompt_per_million='1',
                  completion_per_million='2', max_completion_tokens=50, new_run=new_run)


def test_route_and_settlement(tmp_path):
    sent = []
    def send(body):
        sent.append(body)
        return 200, json.dumps({'id':'request-id','model':MODEL,'provider':'DeepInfra',
                               'choices':[{'finish_reason':'stop'}],
                               'usage': {'cost': 0.0001, 'prompt_tokens': 20, 'completion_tokens': 10}}).encode()
    b = budget(tmp_path / 'ledger')
    b.request('driver', {'model': MODEL, 'messages': [], 'max_tokens': 50,
                         'provider': {'only': [ENDPOINT]}}, send)
    assert sent[0]['provider']['only'] == [ENDPOINT]
    assert sent[0]['provider']['allow_fallbacks'] is False
    calls = b.snapshot()
    assert calls[0]['state'] == 'settled'
    assert calls[0]['project'] == 'driver'
    assert calls[0]['upstream_request_id'] == 'request-id'
    assert calls[0]['served_model'] == MODEL and calls[0]['served_provider'] == 'DeepInfra'
    assert calls[0]['finish_reason'] == 'stop'
    assert Decimal(calls[0]['accounted']) == Decimal('0.0001')


def test_uncertain_retained_on_restart_and_conflict_rejected(tmp_path):
    path = tmp_path / 'ledger'
    b = budget(path)
    with pytest.raises(OSError):
        b.request('mem0', {'model': MODEL, 'messages': []}, lambda _: (_ for _ in ()).throw(OSError()))
    assert budget(path).snapshot()[0]['state'] == 'uncertain'
    assert Decimal(b.snapshot()[0]['accounted']) == Decimal('0.0002')
    with pytest.raises(ValueError):
        b.request('mem0', {'model': MODEL, 'provider': {'only': ['other']}}, lambda _: None)
    assert len(b.snapshot()) == 1


@pytest.mark.parametrize(('failure', 'reason'), [
    ((422, b'{}'), 'provider_request_errors'),
    ((200, json.dumps({'model': MODEL, 'choices': []}).encode()), 'provider_usage_missing'),
])
def test_provider_health_stops_nested_retries_at_dispatch(tmp_path, failure, reason):
    from pacbench.run_budget import ProjectClosed

    b = budget(tmp_path/'ledger.sqlite3', new_run=True)
    body = {'model': MODEL}
    good = 200, json.dumps({'model': MODEL, 'choices': [], 'usage': {
        'prompt_tokens': 2, 'completion_tokens': 1, 'cost': 0.00001}}).encode()
    for response in [(429, b'{}'), failure, good, failure]:
        assert b.request('a-memory', body, lambda _: response)[0] == response[0]
    assert b.request('a-driver', body, lambda _: good)[0] == 200
    b.request('a-memory', body, lambda _: failure)
    for project in ('a-memory', 'a-driver'):
        with pytest.raises(ProjectClosed, match=reason):
            b.request(project, body, lambda _: pytest.fail('stopped provider reached the upstream'))
    assert len(b.snapshot(['a-memory'])) == 5
    for project in ('b-memory', 'pacbench-judge'):
        assert b.request(project, body, lambda _: good)[0] == 200
    assert not b.health()['budget_blocked']


def test_run_owned_budget_never_recreates_its_ledger(tmp_path):
    path = tmp_path / 'ledger'
    params = dict(cap='1', context_tokens=100, prompt_per_million='1',
                  completion_per_million='2', max_completion_tokens=50, new_run=True)
    b = Budget(path, **params)
    assert b.snapshot() == []
    with pytest.raises(FileExistsError):
        Budget(path, **params)
    path.unlink()
    with pytest.raises(FileNotFoundError):
        b.request('test', {'model': MODEL}, lambda _: pytest.fail('sent without ledger'))
    assert not path.exists()


def test_run_owned_budget_does_not_hold_money_when_local_trace_is_refused(tmp_path):
    from pacbench.context_isolation import TRACE_NAME

    b = Budget(tmp_path / 'ledger', cap='1', context_tokens=100,
               prompt_per_million='1', completion_per_million='2', max_completion_tokens=50, new_run=True)
    arm = tmp_path / 'arm'
    arm.mkdir()
    outside = tmp_path / 'outside'
    (arm / TRACE_NAME).symlink_to(outside)

    with b.input_trace('test-driver', arm), pytest.raises(OSError):
        b.request('test-driver', {'model': MODEL}, lambda _: pytest.fail('sent without a valid trace'))
    assert not outside.exists()
    assert b.snapshot() == []
    assert b.health()['accounted_usd'] == 0


def test_snapshot_keeps_active_reservation_without_waiting_for_inference(tmp_path):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    b = budget(tmp_path/'ledger')
    entered, finish = threading.Event(), threading.Event()
    def send(body):
        entered.set()
        assert finish.wait(5)
        return 200, b'{"usage":{"cost":0.00001,"prompt_tokens":3,"completion_tokens":2}}'
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(b.request, 'provider', {'model':MODEL}, send)
        assert entered.wait(2)
        try:
            rows = pool.submit(b.snapshot).result(timeout=0.5)
            assert rows[0]['state'] == 'uncertain'
            assert Decimal(rows[0]['accounted']) == Decimal('0.0002')
            measured_wait = rows[0]['admission_wait_s']
            assert measured_wait >= 0
        finally:
            finish.set()
        pending.result(timeout=2)
    settled, = b.snapshot()
    assert settled['state'] == 'settled'
    assert settled['admission_wait_s'] == measured_wait


def test_run_owned_budget_checks_pending_settlement_before_terminal_refusal(tmp_path):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from pacbench.run_budget import BudgetRefused

    b = Budget(tmp_path / 'ledger', cap='0.0002', context_tokens=100,
               prompt_per_million='1', completion_per_million='2', max_completion_tokens=50, new_run=True)
    entered, finish = threading.Event(), threading.Event()

    def send(_):
        entered.set()
        assert finish.wait(5)
        return 200, b'{"usage":{"cost":0.00002,"prompt_tokens":9,"completion_tokens":2}}'

    with ThreadPoolExecutor(max_workers=2) as pool:
        active = pool.submit(b.request, 'first', {'model': MODEL}, send)
        assert entered.wait(2)
        try:
            assert not b.health()['budget_blocked']
            queued = pool.submit(b.request, 'second', {'model': MODEL}, lambda _: pytest.fail('sent over cap'))
        finally:
            finish.set()
        active.result(timeout=2)
        with pytest.raises(BudgetRefused):
            queued.result(timeout=2)
    assert b.health()['budget_blocked']
    assert len(b.snapshot()) == 1


def test_permanent_refusal_releases_waiters_while_dispatched_work_settles(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from unittest.mock import Mock
    from pacbench.run_budget import BudgetRefused

    b = Budget(tmp_path / 'ledger.json', cap='0.00017', context_tokens=100, prompt_per_million='1',
               completion_per_million='2', max_completion_tokens=50, new_run=True)
    entered, queued, finish = Event(), Event(), Event()
    response = 200, b'{"usage":{"cost":0.00001,"prompt_tokens":3,"completion_tokens":2}}'
    reserve = b._reserve

    def observe(*args):
        admitted = reserve(*args)
        if not admitted:
            queued.set()
        return admitted

    def slow(_):
        entered.set()
        assert finish.wait(5)
        return response

    def unexpected(_):
        pytest.fail('unfunded request reached upstream')

    monkeypatch.setattr(b, '_reserve', observe)
    with ThreadPoolExecutor(3) as workers:
        active = workers.submit(b.request, 'active', {'model': MODEL, 'max_tokens': 20}, slow)
        try:
            assert entered.wait(2)
            pending = workers.submit(b.request, 'waiting', {'model': MODEL, 'max_tokens': 10}, unexpected)
            assert queued.wait(2)
            arrived = Event()
            write = Mock(wraps=b.ledger.write)
            monkeypatch.setattr(b.ledger, 'write', write)
            same_bound = workers.submit(b.request, 'also-waiting', {'model': MODEL, 'max_tokens': 10},
                                        unexpected, abandoned=arrived.set)
            assert arrived.wait(2)
            with b._settled:
                write.assert_not_called()
            with pytest.raises(BudgetRefused):
                b.request('over-cap', {'model': MODEL, 'max_tokens': 50}, unexpected)
            for waiting in (pending, same_bound):
                with pytest.raises(BudgetRefused):
                    waiting.result(timeout=2)
            assert not active.done()
        finally:
            finish.set()
        assert active.result(timeout=2) == response
    saved = json.loads(b.path.read_bytes())
    assert saved == b.ledger.state()
    row, = saved['calls']
    assert (row['project'], row['state'], row['accounted']) == ('active', 'settled', '0.00001')
    assert saved['spending_stop']['project'] == 'over-cap'


def test_incremental_snapshot_preserves_order_and_scope_for_older_pending_ids(tmp_path):
    b = budget(tmp_path / 'ledger.sqlite3')
    reply = b'{"usage":{"cost":0.00001,"prompt_tokens":3,"completion_tokens":2}}'
    def submit(project):
        b.request(project, {'model': MODEL}, lambda _: (200, reply))
    for project in ('ours', 'another', 'ours'):
        submit(project)
    checkpoint = b.capture(['ours'], 'start')['cursor']
    submit('ours')
    submit('another')
    older, other, omitted, newer, later_other = b.snapshot()
    pending = [newer['id'], other['id'], older['id'], older['id'], later_other['id'], 'absent']
    assert b.capture(['ours'], checkpoint, pending)['calls'] == [older, newer]
    assert b.capture(None, checkpoint, pending)['calls'] == [older, other, newer, later_other]
    assert b.capture(['ours'], checkpoint, [omitted['id']])['calls'] == [omitted, newer]


def test_shutdown_drains_inference_after_client_timeout(tmp_path, monkeypatch):
    import threading
    import urllib.request
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    from pacbench import openrouter_proxy
    b = budget(tmp_path/'ledger', new_run=True)
    entered, finish = threading.Event(), threading.Event()
    def send(body, key, *, budget, stream_callback):
        budget.claim_dispatch(body)
        entered.set()
        assert finish.wait(5)
        return 200, b'{"usage":{"cost":0.00001,"prompt_tokens":3,"completion_tokens":2}}'
    monkeypatch.setattr(openrouter_proxy, 'send_openrouter', send)
    proxy = openrouter_proxy.running_proxy(b, api_key='unused')
    access = proxy.__enter__()
    def client():
        req = urllib.request.Request(access['url']+'/p/test/v1/chat/completions',
            data=json.dumps({'model':MODEL}).encode(), headers={'Authorization':'Bearer '+access['token']})
        try:
            urllib.request.urlopen(req, timeout=0.1)
        except (OSError, TimeoutError):
            pass
    with ThreadPoolExecutor(max_workers=2) as pool:
        request = pool.submit(client)
        assert entered.wait(2)
        closing = pool.submit(proxy.__exit__, None, None, None)
        try:
            with pytest.raises(TimeoutError):
                closing.result(timeout=0.1)
        finally:
            finish.set()
        closing.result(timeout=2)
        request.result(timeout=2)
    assert b.snapshot()[0]['state'] == 'settled'


@pytest.mark.parametrize('close', [True, False], ids=['caller-gone', 'caller-still-reading'])
def test_waiting_request_requires_a_live_reader(tmp_path, monkeypatch, close):
    import http.client
    import select
    import socket
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from pacbench.loopback import serving
    from pacbench.openrouter_proxy import make_server

    if not hasattr(select, 'POLLRDHUP'):
        pytest.skip('Linux loopback peer observation required')
    b = Budget(tmp_path / 'ledger.sqlite3', cap='0.00022', context_tokens=100,
               prompt_per_million='1', completion_per_million='2', max_completion_tokens=50, new_run=True)
    body = {'model': MODEL}
    reply = 200, b'{"usage":{"prompt_tokens":3,"completion_tokens":2,"cost":0.00001}}'
    entered, queued, finish = Event(), Event(), Event()
    reserve = b._reserve
    def blocker(_):
        entered.set()
        assert finish.wait(5)
        return reply
    def reserve_if_available(*args):
        admitted = reserve(*args)
        if not admitted:
            queued.set()
        return admitted
    monkeypatch.setattr(b, '_reserve', reserve_if_available)
    server = make_server(0, 'token', 'unused', b, send=lambda _: reply)
    disconnection = select.poll()
    setup = server.RequestHandlerClass.setup
    def observe_connection(handler):
        setup(handler)
        disconnection.register(handler.connection, select.POLLRDHUP)
    monkeypatch.setattr(server.RequestHandlerClass, 'setup', observe_connection)
    with ThreadPoolExecutor(max_workers=1) as pool, serving(server):
        first = pool.submit(b.request, 'blocker', body, blocker)
        client = http.client.HTTPConnection(*server.server_address, timeout=3)
        try:
            assert entered.wait(2)
            client.request('POST', '/p/queued-memory/v1/chat/completions', json.dumps(body),
                           {'Authorization': 'Bearer token'})
            assert queued.wait(2)
            if close:
                client.close()
            else:
                client.sock.shutdown(socket.SHUT_WR)
            assert disconnection.poll(2000)
            finish.set()
            if not close:
                assert client.getresponse().status == 200
            assert first.result(timeout=2) == reply
        finally:
            finish.set()
            client.close()
    assert [r['project'] for r in b.snapshot()] == (['blocker'] if close else ['blocker', 'queued-memory'])
    assert not b.health()['budget_blocked']


def test_closing_an_arm_cancels_its_queue_and_settles_only_its_active_requests(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from pacbench.run_budget import ProjectClosed

    b = Budget(tmp_path / 'ledger', cap='0.0006', context_tokens=100, prompt_per_million='1',
               completion_per_million='2', max_completion_tokens=50, new_run=True)
    body = {'model': MODEL}
    response = (200, b'{"usage":{"cost":0.00001,"prompt_tokens":3,"completion_tokens":2}}')
    waiting = Event()
    reserve = b._reserve

    def observe(row, *args):
        admitted = reserve(row, *args)
        if not admitted and row['project'] == 'a-driver':
            waiting.set()
        return admitted

    monkeypatch.setattr(b, '_reserve', observe)
    entered, release = [Event() for _ in range(3)], [Event() for _ in range(3)]
    def start(project, index):
        def send(_):
            entered[index].set()
            assert release[index].wait(10)
            return response
        return b.request(project, body, send)

    def unexpected(_):
        pytest.fail('closed project reached the upstream')

    with ThreadPoolExecutor(5) as pool:
        active = [pool.submit(start, p, i) for i, p in enumerate(('a-memory', 'a-memory', 'b-memory'))]
        try:
            assert all(event.wait(3) for event in entered)
            queued = pool.submit(b.request, 'a-driver', body, unexpected)
            assert waiting.wait(3)
            closing = pool.submit(b.finish_projects, iter(('a-driver', 'a-memory')))
            with pytest.raises(ProjectClosed):
                queued.result(timeout=3)
            release[0].set()
            active[0].result(timeout=3)
            assert not closing.done()
            release[1].set()
            closing.result(timeout=3)
            assert not active[2].done()
            rows = b.snapshot(['a-driver', 'a-memory'])
            assert [(r['project'], r['state'], r['accounted']) for r in rows] == [
                ('a-memory', 'settled', '0.00001'), ('a-memory', 'settled', '0.00001')]
            with pytest.raises(ProjectClosed):
                b.request('a-memory', body, unexpected)
            assert not b.health()['budget_blocked']
            assert b.request('pacbench-judge', body, lambda _: response)[0] == 200
        finally:
            for event in release:
                event.set()


def test_refuses_model_substitution_and_over_budget(tmp_path):
    b = Budget(tmp_path / 'ledger', cap='0.0001', context_tokens=100,
               prompt_per_million='1', completion_per_million='2', max_completion_tokens=50)
    with pytest.raises(ValueError):
        b.request('x', {'model': 'other'}, lambda _: None)
    with pytest.raises(ValueError):
        b.request('x', {'model': MODEL}, lambda _: None)
    assert b.snapshot() == []


def test_stream_usage_and_auth_latch(tmp_path):
    b = budget(tmp_path / 'ledger')
    stream = b'data: {"usage":{"prompt_tokens":10,"completion_tokens":5,"cost":0.00001}}\n\ndata: [DONE]\n\n'
    b.request('x', {'model': MODEL, 'stream': True}, lambda _: (200, stream))
    assert b.snapshot()[0]['state'] == 'settled'
    b.request('x', {'model': MODEL}, lambda _: (401, b'{}'))
    with pytest.raises(ValueError, match='authentication blocked'):
        b.request('x', {'model': MODEL}, lambda _: (200, b'{}'))


def test_http_project_auth_and_health(tmp_path):
    import threading
    import urllib.request
    import urllib.error
    from pacbench.openrouter_proxy import make_server
    b = budget(tmp_path / 'ledger')
    server = make_server(0, 'local-token', 'not-used', b,
                         send=lambda _: (200, b'{"usage":{"cost":0.00001,"prompt_tokens":3,"completion_tokens":2}}'))
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    base = f'http://127.0.0.1:{server.server_port}'
    try:
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(base + '/health')
        assert error.value.code == 401
        headers = {'Authorization': 'Bearer local-token', 'Content-Type': 'application/json'}
        req = urllib.request.Request(base + '/p/driver/v1/chat/completions', data=json.dumps({'model': MODEL}).encode(), headers=headers)
        with urllib.request.urlopen(req) as response:
            assert response.status == 200
        with urllib.request.urlopen(urllib.request.Request(base + '/usage', headers=headers)) as response:
            assert json.load(response)['calls'][0]['project'] == 'driver'
        with urllib.request.urlopen(urllib.request.Request(base + '/health', headers=headers)) as response:
            health = json.load(response)
            assert (health['model'], health['endpoint'], health['limit_usd']) == (MODEL, ENDPOINT, '1')
        b.finish_projects(['driver'])
        with pytest.raises(urllib.error.HTTPError) as closed:
            urllib.request.urlopen(req)
        assert closed.value.code == 410
        assert json.load(closed.value)['error']['type'] == 'provider_finished'
        assert len(b.snapshot()) == 1
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def test_rejects_multimodal_and_multiple_generations(tmp_path):
    b = budget(tmp_path / 'ledger')
    for body in ({'model': MODEL, 'n': 2},
                 {'model': MODEL, 'messages': [{'content': [{'type': 'image_url', 'image_url': {}}]}]},
                 {'model': MODEL, 'tools': [{'type': 'web_search'}]}):
        with pytest.raises(ValueError):
            b.request('x', body, lambda _: None)
    assert b.snapshot() == []


def test_mismatched_upstream_model_remains_uncertain(tmp_path):
    b = budget(tmp_path / 'ledger')
    status, data = b.request('x', {'model': MODEL}, lambda _: (200, b'{"model":"other","usage":{"cost":0,"prompt_tokens":1,"completion_tokens":1}}'))
    assert status == 502
    assert b.snapshot()[0]['state'] == 'uncertain'
    assert b'other' not in data


def test_http_budget_and_auth_failures_are_safe(tmp_path):
    import threading
    import urllib.error
    import urllib.request
    from pacbench.openrouter_proxy import make_server
    b = budget(tmp_path / 'ledger')
    server = make_server(0, 'token', 'unused', b, send=lambda _: (401, b'{"error":"safe"}'))
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    url = f'http://127.0.0.1:{server.server_port}/p/provider/v1/chat/completions'
    try:
        def call():
            req = urllib.request.Request(url, data=json.dumps({'model': MODEL}).encode(),
                                         headers={'Authorization': 'Bearer token', 'Content-Type': 'application/json'})
            with pytest.raises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(req)
            return error.value.code, json.loads(error.value.read())
        assert call()[0] == 401
        code, body = call()
        assert code == 403 and body['error']['type'] == 'upstream_auth_blocked'
        assert len(b.snapshot()) == 1
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def test_run_budget_refusal_is_terminal_for_native_clients(tmp_path):
    import threading
    import urllib.error
    import urllib.request
    from pacbench.openrouter_proxy import make_server
    b = Budget(tmp_path / 'ledger', cap='0.00001', context_tokens=100,
               prompt_per_million='1', completion_per_million='2', max_completion_tokens=50)
    server = make_server(0, 'token', 'unused', b, send=lambda _: pytest.fail('must not send'))
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        req = urllib.request.Request(f'http://127.0.0.1:{server.server_port}/p/driver/v1/chat/completions',
                                     data=json.dumps({'model': MODEL}).encode(), headers={'Authorization': 'Bearer token'})
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(req)
        assert error.value.code == 402
        refusal = json.loads(error.value.read())['error']
        assert refusal['type'] == 'budget_refused' and refusal['code'] == 'insufficient_quota'
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def test_stream_rejects_contradictory_earlier_model(tmp_path):
    b = budget(tmp_path / 'ledger')
    stream = b'data: {"model":"wrong-model","choices":[]}\n\ndata: {"usage":{"prompt_tokens":10,"completion_tokens":5,"cost":0.00001}}\n\ndata: [DONE]\n\n'
    status, _ = b.request('x', {'model': MODEL, 'stream': True}, lambda _: (200, stream))
    assert status == 502
    assert b.snapshot()[0]['state'] == 'uncertain'
    assert b.snapshot()[0]['error_label'] == 'model_mismatch'


def test_missing_completion_limit_reserves_endpoint_max_without_override(tmp_path):
    b = budget(tmp_path / 'ledger')
    sent = []
    b.request('x', {'model': MODEL}, lambda request: (sent.append(request) or 200, b'{}'))
    assert 'max_tokens' not in sent[0] and 'max_completion_tokens' not in sent[0]
    assert b.snapshot()[0]['completion_bound_tokens'] == 50
    assert Decimal(b.snapshot()[0]['reserved']) == Decimal('0.0002')


@pytest.mark.parametrize(('prompt_price', 'output_price', 'output_limit'), [(1, 2, 3), (3, 1, 9), (2, 2, 12)])
def test_shared_window_reserves_worst_possible_mix_without_changing_request(tmp_path, prompt_price, output_price, output_limit):
    context = 8
    run = Budget(tmp_path / 'ledger.sqlite3', cap='1', context_tokens=context,
                 prompt_per_million=prompt_price, completion_per_million=output_price,
                 max_completion_tokens=output_limit, shared_context=True, new_run=True)
    sent = []
    run.request('memory', {'model': MODEL}, lambda body: (sent.append(body) or 200, b'{}'))
    worst = max(inp * prompt_price + out * output_price for inp in range(context + 1)
                for out in range(min(context - inp, output_limit) + 1))
    row, = run.snapshot()
    assert Decimal(row['reserved']) == Decimal(worst) / 1_000_000
    assert row['accounted'] == row['reserved'] and row['state'] == 'uncertain'
    assert 'max_tokens' not in sent[0] and 'max_completion_tokens' not in sent[0]


@pytest.mark.parametrize(('usage', 'reason', 'accounted', 'state'), [
    ({'prompt_tokens': 70, 'completion_tokens': 40, 'cost': '0.0001'}, 'context_window_exceeded', '0.00015', 'uncertain'),
    ({'prompt_tokens': 60, 'completion_tokens': 40, 'cost': '0.0002'}, 'cost_exceeds_reservation', '0.0002', 'settled'),
])
def test_shared_window_contradiction_persists_exposure_and_stops_dispatch(tmp_path, usage, reason, accounted, state):
    from pacbench.run_budget import BudgetRefused
    path = tmp_path / 'ledger.sqlite3'
    params = dict(cap='1', context_tokens=100, prompt_per_million='1', completion_per_million='2',
                  max_completion_tokens=50, shared_context=True)
    run = Budget(path, new_run=True, **params)
    run.request('driver', {'model': MODEL}, lambda body: (200, json.dumps({'usage': usage}).encode()))
    reopened = Budget(path, **params)
    assert reopened.health()['spending_stop_reason'] == reason
    row, = reopened.snapshot()
    assert (row['accounted'], row['state'], row['error_label']) == (accounted, state, reason)
    with pytest.raises(BudgetRefused, match=reason):
        reopened.request('memory', {'model': MODEL}, lambda _: pytest.fail('dispatched after a pricing or context contradiction'))


def test_incomplete_stream_keeps_a_reported_charge_above_the_hold(tmp_path):
    run = Budget(tmp_path / 'ledger.sqlite3', cap='1', context_tokens=100, prompt_per_million=1,
                 completion_per_million=2, max_completion_tokens=50, shared_context=True, new_run=True)
    frame = b'data: {"usage":{"cost":"0.0003","prompt_tokens":1,"completion_tokens":1}}\n\n'
    run.request('memory', {'model': MODEL, 'stream': True}, lambda _: (200, frame))
    row, = run.snapshot()
    assert row['state'] == 'uncertain' and row['accounted'] == '0.0003'
    assert run.health()['spending_stop_reason'] == 'cost_exceeds_reservation'


def test_real_transport_requires_durable_task_reservation(monkeypatch):
    from pacbench import openrouter_proxy
    monkeypatch.setattr(openrouter_proxy.urllib.request, 'build_opener',
                        lambda *args: pytest.fail('unexpected network call'))
    with pytest.raises(RuntimeError, match='durable run-owned reservation'):
        openrouter_proxy.send_openrouter({}, 'fake-key')


@pytest.mark.parametrize('failure', ['client_write_timeout', 'invalid_upstream_frame'])
def test_started_stream_keeps_valid_prefix_and_accounts_for_the_upstream_result(tmp_path, monkeypatch, failure):
    import io
    import socketserver
    import urllib.request
    from pacbench import openrouter_proxy

    b = budget(tmp_path / 'ledger.sqlite3', new_run=True)
    first = b'data: {"choices":[]}\n\n'
    usage = b'data: {"usage":{"cost":0.00001,"prompt_tokens":3,"completion_tokens":2}}\n\n'
    class Upstream(io.BytesIO):
        status = 200
    tail = usage + b'data: [DONE]\n\n' if failure == 'client_write_timeout' else b'data: invalid\n\n'
    monkeypatch.setattr(openrouter_proxy, 'open_without_redirect', lambda *a, **kw: Upstream(first + tail))
    write = socketserver._SocketWriter.write
    def client_write(stream, data):
        if failure == 'client_write_timeout' and data == usage:
            raise TimeoutError('client stopped reading')
        return write(stream, data)
    monkeypatch.setattr(socketserver._SocketWriter, 'write', client_write)

    with openrouter_proxy.running_proxy(b, api_key='unused') as access:
        request = urllib.request.Request(access['url'] + '/p/test/v1/chat/completions',
            data=json.dumps({'model': MODEL, 'stream': True}).encode(),
            headers={'Authorization': 'Bearer ' + access['token']})
        with urllib.request.urlopen(request, timeout=5) as response:
            assert response.status == 200 and response.read() == first
    row, = b.snapshot()
    if failure == 'client_write_timeout':
        assert row['state'] == 'settled' and Decimal(row['accounted']) == Decimal('0.00001')
    else:
        assert row['state'] == 'uncertain' and row['accounted'] == row['reserved']


def test_real_stream_forwards_incrementally_and_rejects_wrong_model(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from pacbench import openrouter_proxy as proxy
    run = Budget(tmp_path / 'ledger', cap='1', context_tokens=100, prompt_per_million='1',
                 completion_per_million='2', max_completion_tokens=50, new_run=True)
    def request(callback):
        return run.request('driver', {'model': MODEL, 'stream': True},
                           lambda body: proxy.send_openrouter(body, 'unused', budget=run, stream_callback=callback))
    seen = []
    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read1(self, size):
            chunk = chunks.pop(0)
            seen.append(('read', chunk))
            return chunk
    monkeypatch.setattr(proxy.urllib.request, 'build_opener',
                        lambda *a: SimpleNamespace(open=lambda *a, **kw: Response()))
    chunk = json.dumps({'model': MODEL, 'choices': []}).encode()
    chunks = [b'data: '+chunk+b'\n\n', b'data: [DONE]\n\n', b'']
    status, raw = request(lambda c: seen.append(('forward', c)))
    assert status == 200 and raw.endswith(b'[DONE]\n\n')
    assert [k for k, _ in seen] == ['read','forward','read','forward','read']
    chunks = [b'data:{"model":', b'"wrong-model"}\r\n\r\n', b'']
    with pytest.raises(ValueError, match='model mismatch'):
        request(lambda c: pytest.fail('forwarded wrong model'))


@pytest.mark.parametrize('ending, complete', [(b'data: [DONE]\n\n', True), (b'data: [DONE]\n', False),
                                              (b'', False), (b'data: [DONE]\n\ndata: {}\n\n', False)])
def test_public_stream_holds_full_bound_until_framed_completion(tmp_path, ending, complete):
    ledger = tmp_path / 'ledger'
    run = Budget(ledger, cap='1', context_tokens=100, prompt_per_million='1',
                 completion_per_million='2', max_completion_tokens=50, new_run=True)
    secret = 'private upstream words'
    event = {'model': MODEL, 'choices': [{'delta': {'content': secret}, 'finish_reason': 'stop'}],
             'usage': {'prompt_tokens': 5, 'completion_tokens': 2, 'cost': '0.00001'}}
    wire = b'data:' + json.dumps(event).encode() + b'\n\n' + ending
    run.request('memory', {'model': MODEL, 'stream': True}, lambda _: (200, wire))
    row, = run.snapshot()
    assert row['response_validation'] == {'body_complete': complete, 'finish_reasons': ['stop'],
              'envelope_errors': [], 'assistant_nonwhitespace_characters': len(secret)}
    assert row['state'] == ('settled' if complete else 'uncertain')
    assert Decimal(row['accounted']) == Decimal('0.00001' if complete else row['reserved'])
    assert secret not in ledger.read_text()


def test_public_envelope_records_only_fixed_error_labels(tmp_path):
    ledger = tmp_path / 'ledger'
    run = budget(ledger)
    private = 'private upstream error message'
    event = {'error': {'message': private}, 'choices': [
        {'error': private, 'finish_reason': private, 'message': {'content': private}}]}
    run.request('memory', {'model': MODEL}, lambda _: (200, json.dumps(event).encode()))
    validation = run.snapshot()[0]['response_validation']
    assert validation['envelope_errors'] == ['upstream_error', 'choice_error']
    assert validation['finish_reasons'] == ['unknown']
    assert private not in ledger.read_text()


def test_dispatch_is_bound_to_one_exact_reserved_request(tmp_path):
    run = Budget(tmp_path / 'ledger', cap='1', context_tokens=100, prompt_per_million='1',
                 completion_per_million='2', max_completion_tokens=50, new_run=True)
    attempted = []
    def send(request):
        attempted.append(request)
        with pytest.raises(RuntimeError, match='run-owned reservation'):
            run.claim_dispatch(dict(request))
        run.claim_dispatch(request)
        with pytest.raises(RuntimeError, match='run-owned reservation'):
            run.claim_dispatch(request)
        return 200, b'{}'
    run.request('driver', {'model': MODEL}, send)
    with pytest.raises(RuntimeError, match='run-owned reservation'):
        run.claim_dispatch(attempted[0])
