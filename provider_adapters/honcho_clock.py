"""A run-owned Honcho calendar; the harness and spending gateway stay real.

Only native wall clocks change. Queue rows, source timestamps, native batching
settings and monotonic timers are never edited. App processes are paused around
each clock step so a claim cannot start between the final DB check and the step.
This records an observed idle boundary, not proof about arbitrary in-memory work.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import uuid
import urllib.request
from email.utils import parsedate_to_datetime

from pacbench.evidence_store import save
from pacbench.provider_clock import LIBRARY, LIBRARY_SHA256, LEGACY_LIBRARY_SHA256, ProviderClock
from .honcho_local import read_database

VERSION = 'honcho-wall-clock-v5'
SUPPORTED = ('honcho-wall-clock-v1','honcho-wall-clock-v2','honcho-wall-clock-v3','honcho-wall-clock-v4', VERSION)
START_TOLERANCE_S = 5
STARTUP_LEAD_S = 8
BUSY_FIELDS = ('claims', 'eligible', 'embeddings', 'busy_connections')
CONFIG = 'provider-clock.json'


def create(root: Path, at: str) -> ProviderClock:
    if hashlib.sha256(LIBRARY.read_bytes()).hexdigest() != LIBRARY_SHA256:
        raise RuntimeError('Install the pinned provider clock runtime before native setup')
    clock = ProviderClock(root / 'provider-clock', datetime.fromisoformat(at))
    from pacbench.python_provider_clock import package_metadata, VERSION as PYTHON_CLOCK, PACKAGE_C_SHA256
    metadata = package_metadata()
    from pacbench import clock_dispatch
    save(root / CONFIG, {'version': VERSION, 'initial_at': at,
        'library_sha256': LIBRARY_SHA256, 'clock_directory': str(clock.directory),
        'wall_speed': 1, 'monotonic': 'real', 'gateway_clock': 'real',
        'suspend_during_benchmark_overhead': True,
        'overhead_fallback': 'native-clock-runs; no rewind; scripted checkpoint gates remain enforced',
        'source_timestamps': 'unchanged', 'native_batching': 'unchanged',
        'dispatch_condition':{'version':clock_dispatch.VERSION,'startup':clock_dispatch.PRELUDE,
            'lead_seconds':STARTUP_LEAD_S,'source_sha256':hashlib.sha256(Path(clock_dispatch.__file__).read_bytes()).hexdigest()},
        'python_clock':{**metadata,'protocol':PYTHON_CLOCK,'extensions_by_abi':PACKAGE_C_SHA256,
                        'os_clock':'real','tls_clock':'real','shared_offset':'per-read; no polling'},
        'scope': 'PostgreSQL uses libfaketime; Python API/deriver/Hermes use shared-offset time-machine; TLS/OS remain real'})
    return clock


def enabled(root: Path) -> bool:
    return (root / CONFIG).exists()


def load(root: Path):
    config = json.loads((root / CONFIG).read_text())
    if config['version'] != VERSION or config['library_sha256'] != LIBRARY_SHA256:
        raise RuntimeError('Unrecognized native provider clock condition')
    directory = root / 'provider-clock'
    if directory.resolve() != Path(config['clock_directory']).resolve():
        raise RuntimeError('Provider clock belongs to another run')
    return ProviderClock.attach(directory), config


def docker_clock_args(clock):
    # Mount the directory, not the offset inode: atomic replacements must be
    # visible inside PostgreSQL. The canary verified this exact library ABI.
    return ['--user', '999:999',
        '--mount', f'type=bind,src={LIBRARY},dst=/pacbench-clock-lib.so,readonly',
        '--mount', f'type=bind,src={clock.directory},dst=/pacbench-clock,readonly',
        '-e', 'LD_PRELOAD=/pacbench-clock-lib.so',
        '-e', 'FAKETIME_TIMESTAMP_FILE=/pacbench-clock/offset',
        '-e', 'FAKETIME_NO_CACHE=1', '-e', 'FAKETIME_DONT_FAKE_MONOTONIC=1']


def instant(value):
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError('clock evidence lacks timezone')
    return result


def _startup_clocks_agree(startup):
    # Older receipts used one reference time for both reads.
    api = startup.get('api_sample', startup)
    api_at = instant(api['provider_at'])
    db_at = instant(startup['provider_at'])
    elapsed = instant(startup['real_at']) - instant(api['real_at'])
    tolerance = timedelta(seconds=START_TOLERANCE_S)
    return (elapsed >= timedelta(0) and db_at >= api_at and abs((db_at-api_at)-elapsed) <= tolerance
            and abs(instant(startup['api_date'])-api_at) <= tolerance
            and abs(instant(startup['db_at'])-db_at) <= tolerance)


def database_time(config):
    return read_database(config['container'], 'SELECT to_json(clock_timestamp())',
                         'Native Honcho database clock unavailable', timeout=90)


def register(root, container, endpoint, processes):
    clock, config = load(root)
    config.update(container=container, endpoint=endpoint,
                  processes={name: proc.pid for name, proc in processes.items()})
    save(root / CONFIG, config)
    # Independent native API evidence, rather than assuming its env was honored.
    with urllib.request.urlopen(endpoint + '/health', timeout=5) as response:
        observed = parsedate_to_datetime(response.headers['Date'])
    api_sample = {'real_at': datetime.now(timezone.utc).isoformat(), 'provider_at': clock.now().isoformat()}
    db_at = database_time(config)
    startup = {'version': VERSION, 'api_sample': api_sample, 'api_date': observed.isoformat(), 'db_at': db_at,
               'real_at': datetime.now(timezone.utc).isoformat(), 'provider_at': clock.now().isoformat(),
               'library_sha256': LIBRARY_SHA256, 'monotonic': 'real'}
    if not _startup_clocks_agree(startup):
        raise RuntimeError('Native API and database did not adopt the same provider clock')
    startup['python_adoptions'] = {name:read_adoption(root,proc.pid,role=name) for name,proc in processes.items()}
    save(root / 'provider-clock-startup.json', startup)


def verify_adoption(root, value, *, role):
    _, config = load(root)
    return _check_adoption(root, config, value, role)


def _check_adoption(root, config, value, role):
    expected = config['python_clock']
    if (value.get('protocol') != expected['protocol'] or value.get('version') != expected['version'] or
            value.get('python_sha256') != expected['python_sha256'] or
            value.get('extension_sha256') != expected['extensions_by_abi'].get(value.get('abi')) or
            value.get('bootstrap_sha256') != expected['bootstrap_sha256'] or
            value.get('clock_file') != str(root.resolve()/'provider-clock/offset') or
            value.get('os_clock') != 'real' or value.get('tls_clock') != 'real' or value.get('role') != role):
        raise RuntimeError('Python provider clock adoption differs from declared runtime')
    return value


def read_adoption(root, pid, *, role):
    path=root/'provider-clock/python-adoptions'/(str(pid)+'.json')
    value=json.loads(path.read_text())
    if value.get('pid') != pid:
        raise RuntimeError('Python provider clock PID differs')
    return verify_adoption(root,value,role=role)


def adoption_files(root):
    return {path.name for path in (root/'provider-clock/python-adoptions').glob('*.json')}


def capture_turn_adoption(home, workspace, before):
    root=home.parent
    rows=[]
    try:
        for path in (root/'provider-clock/python-adoptions').glob('*.json'):
            if path.name in before:continue
            value=json.loads(path.read_text())
            if value.get('role')=='hermes' and value.get('home')==str(home.resolve()) and value.get('cwd')==str(workspace.resolve()):
                rows.append(verify_adoption(root,value,role='hermes'))
        if len(rows) != 1:
            raise RuntimeError('Expected one fresh Hermes Python clock adoption')
        return {'state':'pass','adoption':rows[0]}
    except (OSError,ValueError,KeyError,TypeError,RuntimeError) as exc:
        return {'state':'fail','reason':type(exc).__name__}


def python_environment(clock, env):
    child=clock.python_environment(env)
    child['PACBENCH_PYTHON_CLOCK_ROLE']='hermes'
    return child


def _literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def snapshot(root, ids=(), observer='hermes'):
    """Fresh read-only native telemetry. Never infer enrollment from counters."""
    _, config = load(root)
    defaults = json.loads((root / 'native-processing-settings.json').read_text())['deriver']
    target = int(defaults['REPRESENTATION_BATCH_WORK_UNIT_TARGET_TOKENS'])
    age = int(defaults['REPRESENTATION_BATCH_MAX_AGE_SECONDS'])
    if target <= 0 or age <= 0 or defaults['FLUSH_ENABLED']:
        raise RuntimeError('Simulated clock requires unchanged native batching defaults')
    identifiers = ','.join(_literal(i) for i in ids) or 'NULL'
    sql = f"""WITH units AS (
        SELECT work_unit_key FROM queue WHERE NOT processed GROUP BY work_unit_key
      ), stats AS (
        SELECT q.work_unit_key,SUM(m.token_count) AS tokens,MIN(q.created_at) AS oldest
        FROM queue q JOIN messages m ON m.id=q.message_id
        WHERE NOT q.processed AND q.work_unit_key LIKE 'representation:%'
        GROUP BY q.work_unit_key
      ), eligible AS (
        SELECT u.work_unit_key FROM units u LEFT JOIN stats s USING(work_unit_key)
        WHERE NOT EXISTS (SELECT 1 FROM active_queue_sessions a WHERE a.work_unit_key=u.work_unit_key)
        AND (u.work_unit_key NOT LIKE 'representation:%' OR coalesce(s.tokens,0)>={target}
             OR s.oldest<=now()-make_interval(secs=>{age}))
      ) SELECT json_build_object(
        'db_now',clock_timestamp(),
        'claims',(SELECT count(*) FROM active_queue_sessions),
        'eligible',(SELECT count(*) FROM eligible),
        'pending',(SELECT count(*) FROM queue WHERE NOT processed),
        'embeddings',(SELECT count(*) FROM message_embeddings WHERE sync_state='pending'),
        'busy_connections',(SELECT count(*) FROM pg_stat_activity
            WHERE datname=current_database() AND pid<>pg_backend_pid()
            AND backend_type='client backend' AND state<>'idle'),
        'next_eligible_at',(SELECT min(oldest)+make_interval(secs=>{age}) FROM stats),
        'errors',(SELECT coalesce(json_agg(json_build_object('id',q.id,'task_type',q.task_type,
                        'session_name',s.name)), '[]'::json)
                  FROM queue q LEFT JOIN sessions s ON s.id=q.session_id WHERE q.error IS NOT NULL),
        'messages',(SELECT coalesce(json_agg(json_build_object(
            'id',m.public_id,'queue_id',q.id,'processed',q.processed,
            'has_error',q.error IS NOT NULL)), '[]'::json)
            FROM messages m JOIN queue q ON q.message_id=m.id AND q.task_type='representation'
                 AND q.workspace_name=m.workspace_name
            WHERE m.public_id IN ({identifiers})
              AND q.payload->'observers' @> jsonb_build_array({_literal(observer)}::text)))"""
    return read_database(config['container'], sql, 'Native simulated-clock queue telemetry unavailable', timeout=90)


def conclusion_witnesses(root, ids, observer):
    """Read persistent native citations after successful queue cleanup."""
    _,config=load(root)
    identifiers=','.join(_literal(i) for i in ids) or 'NULL'
    sql=f"""SELECT coalesce(json_agg(x),'[]'::json) FROM (
      SELECT m.public_id AS id,m.session_name AS session_id,
        m.metadata->>'source_id' AS source_id,d.observer,
        array_agg(DISTINCT d.id) AS conclusion_ids
      FROM messages m JOIN conclusion_source_messages cs
        ON cs.message_id=m.public_id AND cs.tenant_id=m.tenant_id AND cs.workspace_name=m.workspace_name
      JOIN documents d ON d.id=cs.conclusion_id AND d.tenant_id=cs.tenant_id AND d.workspace_name=cs.workspace_name
      WHERE m.public_id IN ({identifiers}) AND d.observer={_literal(observer)} AND d.deleted_at IS NULL
      GROUP BY m.public_id,m.session_name,m.metadata,d.observer) x"""
    return read_database(config['container'], sql, 'Persistent native conclusion telemetry unavailable')


def citation_coverage(citations, acknowledgments):
    expected={m['id']:(a['session_id'],a['observer']['peer_id'],m.get('metadata',{}).get('source_id'))
        for a in acknowledgments for m in a['messages']}
    seen=set()
    for row in citations:
        identifier=row.get('id')
        if (identifier in seen or identifier not in expected or
            (row.get('session_id'),row.get('observer'),row.get('source_id'))!=expected[identifier] or
            not row.get('source_id') or not isinstance(row.get('conclusion_ids'),list) or
            not row['conclusion_ids'] or any(not isinstance(i,str) or not i for i in row['conclusion_ids'])):
            raise ValueError('Native conclusion citation does not bind the submitted message and observer')
        seen.add(identifier)
    return seen


def cleaned_queue_coverage(evidence, history, *, retention_seconds, not_before=None):
    """An enrolled row disappearing inside error retention is native success.

    This is independent of extraction: a successful batch need not cite every
    acknowledgment. Never synthesize processed=True on the original witness.
    """
    if not history or retention_seconds <= 0 or not_before is None:return set()
    final=history[-1]
    if any(final.get(k)!=0 for k in ('claims','pending','embeddings')) or final.get('errors'):return set()
    # Chronological enrollment is after the original source time. This lower
    # bound also covers time before the first poll; a recently observed old
    # error must never become a successful-cleanup witness.
    start=datetime.fromisoformat(not_before)
    end=datetime.fromisoformat(final['db_now'])
    if not 0 <= (end-start).total_seconds() < retention_seconds:return set()
    remaining={r['queue_id'] for r in final.get('messages',[])}
    return {r['id'] for r in evidence if r.get('has_error') is False and r['queue_id'] not in remaining}


def _docker(config, *args):
    environment = {k:v for k,v in os.environ.items() if k not in {
        'DOCKER_HOST','DOCKER_CONTEXT','DOCKER_TLS','DOCKER_TLS_VERIFY','DOCKER_CERT_PATH'}}
    return subprocess.run(['docker','--host=unix:///var/run/docker.sock',*args],
        env=environment,capture_output=True,text=True,timeout=15)


def _process_started(pid):
    try:
        fields = (Path('/proc')/str(pid)/'stat').read_text().split(') ')[1].split()
        return None if fields[0] == 'Z' else fields[19]
    except OSError:
        return None


def watch_overhead(root, marker, owner, started):
    """A separate real-clock process stops native work if its owner is killed."""
    while marker.exists():
        try: abort=json.loads(marker.read_text()).get('abort',False)
        except FileNotFoundError:return
        if abort or _process_started(owner) != started:
            _, config = load(root)
            _docker(config,'unpause',config['container'])
            from pacbench.process_cleanup import cleanup_run_processes
            cleanup_run_processes(root)
            stopped = _docker(config,'stop','--time','5',config['container'])
            save(root/'provider-clock-interrupted.json',{
                'version':VERSION,'state':'interrupted','scored':False,
                'real_at':datetime.now(timezone.utc).isoformat(),
                'database_stopped':stopped.returncode == 0,
                'reason':('Native suspension cleanup failed' if abort else
                          'Benchmark owner exited during runtime suspension')})
            marker.unlink(missing_ok=True)
            return
        time.sleep(.2)


@contextmanager
def benchmark_overhead(root, roles):
    """Exclude judging at an observed idle boundary, with real-clock cleanup.

    Snapshots cannot prove arbitrary in-memory quiescence. Monotonic timers keep
    running while suspended; no active observed native work is paused here.
    """
    clock, config = load(root)
    from pacbench.usage import activity_snapshot as cost_snapshot
    stack = ExitStack(); database_paused = False; frozen = None
    unexcluded_reason = None; running_started = None; running_provider = None
    running_offset = None; running_db = None; pause_failure = None
    real_started = datetime.now(timezone.utc)
    marker = clock.directory / ('overhead-' + uuid.uuid4().hex + '.json')
    save(marker, {'owner':os.getpid(),'started':_process_started(os.getpid())})
    watcher = subprocess.Popen([sys.executable,'-m','provider_adapters.honcho_clock',
        '--watch-overhead',str(root.resolve()),str(marker),str(os.getpid()),_process_started(os.getpid())],
        cwd=Path(__file__).resolve().parents[1], start_new_session=True,
        stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    try:
        stack.enter_context(paused_apps(root))
        state = snapshot(root)
        # A just-suspended API thread may own the shared accounting lock.
        # Never wait on a suspended owner: unavailable accounting takes the
        # existing native-work-active path, resuming apps before judging.
        usage = cost_snapshot(roles, nonblocking=True)
        busy_model = usage.get('state') != 'captured' or any(
            c.get('role') == 'memory_provider' and c.get('finished') is None
            for c in usage.get('calls',[]))
        if busy_model or any(state[k] for k in ('claims','eligible','embeddings','busy_connections')):
            stack.close()  # Native work proceeds concurrently; never suspend it for a judge.
            unexcluded_reason = 'native-work-active'
        else:
            paused = _docker(config,'pause',config['container'])
            if paused.returncode:
                inspected = _docker(config,'inspect','--format','{{json .State}}',config['container'])
                try: inspection=json.loads(inspected.stdout)
                except (ValueError,TypeError):inspection={}
                if ('freezer not supported' not in (paused.stderr or '').lower() or inspected.returncode or
                        inspection.get('Paused') is not False or inspection.get('Running') is not True):
                    raise RuntimeError('Cannot suspend the native database for benchmark overhead')
                # A managed runtime may lack cgroup.freeze. Do not rebase an
                # unpaused database: let all native processes and clocks run.
                stack.close()
                unexcluded_reason = 'container-freezer-unavailable'
                error=paused.stderr.strip()
                pause_failure={'returncode':paused.returncode,'error':error,
                    'error_sha256':hashlib.sha256(error.encode()).hexdigest(),
                    'inspection':{k:inspection[k] for k in ('Running','Paused')}}
            else:
                database_paused = True
                frozen = clock.now()  # Read after the cgroup is actually stopped.
        if unexcluded_reason:
            running_db=database_time(config)
            running_started = datetime.now(timezone.utc)
            running_provider = clock.now()
            running_offset=hashlib.sha256(clock.path.read_bytes()).hexdigest()
        yield
    finally:
        try:
            if database_paused:
                def stopped():
                    inspected = _docker(config,'inspect','--format','{{.State.Paused}}',config['container'])
                    return (inspected.returncode == 0 and inspected.stdout.strip() == 'true' and
                        all((Path('/proc')/str(pid)/'stat').read_text().split(') ')[1][0] in 'Tt'
                            for pid in config['processes'].values()))
                try:
                    clock.resume_suspended(frozen,stopped)
                finally:
                    resumed = _docker(config,'unpause',config['container'])
                    if resumed.returncode:
                        raise RuntimeError('Native database did not resume after benchmark overhead')
                    database_paused = False
                db_after = database_time(config)
                if abs((instant(db_after)-frozen).total_seconds()) > 3:
                    raise RuntimeError('Native database clock changed during excluded benchmark overhead')
                with (root/'provider-clock-steps.jsonl').open('a') as stream:
                    stream.write(json.dumps({'version':VERSION,'kind':'benchmark-overhead',
                        'real_started_at':real_started.isoformat(),
                        'real_at':datetime.now(timezone.utc).isoformat(),
                        'provider_at':frozen.isoformat(),'db_after':db_after,
                        'pre_step':state,'database_paused':True})+'\n')
            elif running_started is not None:
                record={'version':'native-running-overhead-v1','clock_protocol':VERSION,
                    'reason':unexcluded_reason,'database_paused':False,'native_clock_running':True,
                    'offset_adjustment':False,'real_started_at':running_started.isoformat(),
                    'provider_started_at':running_provider.isoformat(),'db_started_at':running_db,
                    'offset_before_sha256':running_offset,'pause_failure':pause_failure}
                try:
                    db_after=database_time(config)
                    record.update(state='observed',real_finished_at=datetime.now(timezone.utc).isoformat(),
                        provider_finished_at=clock.now().isoformat(),db_finished_at=db_after,
                        offset_after_sha256=hashlib.sha256(clock.path.read_bytes()).hexdigest())
                except Exception as exc:
                    record.update(state='unverified',error_class=type(exc).__name__)
                with (root/'provider-clock-running-overhead.jsonl').open('a') as stream:
                    stream.write(json.dumps(record)+'\n')
        finally:
            try:
                stack.close()
            finally:
                if database_paused:
                    # Keep the external cleanup process alive even though this
                    # owner is alive: it must retry unpause and stop the arm.
                    save(marker,{'abort':True})
                    watcher.wait(timeout=30)
                else:
                    marker.unlink(missing_ok=True)
                    try: watcher.wait(timeout=3)
                    except subprocess.TimeoutExpired: watcher.terminate(); watcher.wait(timeout=3)


@contextmanager
def paused_apps(root):
    """Pause only verified run-owned process groups; always resume in finally."""
    _, config = load(root)
    stopped = []
    try:
        for name, pid in config['processes'].items():
            proc = Path('/proc') / str(pid)
            expected = 'src.main:app' if name == 'api' else 'src.deriver'
            if (pid == os.getpid() or os.getpgid(pid) != pid or
                    (proc / 'cwd').resolve() != root.resolve() or
                    expected not in (proc / 'cmdline').read_bytes().decode(errors='replace')):
                raise RuntimeError('Refusing to pause a process outside this native run')
            os.killpg(pid, signal.SIGSTOP)
            stopped.append(pid)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if all((Path('/proc') / str(pid) / 'stat').read_text().split(') ')[1][0] in 'Tt'
                   for pid in stopped):
                break
            time.sleep(.01)
        else:
            raise RuntimeError('Native app pause did not complete')
        yield
    finally:
        for pid in stopped:
            try: os.killpg(pid, signal.SIGCONT)
            except ProcessLookupError: pass


def step_if_idle(root, target, *, ids=(), observer='hermes', horizon=None):
    clock, config = load(root)
    if target <= clock.now():
        return False
    with paused_apps(root):
        state = snapshot(root, ids, observer)
        if any(state[key] for key in BUSY_FIELDS):
            return False
        if ids and set(ids) != {m['id'] for m in state['messages']}:
            return False
        before = clock.now()
        if horizon is not None and target > horizon:
            raise RuntimeError('Native processing would advance beyond the next checkpoint')
        # Retained failures must not disappear silently during simulated cleanup.
        # They do not make unrelated persisted conclusions unavailable.
        native_errors = []
        if state['errors']:
            from provider_adapters.honcho_local import queue_errors
            native_errors = queue_errors(root, include_all=True)
        clock.advance(target)
        db_after = database_time(config)
        if abs((instant(db_after) - clock.now()).total_seconds()) > 3:
            raise RuntimeError('Database did not observe the provider clock advance')
        path = root / 'provider-clock-steps.jsonl'
        with path.open('a') as stream:
            stream.write(json.dumps({'version': VERSION,
                'real_at': datetime.now(timezone.utc).isoformat(), 'from': before.isoformat(),
                'to': clock.now().isoformat(), 'target': target.isoformat(),
                'horizon': horizon.isoformat() if horizon is not None else None,
                'native_errors_before': native_errors,
                'pre_step': state, 'db_after': db_after,
                'scope': 'apps paused; DB idle and recorded queue/embedding work checked'}) + '\n')
        return True


def before_turn(root, at, env, *, question_deadline=None):
    """Called by the real harness; only the Hermes child receives clock env."""
    if not enabled(root): return env
    from pacbench.process_cleanup import check_stop
    from pacbench.gateway_client import require_live_cost_boundary
    target = datetime.fromisoformat(at)
    hard_question=datetime.fromisoformat(question_deadline) if question_deadline is not None else None
    if hard_question is not None and hard_question<=target:raise ValueError('Prelude must precede actual question')
    deadline = time.monotonic() + 900
    while True:
        check_stop(env.get('PACBENCH_STOP_FILE'))
        require_live_cost_boundary()
        if env.get('PACBENCH_USAGE_ROLES'):
            from pacbench.usage import activity_snapshot as cost_snapshot, provider_model_health
            health = provider_model_health(cost_snapshot(json.loads(env['PACBENCH_USAGE_ROLES'])))
            if health.get('state') == 'stop':
                raise RuntimeError(health['reason'])
        clock, _ = load(root)
        now = clock.now()
        if (hard_question is not None and now>=hard_question or
                hard_question is None and (now-target).total_seconds()>START_TOLERANCE_S):
            raise RuntimeError('Provider clock is past the scripted checkpoint; refusing future-time exposure')
        if target <= now:
            return python_environment(clock,env)
        state=snapshot(root)
        next_event=target
        if state['pending'] and state.get('next_eligible_at'):
            due=datetime.fromisoformat(state['next_eligible_at'])+timedelta(milliseconds=10)
            if now < due < target:next_event=due
        if not any(state.get(k) for k in BUSY_FIELDS) and step_if_idle(root,next_event,horizon=target):
            if next_event == target:return python_environment(clock,env)
            continue  # Let actual due work finish before the later question.
        if time.monotonic() >= deadline:
            raise RuntimeError('Native Honcho did not become idle before the next simulated turn')
        time.sleep(.2)


def stage_turn(root, at, env):
    """Start the native lifecycle before the target, then let time tick normally.

    All advances use the existing backend idle barrier and gateway exclusion.
    A current time after the prelude is accepted without rewinding; actual
    native submission/admission guards still enforce the authored checkpoint.
    """
    clock,config=load(root)
    lead=config.get('dispatch_condition', {}).get('lead_seconds', 60)
    from pacbench.clock_dispatch import PRELUDE
    target=datetime.fromisoformat(at)
    now=clock.now()
    if (now-target).total_seconds()>START_TOLERANCE_S:
        raise RuntimeError('Provider clock is past the scripted checkpoint; refusing future-time exposure')
    prelude=target-timedelta(seconds=lead)
    # Once inside the startup prelude, do not turn a snapshot of "now" into
    # another five-second scripted deadline. Accounting/lock latency could
    # expire that artificial target while the real question is still ahead.
    child=(before_turn(root,prelude.isoformat(),env,question_deadline=at) if now<prelude else python_environment(clock,env))
    save(root/'provider-clock-startup-condition.json',{'version':PRELUDE,
        'lead_seconds':lead,'startup_timing_guard':'soft-prelude-hard-question-v1','offset_steps_while_hermes_alive':False,
        'question_window_seconds':START_TOLERANCE_S,'startup_hooks':'native; unchanged'})
    return child


def before_recovery(root, initial_at, env):
    """A natural recovery arrives after the answer, never back at its start."""
    clock, _ = load(root)
    now = clock.now()
    initial = datetime.fromisoformat(initial_at)
    next_at = env.get('PACBENCH_CLOCK_NEXT_CHECKPOINT')
    if (now.astimezone(initial.tzinfo).date() != initial.date() or
            next_at and now >= datetime.fromisoformat(next_at)):
        raise RuntimeError('Recovery no longer fits before the next scripted checkpoint')
    return now.isoformat(), python_environment(clock,env)


def wait_for_batch(root, acknowledgments, roles):
    """Witness every message, let native age eligibility fire, preserve defaults."""
    from pacbench.gateway_client import require_live_cost_boundary
    from pacbench.process_cleanup import check_stop
    from pacbench.usage import provider_model_health, activity_snapshot as cost_snapshot
    expected = {m['id'] for ack in acknowledgments for m in ack['messages']}
    sessions={ack['session_id'] for ack in acknowledgments}
    observers = {ack['observer']['peer_id'] for ack in acknowledgments}
    if not expected or len(observers) != 1:
        raise RuntimeError('Cannot establish native source enrollment')
    observer = next(iter(observers))
    evidence = {}; history = []; previous = None; citations=[];cleaned=set()
    settings_path=root/'native-processing-settings.json'
    retention=(json.loads(settings_path.read_text())['deriver'].get('QUEUE_ERROR_RETENTION_SECONDS',0)
               if settings_path.exists() else 0)
    def receipt(ready, reason, health):
        return {'ready': ready, 'interface': 'native messages + simulated wall clock',
                'result': acknowledgments, 'processing_status': history,
                'message_witnesses': list(evidence.values()), 'clock_protocol': VERSION,
                **({'completion_evidence':{'protocol':'honcho-native-conclusion-source-v1','citations':citations}} if citations else {}),
                **({'queue_cleanup_evidence':{'protocol':'honcho-enrolled-queue-success-cleanup-v1',
                    'retention_seconds':retention,'message_ids':sorted(cleaned)}} if cleaned else {}),
                'source_error_scope':'submitted-source-sessions-v1',
                'model_health': health, 'readiness': reason}
    deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
        try:
            require_live_cost_boundary()
        except RuntimeError as exc:
            return receipt(False, str(exc), {})
        check_stop(os.environ.get('PACBENCH_STOP_FILE'))
        health = provider_model_health(cost_snapshot(roles)) if roles else {}
        if health.get('state') == 'stop':
            return receipt(False, health['reason'], health)
        state = snapshot(root, sorted(expected), observer)
        for row in state['messages']:
            previous_row = evidence.get(str(row['queue_id']))
            if previous_row and previous_row['id'] != row['id']:
                raise RuntimeError('Native source witness changed identity')
            evidence[str(row['queue_id'])] = row
        enrolled = expected == {r['id'] for r in evidence.values()}
        complete = enrolled and all(r['processed'] and not r['has_error'] for r in evidence.values())
        progress = {k: v for k, v in state.items() if k not in ('db_now', 'busy_connections')}
        if progress != previous:
            history.append(state); previous = progress
        source_errors=[e for e in state['errors'] if e.get('session_name') is None or e['session_name'] in sessions]
        if source_errors or any(r['has_error'] for r in evidence.values()):
            from provider_adapters.honcho_local import queue_errors
            history[-1]['native_queue_errors'] = queue_errors(root, include_all=True)
            return receipt(False, 'Native Honcho source processing failed; error witnesses preserved', health)
        if not complete and not any(state[k] for k in ('claims','pending','embeddings')):
            citations=conclusion_witnesses(root,sorted(expected),observer)
            covered=citation_coverage(citations,acknowledgments)
            covered.update(r['id'] for r in evidence.values() if r['processed'] and not r['has_error'])
            source_times=[m.get('created_at') for a in acknowledgments for m in a['messages']]
            lower_bound=min(source_times,key=datetime.fromisoformat) if source_times and all(source_times) else None
            cleaned=cleaned_queue_coverage(list(evidence.values()),history,retention_seconds=retention,not_before=lower_bound)
            covered.update(cleaned)
            complete=covered==expected
        # Preserve a completion witness before simulated cleanup can remove it.
        if complete and not any(state[k] for k in ('claims', 'pending', 'embeddings')):
            return receipt(True, 'All submitted messages observed, processed and error-free', health)
        if enrolled and not any(state[k] for k in ('claims', 'eligible', 'embeddings')) and state['next_eligible_at']:
            # The time really changes for DB, API and deriver; no flush flag or
            # queue timestamp is modified. The final check occurs while paused.
            target = datetime.fromisoformat(state['next_eligible_at']) + timedelta(milliseconds=10)
            horizon_text = os.environ.get('PACBENCH_CLOCK_HORIZON')
            horizon = datetime.fromisoformat(horizon_text) if horizon_text else None
            if horizon is not None and target > horizon:
                return receipt(False, 'Native source processing is not due before the scripted checkpoint', health)
            step_if_idle(root, target, ids=sorted(expected), observer=observer, horizon=horizon)
        time.sleep(.2)
    return receipt(False, 'Real processing deadline exceeded; missing witnesses are not success', {})


def audit_evidence(root, declared):
    """Verify published evidence using the conditions recorded for that clock version."""
    legacy_split_clock = declared == 'honcho-wall-clock-v4'
    errors = []
    def check(value, message):
        if not value: errors.append(message)
    try:
        config = json.loads((root/CONFIG).read_text())
        startup = json.loads((root/'provider-clock-startup.json').read_text())
        running_overhead=root/'provider-clock-running-overhead.jsonl'
        if running_overhead.exists():
            check(config.get('overhead_fallback')=='native-clock-runs; no rewind; scripted checkpoint gates remain enforced',
                  'Honcho unexcluded judging overhead condition is undeclared')
            for line in running_overhead.read_text().splitlines():
                record=json.loads(line)
                real_before,real_after=instant(record['real_started_at']),instant(record['real_finished_at'])
                provider_before,provider_after=instant(record['provider_started_at']),instant(record['provider_finished_at'])
                check(record.get('version')=='native-running-overhead-v1' and record.get('clock_protocol')==declared and
                      record.get('reason') in {'native-work-active','container-freezer-unavailable'} and
                      record.get('state')=='observed' and record.get('database_paused') is False and
                      record.get('native_clock_running') is True and record.get('offset_adjustment') is False and
                      len(record.get('offset_before_sha256',''))==64 and
                      record['offset_before_sha256']==record.get('offset_after_sha256') and
                      real_before<=real_after and provider_before<=provider_after and
                      abs(((provider_after-provider_before)-(real_after-real_before)).total_seconds())<=3 and
                      abs((instant(record['db_started_at'])-provider_before).total_seconds())<=3 and
                      abs((instant(record['db_finished_at'])-provider_after).total_seconds())<=3,
                      'Honcho unexcluded judging overhead clock witness is inconsistent')
                if record.get('reason')=='container-freezer-unavailable':
                    failure=record.get('pause_failure') or {}
                    check(failure.get('returncode') and 'freezer not supported' in failure.get('error','').lower() and
                          hashlib.sha256(failure.get('error','').encode()).hexdigest()==failure.get('error_sha256') and
                          failure.get('inspection')=={'Running':True,'Paused':False},
                          'Honcho unsupported-freezer fallback lacks a safe native state witness')
        check(declared in SUPPORTED and config['version'] == startup['version'] == declared,
              'Honcho clock condition/version mismatch')
        check(config['library_sha256'] == startup['library_sha256'] == (LIBRARY_SHA256 if declared==VERSION else LEGACY_LIBRARY_SHA256) and
              config['wall_speed'] == 1 and config['monotonic'] == startup['monotonic'] == 'real' and
              config['gateway_clock'] == 'real' and config['source_timestamps'] == 'unchanged' and
              config['native_batching'] == 'unchanged', 'Honcho clock isolation declaration differs')
        provider_at = instant(startup['provider_at'])
        check(_startup_clocks_agree(startup), 'Honcho native API/database clocks disagree')
        previous = provider_at
        previous_real = instant(startup['real_at'])
        steps = (root/'provider-clock-steps.jsonl').read_text().splitlines()
        check(bool(steps), 'Honcho clock has no observed advances')
        reopen=root/'diagnostic-store-reopen.json'
        if steps and not legacy_split_clock and reopen.exists() and json.loads(reopen.read_text()).get('scored') is True:
            # Startup now observes the reopened service, while the append-only
            # step log still begins at the original service. Anchor that old
            # prefix to its actual DB observation, not the later startup time.
            first=json.loads(steps[0]);initial=instant(config['initial_at'])
            origin=instant(first['from']);origin_real=instant(first['real_at'])
            check(initial<=origin<=provider_at and origin_real<=instant(startup['real_at']) and
                  abs((instant(first['pre_step']['db_now'])-origin).total_seconds())<=3,
                  'Honcho retained clock prefix lacks its original native DB origin')
            previous,previous_real=origin,origin_real
        for line in steps:
            step = json.loads(line)
            if step.get('kind') == 'benchmark-overhead':
                frozen = instant(step['provider_at']); real = instant(step['real_at'])
                check(declared in ('honcho-wall-clock-v3','honcho-wall-clock-v4', VERSION) and step['version'] == declared and
                      step['database_paused'] is True and previous <= frozen and
                      previous_real <= instant(step['real_started_at']) <= real and
                      abs((instant(step['db_after'])-frozen).total_seconds()) <= 3 and
                      all(step['pre_step'].get(k)==0 for k in ('claims','eligible','embeddings','busy_connections')),
                      'Honcho benchmark-overhead suspension evidence is inconsistent')
                previous, previous_real = instant(step['db_after']), real
                continue
            before, after, target = (instant(step[k]) for k in ('from','to','target'))
            real = instant(step['real_at'])
            check(step['version'] == declared and previous <= before <= target <= after and
                  previous_real <= real and (after-target).total_seconds() <= 3,
                  'Honcho clock advance is inconsistent or moves backward')
            check(abs((instant(step['db_after'])-after).total_seconds()) <= 3,
                  'Honcho database did not witness clock advance')
            state = step['pre_step']
            check(all(state.get(k) == 0 for k in ('claims','eligible','embeddings','busy_connections')),
                  'Honcho clock advanced with active observed work')
            if state.get('errors'):
                check({e['id'] for e in step.get('native_errors_before',[])} >=
                      {e['id'] for e in state['errors']},
                      'Honcho native errors were not preserved before aging')
            if declared in ('honcho-wall-clock-v2','honcho-wall-clock-v3','honcho-wall-clock-v4', VERSION) and step.get('horizon'):
                check(target <= instant(step['horizon']), 'Honcho clock advanced past checkpoint horizon')
            previous, previous_real = after, real
        if legacy_split_clock or declared == VERSION:
            check(config['python_clock']['tls_clock']=='real' and config['python_clock']['os_clock']=='real',
                  'Honcho split clock declaration differs')
            if declared == VERSION and config['processes']:
                _, config = load(root)
            for role, pid in config['processes'].items():
                adoption = startup['python_adoptions'][role]
                check(adoption['pid'] == pid, 'Honcho native Python clock PID differs')
                _check_adoption(root, config, adoption, role)
        if declared in ('honcho-wall-clock-v2','honcho-wall-clock-v3','honcho-wall-clock-v4', VERSION):
            for path in (root/'turns').glob('**/turn.json'):
                turn = json.loads(path.read_text())
                observed = turn.get('provider_clock') or {}
                if declared == VERSION:
                    from pacbench.provider_clock import audit_witness
                    audit_witness(root,turn,config)
                elif legacy_split_clock:
                    adoption = observed.get('python_clock') or {}
                    check(adoption.get('state') == 'pass', 'Honcho turn lacks verified Python clock adoption')
                    _check_adoption(root, config, adoption['adoption'], 'hermes')
                check(observed.get('version') == declared, 'Honcho turn lacks native clock observation')
                actual = instant(observed['actual_start_at'])
                requested = instant(observed['requested_at'])
                if observed.get('role') == 'scripted':
                    check(turn['at'] == observed['requested_at'] and
                          0 <= (actual-requested).total_seconds() <= START_TOLERANCE_S,
                          'Honcho scripted turn used future native time')
                elif observed.get('role') == 'recovery':
                    check(requested <= instant(turn['at']) <= actual and
                          (actual-instant(turn['at'])).total_seconds() <= START_TOLERANCE_S,
                          'Honcho recovery clock is inconsistent')
                    if observed.get('next_checkpoint'):
                        check(actual < instant(observed['next_checkpoint']),
                              'Honcho recovery crossed next scripted checkpoint')
                else:
                    errors.append('Honcho turn clock role is unknown')
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        errors.append('Honcho native clock evidence missing or invalid: '+type(exc).__name__)
    return errors


if __name__ == '__main__':
    if len(sys.argv) == 6 and sys.argv[1] == '--watch-overhead':
        watch_overhead(Path(sys.argv[2]),Path(sys.argv[3]),int(sys.argv[4]),sys.argv[5])
    else:
        raise SystemExit('Internal real-clock suspension watchdog only')
