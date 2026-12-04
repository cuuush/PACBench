"""Isolated-run harness: scratch Hermes homes, patched-clone driving, artifacts.

This is the generic side of a live benchmark run. It provisions scratch
``HERMES_HOME`` directories (never the user's live profile), drives turns
through the PACBench-owned Hermes clone with the benchmark patches applied, and
writes redacted artifacts. Provider specifics (which plugin, which store) arrive
as parameters — this module never imports a provider.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import time
from collections import deque
from copy import deepcopy
from datetime import datetime, timezone
from io import TextIOWrapper
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ISOLATED_TREE = REPO / "vendor" / "hermes-isolated"
ISOLATED_BIN = REPO / "vendor" / "venv-hermes-isolated" / "bin" / "hermes"
PATCH_RECORD = REPO / "patches" / "hermes-isolated.diff"

LEGACY_PROMPT_PROTOCOL = "simulated-now-prefix-v1"
PROMPT_PROTOCOL = "native-question-v2"

def question_prompt(text: str, at: str, protocol: str) -> str:
    if protocol == PROMPT_PROTOCOL:
        return text
    if protocol == LEGACY_PROMPT_PROTOCOL:
        return f"[Simulated now: {at}. Treat this as the current date and time for everything in this turn.]\n\n{text}"
    raise ValueError("Unknown question prompt protocol")


@dataclasses.dataclass
class TurnResult:
    prompt: str
    at: str
    answer: str
    tool_calls: list[dict]
    tool_results: list[dict]
    policy_blocks: int
    latency_s: float
    returncode: int
    stderr_tail: str
    raw_events: int
    session_id: str | None = None
    # M0 full diagnostics (§§41/42): complete stderr (never truncated — the
    # root cause lives here) plus the last non-empty stdout lines (quiet-text
    # answers and harness warnings print outside stream-json).
    stderr_full: str = ""
    stdout_tail: str = ""
    # §35 usage accounting: session-cumulative token counters from the clone's
    # terminal stream-json `result` event (`tokens.input/output`). Cumulative,
    # NOT per-turn: continuing sessions (`--resume`) grow these across turns,
    # so per-turn spend is the delta. None means the clone
    # reported no token stats for this turn — unknown stays unknown, never zero.
    session_input_tokens: int | None = None
    session_output_tokens: int | None = None
    provider_traces: list[dict] = dataclasses.field(default_factory=list)
    prefetch_context: str | None = None
    prefetch_provenance: dict | None = None
    context_isolation: dict | None = None
    session_started_at: str | None = None
    provider_clock: dict | None = None
    # Native stream emitter initialization -> terminal result. Unlike latency_s,
    # excludes process startup before emitter creation and cleanup after result.
    # This is a reported wall duration, not a provider retrieval measurement.
    native_result_duration_s: float | None = None
    clock_context: dict | None = None
    hermes_gateway: dict | None = None
    timed_out: bool = False
    wall_deadline_s: float | None = None
    lifecycle_timing: dict | None = None
    tool_policy_blocks: int | None = None  # Older receipts combine tool denials with verification failures.


def _check_paths(home: Path) -> None:
    """Refuse to run against a live profile. Fail closed, loudly."""
    text = str(home)
    for forbidden in ("/.hermes", ".hermes-agent"):
        if forbidden in text and "hermes-homes" not in text and "pacbench" not in text.lower():
            raise RuntimeError(f"refusing live-looking HERMES_HOME: {home}")
    home_str = str(home.resolve()) if home.exists() else text
    if home_str.rstrip("/") in (str(Path.home() / ".hermes"),):
        raise RuntimeError(f"refusing live HERMES_HOME: {home}")


def provision_home(home: Path, *, provider_plugin_src: Path | None,
                   provider_name: str, model: str = "muse-spark-1.3-contributor",
                   model_provider: str = "meta-ai",
                   model_base_url: str | None = None) -> dict:
    """Build a private provider home, without copying any authentication.

    Copy the selected plugin rather than symlinking a personal profile. Native
    dispatch enforces the exact provider allowlist; built-in memory stays off.
    Codex provisioning requires a new home so that it cannot erase a login.
    """
    if model_provider not in ('meta-ai', 'openai-codex', 'openrouter'):
        raise ValueError('Unsupported Hermes model provider')
    if model_provider == 'openai-codex':
        if model != 'gpt-6-luna':
            raise ValueError('The Codex condition requires the exact gpt-6-luna model')
        if model_base_url is not None:
            raise ValueError('Codex uses its native provider endpoint, not a custom URL')
    if model_provider == 'openrouter':
        from .openrouter_route import MODEL
        if model != MODEL:
            raise ValueError('OpenRouter requires the exact authorized model')
        if not model_base_url:
            raise ValueError('OpenRouter requires the guarded loopback transport')
        from .gateway_client import validate_route
        validate_route(model_base_url)
    _check_paths(home)
    if home.exists() and model_provider == 'openai-codex':
        raise ValueError('Refusing to replace an existing Codex Hermes home')
    if home.exists():
        shutil.rmtree(home)
    home.mkdir(parents=True)
    (home / "plugins").mkdir()

    record: dict = {"home": str(home), "provider": provider_name, "model": model,
                    "model_provider": model_provider,
                    "plugin_copied": False, "auth_copied": False}
    if provider_plugin_src is not None:
        dest = home / "plugins" / provider_name
        shutil.copytree(provider_plugin_src, dest)
        record["plugin_copied"] = True
        record["plugin_files"] = sum(1 for _ in dest.rglob("*") if _.is_file())

    if model_provider == 'meta-ai':
        from .gateway_client import client_settings, validate_route
        base_url = model_base_url or client_settings("pacbench-driver")[0]
        validate_route(base_url)
        model_config = {"default": model, "provider": model_provider, "base_url": base_url}
    elif model_provider == 'openrouter':
        model_config = {'default': model, 'provider': 'openrouter',
                        'base_url': model_base_url}
    else:
        # Hermes owns the OAuth Responses transport and its endpoint. A
        # separate, explicitly authorized Hermes login is needed; never copy
        # a Codex CLI refresh token into this scratch home.
        model_config = {"default": model, "provider": model_provider,
                        "api_mode": "codex_responses"}
    config = {
        "model": model_config,
        "updates": {"check": False},  # The benchmark already pins the Hermes revision.
        "kanban": {"dispatch_in_gateway": False, "notify_in_gateway": False},
        "memory": {"memory_enabled": False, "user_profile_enabled": False,
                   "provider": provider_name},
        "agent": {"disabled_toolsets": [
            "browser", "clarify", "code_execution", "coding", "computer_use",
            "connections", "context_engine", "cronjob", "debugging", "delegation",
            "desktop_ui", "discord", "discord_admin", "feishu_doc", "feishu_drive",
            "file", "homeassistant", "image_gen", "kanban", "project", "safe",
            "search", "session_search", "skills", "spotify", "terminal", "todo",
            "tts", "video", "video_gen", "vision", "web", "x_search",
        ]},
    }
    if model_provider == 'openrouter':
        # Full variant and tier slug; `only` excludes fallback providers.
        from .openrouter_route import ENDPOINT
        config['provider_routing'] = {'only': [ENDPOINT]}
        config['agent']['reasoning_effort'] = 'low'
        config['gateway'] = {'unmanaged_idle_exit_seconds': 0}  # The turn owner closes it after CLI detach.
    _write_yaml(home / "config.yaml", config)
    record["config_written"] = True
    return record


def _write_yaml(path: Path, data: dict) -> None:
    try:
        import yaml  # type: ignore
        path.write_text(yaml.safe_dump(data, default_flow_style=False))
    except ImportError:
        path.write_text(_to_yaml(data))


def _to_yaml(data: dict, indent: int = 0) -> str:
    lines = []
    pad = "  " * indent
    for key, value in data.items():
        if isinstance(value, dict):
            lines.append(f"{pad}{key}:")
            lines.append(_to_yaml(value, indent + 1))
        elif isinstance(value, list):
            lines.append(f"{pad}{key}:")
            for item in value:
                lines.append(f"{pad}  - {item}")
        else:
            lines.append(f"{pad}{key}: {value}")
    return "\n".join(lines) + "\n"


def turn_env(at: str, home: Path,
             allowlist: str,
             extra_env: dict | None = None) -> dict:
    """Environment for one isolated turn.

    MEMCAL_TODAY pins memcal's native clock (brief windows, write
    precedence) to the fictional now via the product's documented
    benchmark seam (`MEMCAL_TODAY`, memcal.db clock header). Without it
    the memcal brief renders the host week — observed 2026-09-21: brief
    said "(nothing known)" for host-week Sep 18–28 while the fictional
    2026-09-10 evidence sat in archive, and Hermes trusted the empty
    brief. Accepts the full ISO `at` (memcal splits day + time).
    """
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    from .source_policy import SOURCE_ARGUMENT_RULES
    env.update({
        "PACBENCH_SOURCE_ARGUMENT_RULES": json.dumps(SOURCE_ARGUMENT_RULES),
        "HERMES_HOME": str(home),
        "PACBENCH_NOW": at,
        "MEMCAL_TODAY": at,
        "PACBENCH_TOOL_ALLOWLIST": allowlist,
        "PACBENCH_NO_BUILTIN_MEMORY": "1",
        "PACBENCH_NO_SESSION_SEARCH": "1",
        "PACBENCH_CONTEXT_TRACE": str(home.parent / "context.jsonl"),
        "TERM": "dumb",
    })
    if extra_env:
        env.update(extra_env)
    # Integrated from audit/native-question-v2: neither inheritance nor an
    # explicit per-turn override may add instructions or disable native hooks.
    for key in ("HERMES_EPHEMERAL_SYSTEM_PROMPT", "HERMES_ENVIRONMENT_HINT",
                "HERMES_IGNORE_RULES", "HERMES_DESKTOP_TERMINAL"):
        env.pop(key, None)
    return env


def run_turn(prompt: str, *, at: str, home: Path, allowlist: str,
             extra_env: dict | None = None, timeout_s: float = 600.0,
             session_id: str | None = None, session_started_at: str | None = None, on_answer_ready=None) -> TurnResult:
    """Drive the verbatim question through a verified run-owned native gateway."""
    from .providers import require_live_trials_ready
    require_live_trials_ready()
    home = home.resolve()
    _check_paths(home)
    requested_at = at
    clock_record = None
    clock_adoptions_before = set()
    env = turn_env(at, home, allowlist, extra_env)
    from pacbench.context_isolation import NATIVE_QUESTION as NATIVE
    if env.get('PACBENCH_CLOCK_CONTEXT_PROTOCOL', NATIVE) != NATIVE:
        raise ValueError('New execution requires native-question-v2; historical instruction conditions are audit-only')
    if (home.parent / 'provider-clock.json').exists():
        from .hermes_gateway import require_simulated_clock_ready
        require_simulated_clock_ready(home.parent)
        from provider_adapters.honcho_clock import (
            VERSION,
            before_recovery,
            load,
            stage_turn,
        )
        recovery = env.get('PACBENCH_CLOCK_RECOVERY') == '1'
        if recovery:
            at, env = before_recovery(home.parent, at, env)
        else:
            env = stage_turn(home.parent, at, env)
        provider, _ = load(home.parent)
        clock_record = {'version': VERSION, 'requested_at': requested_at,
                        'actual_start_at': provider.now().isoformat(),
                        'role': 'recovery' if recovery else 'scripted',
                        'next_checkpoint': env.get('PACBENCH_CLOCK_NEXT_CHECKPOINT')}
        from provider_adapters.honcho_clock import adoption_files
        clock_adoptions_before = adoption_files(home.parent)
    prompt = question_prompt(prompt, at, PROMPT_PROTOCOL)
    env['PACBENCH_QUESTION_SHA256']=hashlib.sha256(prompt.encode()).hexdigest()
    session_started_at = session_started_at or at
    env['PACBENCH_SESSION_STARTED_AT'] = session_started_at
    from .context_isolation import actual_context, workspace_for
    workspace = workspace_for(home)
    env['TERMINAL_CWD'] = str(workspace)
    cmd = [str(ISOLATED_BIN), "chat", "-q", prompt, "-Q", "--format", "stream-json"]
    if session_id:
        cmd += ["--resume", session_id]
    provider_before = provider_trace_snapshot(env)
    context_trace = home.parent / 'context.jsonl'
    context_before = context_trace.read_bytes() if context_trace.exists() else b''
    from pacbench.workflows.native import trace_position
    api_inputs_before = trace_position(home.parent / 'api-inputs.jsonl')
    started = time.monotonic()
    gateway_witness = None
    timeout_note = None
    result = None
    try:
        from .hermes_gateway import turn_gateway
        with turn_gateway(home, ISOLATED_BIN.parent / "python", env, cwd=workspace,
                          startup_timeout=min(120.0, timeout_s)) as gateway_witness:
            remaining = timeout_s - (time.monotonic() - started)
            if remaining <= 0:
                raise subprocess.TimeoutExpired(cmd, timeout_s)
            if env.get('PACBENCH_PYTHON_CLOCK_FILE'):
                from pacbench.provider_clock import run_cli
                proc=run_cli(cmd,home=home,python=ISOLATED_BIN.parent/'python',env=env,
                    cwd=workspace,timeout=remaining,witness=gateway_witness)
                if clock_record and gateway_witness.get('question_accepted_at'):
                    clock_record['actual_start_at']=gateway_witness['question_accepted_at']
                    if clock_record['role']=='recovery':
                        at=datetime.fromisoformat(gateway_witness['question_accepted_at']).astimezone(
                            datetime.fromisoformat(requested_at).tzinfo).isoformat()
            else:
                if env.get('PACBENCH_STOP_FILE'):
                    from pacbench.process_cleanup import communicate_until_stop
                    child=subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,env=env,cwd=str(workspace))
                    out,err=communicate_until_stop(child,timeout=remaining,env=env)
                    proc=subprocess.CompletedProcess(cmd,child.returncode,out,err)
                else:
                    proc=subprocess.run(cmd,capture_output=True,text=True,timeout=remaining,env=env,cwd=str(workspace))
            gateway_witness['real_cli_result_received_at']=datetime.now(timezone.utc).isoformat()
            if on_answer_ready is not None and proc.returncode == 0:
                result = _parse_turn(prompt, at, proc, time.monotonic() - started)
                if result.session_id and result.answer.strip() and (not session_id or session_id == result.session_id):
                    preview = deepcopy(result)
                    preview.hermes_gateway = deepcopy(gateway_witness)
                    preview.provider_clock = deepcopy(clock_record)
                    preview.context_isolation = actual_context(home, preview.session_id, workspace)
                    _recover_tool_results(preview, home / 'state.db')
                    capture_turn_context(preview, home, env, api_inputs_before, context_before)
                    enforce_provider_tools(preview, env)
                    if not preview.policy_blocks and preview.context_isolation['state'] == 'pass':
                        on_answer_ready(preview)
    except subprocess.TimeoutExpired as exc:
        result = None
        timeout_note = f"Hermes turn timed out after {timeout_s}s (cmd: {' '.join(map(str, cmd))})"
        def decode(value):
            return value.decode(errors="replace") if isinstance(value, bytes) else value or ""
        proc = subprocess.CompletedProcess(cmd, -1, decode(exc.stdout), timeout_note + "\n" + decode(exc.stderr))
    elapsed = time.monotonic() - started
    if result is None:
        result = _parse_turn(prompt, at, proc, elapsed)
    else:
        result.latency_s = round(elapsed, 2)
    if timeout_note:
        result.timed_out = True
        result.stderr_tail = timeout_note
    result.wall_deadline_s = timeout_s
    result.session_started_at = session_started_at
    result.context_isolation = actual_context(home, result.session_id, workspace, capture=True)
    result.provider_clock = clock_record
    result.hermes_gateway = gateway_witness
    from pacbench.workflows.recording import measure_turn as measure
    result.lifecycle_timing=measure(result)
    capture_clock_adoption(result,home,workspace,clock_adoptions_before)
    if not result.timed_out and result.context_isolation['state'] != 'pass':
        result.policy_blocks += 1
    _recover_tool_results(result, home / "state.db")
    capture_turn_context(result, home, env, api_inputs_before, context_before)
    capture_prefetch_provenance(result,env)
    capture_provider_traces(result, env, provider_before)
    enforce_provider_tools(result, env)
    return result


def capture_clock_adoption(turn, home, workspace, before):
    if turn.provider_clock and turn.provider_clock.get('version')=='honcho-wall-clock-v5':
        from pacbench.provider_clock import audit_witness
        try:
            if (turn.hermes_gateway or {}).get('question_accepted_at'):
                turn.provider_clock['actual_start_at']=turn.hermes_gateway['question_accepted_at']
                if turn.provider_clock['role']=='recovery':
                    turn.at=datetime.fromisoformat(turn.hermes_gateway['question_accepted_at']).astimezone(
                        datetime.fromisoformat(turn.provider_clock['requested_at']).tzinfo).isoformat()
            config=json.loads((home.parent/'provider-clock.json').read_text())
            audit_witness(home.parent,vars(turn),config)
        except (OSError,ValueError,KeyError,TypeError,RuntimeError):
            turn.policy_blocks+=1
        return
    if not turn.provider_clock or turn.provider_clock.get('version') != 'honcho-wall-clock-v4':
        return
    from provider_adapters.honcho_clock import capture_turn_adoption
    value = capture_turn_adoption(home,workspace,before)
    turn.provider_clock['python_clock'] = value
    if value['state'] != 'pass':
        turn.policy_blocks += 1


def capture_prefetch_provenance(turn,env):
    if env.get('PACBENCH_PREFETCH_PROVENANCE'):
        from pacbench.source_policy import observe_prefetch as observe
        turn.prefetch_provenance=observe(json.loads(env['PACBENCH_PREFETCH_PROVENANCE']),turn.prefetch_context)


def capture_turn_context(turn, home, env, api_before, context_before):
    from pacbench.context_isolation import NATIVE_QUESTION as NATIVE
    from pacbench.context_isolation import delivery
    hooks = capture_prefetch(turn, home.parent / 'context.jsonl', context_before)
    if env.get('PACBENCH_API_INPUT_TRACE') and env.get('PACBENCH_CLOCK_CONTEXT_PROTOCOL')==NATIVE:
        from pacbench.workflows.native import appended_rows
        inputs = appended_rows(home.parent / 'api-inputs.jsonl', api_before)
        turn.clock_context = delivery(home.parent, turn, inputs=inputs, hooks=hooks,
                                      hook_offset=context_before.count(b'\n'), protocol=NATIVE)
        if turn.clock_context['state']!='pass':turn.policy_blocks+=1


def capture_prefetch(turn: TurnResult, path: Path, before: bytes) -> list:
    """Attribute one matching prefetch and return the verified appended hook rows.

    A failed startup can leave an earlier turn's final row in place. Missing,
    rotated, malformed or ambiguous evidence stays unknown, including when a
    subprocess times out after successful context injection.
    """
    turn.prefetch_context = None
    if not turn.session_id:
        return []
    try:
        with path.open('rb') as stream:
            if stream.read(len(before)) != before:
                return []
            with TextIOWrapper(stream, encoding='utf-8') as appended:
                rows = [json.loads(line) for line in appended]
        matches = [row for row in rows if isinstance(row, dict) and
                   row.get('session_id') == turn.session_id and row.get('query') == turn.prompt]
        if len(matches) == 1 and isinstance(matches[0].get('prefetch'), str):
            turn.prefetch_context = matches[0]['prefetch']
        return rows
    except (OSError, UnicodeError, ValueError):
        return []



def task_file_snapshot(env: dict) -> dict:
    root = env.get('PACBENCH_PROVIDER_TRACE_ROOT')
    records={str(p):p.read_bytes() for p in Path(root).glob('projects/*/task-history/**/tsk-*.json')} if root else {}
    honcho=env.get('PACBENCH_HONCHO_TRACE_FILE')
    if honcho:
        from pacbench.workflows.native import trace_position
        records[honcho] = trace_position(Path(honcho))
    return records


def provider_trace_snapshot(env: dict) -> dict:
    records = task_file_snapshot(env)
    if env.get('HINDSIGHT_MODE') == 'local_external':
        from pacbench.providers.hindsight_evidence import KEY, snapshot
        records[KEY] = snapshot(env)
    return records


def honcho_tool_trace(data, turn):
    """Publish native tool evidence only; private prompts/reasoning stay private."""
    if data.get('task_type')!='dialectic_chat':return None
    messages=data.get('input',{}).get('messages',[])
    text=messages[-1].get('content','') if messages else ''
    query=(text.split('\n\n## Relevant Observations',1)[0].removeprefix('Query: ').strip()
           if isinstance(text,str) and text.startswith('Query: ') else None)
    queries={(c.get('input',c.get('arguments',{})) or {}).get('query')
             for c in turn.tool_calls if c.get('name')=='honcho_reasoning'}
    calls=[{'toolName':c['tool_name'],'args':c.get('tool_input',{}),
            'result':c.get('tool_result'),'metadata':c.get('tool_result_metadata',{})}
           for c in data.get('output',{}).get('tool_calls',[]) or []]
    return {'provider':'honcho','attribution':'explicit-query-match' if query in queries else 'background-or-prefetch',
            'record':{'timestamp':data['timestamp'],'model':data.get('model'),'query':query,'toolCalls':calls},
            'scope':'Native reasoning completed during the turn. Query matching identifies explicit Hermes requests; other work may be asynchronous.'}


def capture_provider_traces(turn: TurnResult, env: dict, before: dict) -> None:
    """Observe native provider task journals, including prefetch, without changing tools."""
    if env.get('HINDSIGHT_MODE') == 'local_external':
        from pacbench.providers.hindsight_evidence import KEY, capture
        turn.provider_traces.extend(capture(env, before.get(KEY, {}), turn))
    for filename, content in task_file_snapshot(env).items():
        if before.get(filename) == content:
            continue
        try:
            def redacted(text):
                for key in ('OPENAI_API_KEY', 'OPENAI_COMPATIBLE_API_KEY', 'SUPERMEMORY_API_KEY'):
                    if env.get(key):
                        text = text.replace(env[key], '<redacted>')
                return text

            if filename == env.get('PACBENCH_HONCHO_TRACE_FILE'):
                from pacbench.workflows.native import appended_rows
                for row in appended_rows(Path(filename), before.get(filename)):
                    trace = honcho_tool_trace(row, turn)
                    if trace:
                        turn.provider_traces.append(json.loads(redacted(json.dumps(trace, ensure_ascii=False))))
                continue
            record = json.loads(redacted(content.decode()))
            trace = {'file': filename, 'record': record}
            project = next((p for p in Path(filename).parents if p.parent.name == 'projects'), None)
            if project and record.get('type') == 'query':
                query_records = []
                for p in (project / 'query-log').glob('qry-*.json'):
                    query_text = p.read_text()
                    data = json.loads(redacted(query_text))
                    if data.get('taskId') == record.get('taskId'):
                        query_records.append(data)
                trace['query_records'] = query_records
            turn.provider_traces.append(trace)
        except (ValueError, UnicodeError, TypeError, AttributeError, KeyError):
            turn.provider_traces.append({'file': filename, 'provider': 'honcho' if filename==env.get('PACBENCH_HONCHO_TRACE_FILE') else None,
                                         'error': 'Native task journal could not be decoded'})


def enforce_provider_tools(turn: TurnResult, env: dict) -> None:
    """Fail any non-provider attempt, even if Hermes rejected it before dispatch."""
    if env.get("PACBENCH_PROVIDER_ONLY") != "1":
        return
    allowed = {n.strip() for n in env.get("PACBENCH_TOOL_ALLOWLIST", "").split(",")
               if n.strip() and "*" not in n}
    from .source_policy import SOURCE_ARGUMENT_RULES, source_read_blocked
    rules = json.loads(env.get('PACBENCH_SOURCE_ARGUMENT_RULES', json.dumps(SOURCE_ARGUMENT_RULES)))
    forbidden = [c for c in turn.tool_calls if c.get("name") not in allowed or
                 source_read_blocked(c.get("name"),c.get("input",c.get("arguments",{})),rules)]
    turn.policy_blocks = max(turn.policy_blocks, len(forbidden))
    if forbidden:
        turn.tool_policy_blocks = max(getattr(turn, 'tool_policy_blocks', 0) or 0, len(forbidden))


def _recover_tool_results(turn: TurnResult, state_db: Path) -> None:
    """Use Hermes's saved tool messages when stream-json clipped their output."""
    if not turn.session_id or not turn.tool_results or not state_db.exists():
        return
    call_id = 'tool_call_id' if any('tool_call_id' in r for r in turn.tool_results) else 'NULL'
    try:
        with sqlite3.connect(f"file:{state_db}?mode=ro", uri=True) as db:
            rows = db.execute(
                f"SELECT tool_name, content, {call_id} FROM messages WHERE session_id = ? "
                "AND role = 'tool' ORDER BY id DESC LIMIT ?",
                (turn.session_id, len(turn.tool_results))).fetchall()
    except sqlite3.Error:
        return
    rows.reverse()
    if (len(rows) != len(turn.tool_results) or
            any(name != result["tool"] or not isinstance(content, str) or
                result.get('tool_call_id', stored_id) != stored_id
                for result, (name, content, stored_id) in zip(turn.tool_results, rows))):
        return
    for result, (_, content, _) in zip(turn.tool_results, rows):
        if len(result["text"]) == 5003 and result["text"].endswith("..."):
            result["stream_preview"] = result["text"]
        result["text"] = content
        result["truncated"] = False
        result["capture"] = "hermes_session_db"


def _parse_turn(prompt: str, at: str, proc: subprocess.CompletedProcess,
                latency: float) -> TurnResult:
    answer_parts: list[str] = []
    tool_calls: list[dict] = []
    tool_results: list[dict] = []
    blocks = 0
    events = 0
    text_deltas: list[str] = []
    result_text = ""
    session_id: str | None = None
    session_in: int | None = None
    session_out: int | None = None
    native_result_duration_s: float | None = None
    stdout_tail = deque(maxlen=60)
    fallback = ""
    stderr_text = proc.stderr or ""
    # Iterate physical lines without copying the entire stream into a list.
    # Unicode paragraph separators belong to the answer or tool result.
    stdout = (proc.stdout or "").replace("\r\n", "\n").replace("\r", "\n")
    for record in re.finditer(r".+", stdout):
        raw_line = record[0]
        line = raw_line.strip()
        if not line:
            continue
        stdout_tail.append(raw_line)
        if not line.startswith("{"):
            if "tirith security scanner" not in line:
                fallback = line
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        events += 1
        if not session_id and isinstance(event.get("session_id"), str):
            session_id = event["session_id"]
        kind = event.get("type", "")
        if kind in ("tool_call", "tool_use", "function_call"):
            tool_calls.append(event)
        elif kind in ("tool_result", "tool_response"):
            text = json.dumps(event)
            if "PACBENCH-BLOCKED" in text:
                blocks += 1
            tool_results.append(_summarize_tool_result(event, limit=200_000))
        elif kind == "text":
            # Streaming delta of the assistant message.
            delta = event.get("text") or ""
            if isinstance(delta, str) and delta:
                text_deltas.append(delta)
        elif kind == "result":
            # Keep the original complete subprocess latency; record the native
            # timing separately so slow shutdown is not attributed to recall.
            native_result_duration_s = None
            reported = event.get("duration_ms")
            if isinstance(reported, (int, float)) and not isinstance(reported, bool):
                try:
                    duration = float(reported)
                    if math.isfinite(duration) and duration >= 0:
                        native_result_duration_s = duration / 1000
                except OverflowError:
                    pass
            # Final turn payload: full answer text (preferred over deltas).
            text = event.get("text") or ""
            if isinstance(text, str) and text:
                result_text = text
            # §35: session-cumulative token counters (see TurnResult). The
            # terminal result carries the session totals; per-turn spend is
            # the delta across turns in one session. A missing
            # `tokens` mapping means unreported (None), never zero.
            tokens = event.get("tokens")
            if isinstance(tokens, dict):
                try:
                    if tokens.get("input") is not None:
                        session_in = int(tokens["input"])
                    if tokens.get("output") is not None:
                        session_out = int(tokens["output"])
                except (TypeError, ValueError):
                    pass
        elif kind in ("assistant", "message", "response", "final"):
            text = event.get("text") or event.get("content") or event.get("message") or ""
            if isinstance(text, list):
                text = " ".join(str(p.get("text", p)) if isinstance(p, dict) else str(p)
                                for p in text)
            if text:
                answer_parts.append(str(text))
    answer = result_text or "\n".join(answer_parts) or "".join(text_deltas) or fallback
    stderr_lines = stderr_text.splitlines()
    return TurnResult(prompt=prompt, at=at, answer=answer,
                      tool_calls=tool_calls, tool_results=tool_results,
                      policy_blocks=blocks, tool_policy_blocks=blocks,
                      latency_s=round(latency, 2), returncode=proc.returncode,
                      stderr_tail="\n".join(stderr_lines[-8:]),
                      stderr_full=stderr_text,
                      stdout_tail="\n".join(stdout_tail),
                      session_input_tokens=session_in,
                      session_output_tokens=session_out,
                      native_result_duration_s=native_result_duration_s,
                      raw_events=events, session_id=session_id)


def _summarize_tool_result(event: dict, limit: int = 2000) -> dict:
    """Compact a tool-result event for artifacts (name + truncated payload).

    Results can be large (archive dumps); the text is synthetic corpus evidence,
    truncated with an explicit flag so reviewers know the cap. Used for §34
    failure classification (did retrieved evidence reach Hermes?).
    """
    payload = event.get("result")
    if payload is None:
        payload = event.get("output")
    if payload is None:
        payload = event.get("text", "")
    text = payload if isinstance(payload, str) else json.dumps(payload)
    stream_clipped = len(text) == 5003 and text.endswith("...")
    truncated = len(text) > limit or stream_clipped
    policy_blocked = "PACBENCH-BLOCKED" in text
    try:
        decoded = json.loads(text)
    except (TypeError, ValueError):
        decoded = None
    tool_error = isinstance(decoded, dict) and "error" in decoded
    return {
        "tool": event.get("tool") or event.get("name") or "",
        **({"tool_call_id": event["tool_call_id"]} if "tool_call_id" in event else {}),
        "success": bool(event.get("success", event.get("error") is None))
                   and not event.get("is_error", False) and not policy_blocked and not tool_error,
        "policy_blocked": policy_blocked,
        "text": text[:limit],
        "truncated": truncated,
        "capture": "stream_json_preview" if stream_clipped else "stream_json",
    }


#: Usage-accounting keys that must survive artifact redaction. Token *counts*
#: (ints/None) are cost telemetry, never bearer secrets — but every one of
#: these names contains the substring "token", so the secret-substring rule
#: below would scrub them (it once turned a whole pilot's usage block into
#: "<redacted>"). Exact-match allowlist: a real credential never lives under
#: exactly these keys in PACBench artifacts (driver auth comes only from the
#: process environment, never from artifact structures).
_TOKEN_COUNT_KEYS = frozenset({
    "tokens",
    "input_tokens", "output_tokens",
    "prompt_tokens", "completion_tokens",
    "total_tokens", "cached_tokens",
    "cache_read_tokens", "cache_write_tokens", "reasoning_tokens",
    "session_input_tokens", "session_output_tokens",
    "turn_input_tokens", "turn_output_tokens",
    "turns_with_tokens", "turns_total",
})


def redact(obj: object) -> object:
    """Strip anything that looks like a credential from an artifact structure."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in _TOKEN_COUNT_KEYS:
                out[k] = redact(v)
            elif any(s in k.lower() for s in
                     ("token", "secret", "auth", "key", "bearer",
                      "credential", "password")):
                out[k] = "<redacted>"
            else:
                out[k] = redact(v)
        return out
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    if isinstance(obj, str) and len(obj) > 24 and obj[:4] in ("sk-", "xai", "ghu_"):
        return "<redacted>"
    return obj


def run_manifest(record: dict) -> dict:
    """Assemble the immutable run manifest (patches + versions + selections)."""
    manifest = {
        **record,
        "pacbench_repo": str(REPO),
        "hermes_tree": str(ISOLATED_TREE),
        "hermes_pin": _read_pin(),
        "hermes_patches_sha256": _sha(PATCH_RECORD),
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    return redact(manifest)


def _read_pin() -> str:
    pin = REPO / "vendor" / "HERMES_PIN"
    if pin.exists():
        for line in pin.read_text().splitlines():
            if line.startswith("HERMES_PIN="):
                return line.split("=", 1)[1].strip()
    return "unknown"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else "missing"
