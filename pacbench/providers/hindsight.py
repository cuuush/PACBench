"""Qualify the Hindsight continuing-account multipart document lane."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
from contextlib import closing, suppress
from datetime import datetime, timezone
from pathlib import Path

from pacbench import harness
from pacbench.evidence_store import save
from pacbench.gateway.observer import PROTOCOL
from pacbench.providers import HERMES_TOOLS, validate_native_deployment
from pacbench.workflows.native import NativeAccount, native_chat_closed, receipt_lineage
from pacbench.workflows.progress import process_identity

OBSERVATION_CONDITION = 'Physical Hindsight service clock; authored Hermes observation capped at 60 seconds between admissions'

class HindsightAccount(NativeAccount):
    def ask(self, prompt, *, at, session_id, on_return=None, on_trace=None):
        from pacbench.gateway_reuse import atomic

        folder = self.witness.root/'native-cli-returns'
        folder.mkdir(mode=0o700,exist_ok=True)

        def save_return(snapshot):
            path = folder/(snapshot['turn_nonce']+'.json')
            if path.exists():
                raise ValueError('Hindsight native CLI return already retained for this question')
            atomic(path,snapshot)
            if on_return is not None:
                on_return(snapshot)

        trace = self.capture_answer(prompt,at=at,session_id=session_id,on_return=save_return)
        if on_trace is not None:
            on_trace(trace)
        return self.observe_answer(trace)


class HindsightWitness:
    def __init__(self, root, owner, endpoint, bank, server, source_readback, ledger):
        self.root, self.owner, self.endpoint, self.bank = root, owner, endpoint, bank
        self.server, self.reader, self.ledger = server, source_readback, ledger
        self.cutoffs = list(dict.fromkeys(doc.cutoff for doc in self.reader.documents))
        self.cutoff = None
        self.conversation_documents = {}

    def verify_deployment(self, condition, identity):
        from pacbench.catalog_plugins import verify_retained_catalog_provider

        verify_retained_catalog_provider('hindsight', self.owner.home)
        if self.owner.provider!='hindsight' or identity!=str(self.root) or process_identity(self.server['pid'])!=self.server:
            raise ValueError('Hindsight gateway or run-owned server identity changed')
        result = dict(account=identity, condition=vars(condition), store_identity=str(self.root/'fallback-home'),
            synthetic_source_provenance='Committed Pizza Week v2 continuing-account nightly documents',
            observed_version='1.2.1', frontend_identity='Hermes '+self.owner.pins['hermes'],
            observed_patch=self.owner.pins['hermes_isolation_sha256'], effective_model_route=condition.model_route,
            granted_tools=list(HERMES_TOOLS['hindsight']),
            native_processes={'memory':self.server, 'driver':process_identity(self.owner.witness['pid'])})
        validate_native_deployment(condition,result)
        return result

    def control_readback(self):
        prefix, rows = self.reader.inventory()
        if rows or prefix:
            raise RuntimeError('Hindsight bank is not empty')
        return dict(account=str(self.root),chat_count=0,conversation_writes=0,source_files=[],
                    readback={'native_documents':len(rows),'native_bank':self.bank})

    def collection_clock(self, cutoff):
        index = 0 if self.cutoff is None else self.cutoffs.index(self.cutoff)+1
        if index>=len(self.cutoffs) or self.cutoffs[index]!=cutoff:
            raise ValueError('Hindsight source releases must advance in order')
        self.idle()
        self.cutoff = cutoff
        return dict(cutoff=cutoff, as_of=cutoff, service_at=datetime.now(timezone.utc).isoformat())

    def acceptance(self, raw, doc):
        if doc.cutoff!=self.cutoff or not raw.operation_ids:
            raise RuntimeError('Hindsight did not identify the accepted file import')
        return dict(native_id=doc.filename, accepted=True, at=doc.cutoff,
                    request={'interface':'retain_files','operation_ids':raw.operation_ids})

    def document_readback(self, doc, acceptance):
        observed = self.reader.document(doc,acceptance['request']['operation_ids'])
        return dict(native_id=doc.filename,ready=True,at=doc.cutoff,submitted_sha256=doc.sha256,readback=observed)

    def source_inventory(self):
        return self.reader.inventory()[0]

    def idle(self):
        since = time.monotonic_ns()
        deadline = time.monotonic()+180
        expected = self.owner.witness
        identity = [expected['pid'],expected['start_time']]
        observer = self.owner.home/'reuse-observer.json'
        bank_ns = receipt_ns = 0
        while time.monotonic()<deadline:
            if (self.owner.home/'reuse-observer-error.json').exists():
                raise RuntimeError('Hindsight lifecycle observer failed')
            if observer.is_file():
                sample = json.loads(observer.read_bytes())
                providers = [p for row in sample['sessions'] for p in row['providers'] if p['name']!='builtin']
                if ([sample['pid'],sample['start_time']]!=identity or sample['protocol']!=PROTOCOL
                        or sample['observer_sha256']!=self.owner.pins['reuse_observer_sha256'] or sample['native_failures']
                        or any(p.get('name')!='hindsight' or p.get('bank')!=self.bank
                               or p.get('endpoint')!=self.endpoint for p in providers)):
                    raise RuntimeError('Hindsight lifecycle observation differs from the run-owned bank')
                active = (sample['native_release_threads'] or any(row['pending_futures'] for row in sample['sessions'])
                          or any(p['local_pending_writes'] or p['local_unfinished_writes']
                                 or any('prefetch' in t for t in p['active_workers'])
                                 for p in providers))
                if not active and sample['observed_monotonic_ns']>=since:
                    drain_started = time.monotonic_ns()
                    jobs = self.reader.drain(deadline=deadline)
                    receipt_started = time.monotonic_ns()
                    bank_ns += receipt_started - drain_started
                    local_calls = any(not r.get('finished') and r['accounting_role']!='judge' for r in self.ledger.snapshot())
                    checked = time.monotonic_ns()
                    receipt_ns += checked - receipt_started
                    if not local_calls:
                        timing = {'gateway_observer_wait_s':(checked - since - bank_ns - receipt_ns) / 1e9,
                                  'bank_drain_s':bank_ns / 1e9, 'receipt_check_s':receipt_ns / 1e9}
                        return dict(gateway_identity=identity,inflight_requests=0,pending_native_writes=0,native_errors=[],
                                    readback={'gateway':sample,'bank_jobs':jobs,'timing':timing})
            time.sleep(.1)
        raise RuntimeError('Hindsight open-session write and bank readiness were not observed')

    def native_write_barrier(self, session, answer):
        sample = self.idle()['readback']
        read_started = time.monotonic()
        path = self.owner.home/'state.db'
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as connection:
            prompt, = connection.execute(
                "SELECT content FROM messages WHERE session_id=? AND role='user' ORDER BY id DESC LIMIT 1",
                (session,)).fetchone()
        _, rows = self.reader.inventory()
        same_session = [k for k in rows if k==session or k.startswith(session+'-')]
        for key in same_session:
            row = self.reader.client.documents.get_document(self.bank,key,_request_timeout=15.0)
            if row.bank_id!=self.bank or row.id!=key or not row.original_text:
                continue
            try:
                text = json.loads(row.original_text)
            except json.JSONDecodeError:
                continue
            if not isinstance(text,list) or len(text)<2:
                continue
            last = text[-2:]
            if ([item.get('content') for item in last]==['User: '+prompt,'Assistant: '+answer]
                    and key in rows and rows[key].content_hash==row.content_hash):
                timing = {**sample['timing'], 'conversation_readback_s':time.monotonic()-read_started}
                self.conversation_documents[session] = key
                return dict(session_id=session,pending_writes=0,
                            readback={'native_document':key,'content_hash':row.content_hash,'bank_jobs':sample['bank_jobs'],
                                      'timing':timing})
        raise RuntimeError('Hindsight did not expose the completed conversation write')

    def after_native_close(self, session):
        deadline = time.monotonic()+180
        while time.monotonic()<deadline:
            sample = self.idle()['readback']['gateway']
            if native_chat_closed(self.owner.home, session, sample['sessions']):
                return dict(session_id=session,pending_writes=0,
                            readback={'native_document':self.conversation_documents[session]})
            time.sleep(.05)
        raise RuntimeError('Hindsight did not close the selected native chat')

    tool_boundaries = staticmethod(lambda _: {})

    def request_lineage(self, requests):
        return receipt_lineage(self.ledger.snapshot(), requests)

    def close(self):
        pass


def _verify_native_exit(content, pid, endpoint):
    import errno
    import socket

    for witness in ('Embedded PostgreSQL stopped', 'Application shutdown complete.', f'Finished server process [{pid}]'):
        if witness not in content:
            raise ValueError('Hindsight native server or database did not attest shutdown')
    with socket.socket() as probe:
        probe.settimeout(2)
        if probe.connect_ex((endpoint.hostname, endpoint.port)) != errno.ECONNREFUSED:
            raise ValueError('Hindsight native listener shutdown could not be verified')


def _wait_for_server_exit(pid, deadline):
    from pacbench.process_cleanup import identity, wait_for_exit

    row = identity(pid)
    if row and not wait_for_exit(row, deadline):
        raise TimeoutError('Hindsight native process did not exit before the shutdown deadline')


def shutdown_recovery_evidence(root):
    """Corroborate that the originally observed listener and its store have exited."""
    from urllib.parse import urlsplit

    import psutil

    from pacbench.evidence_store import file_binding as binding

    root = Path(root).resolve(strict=True)
    result = json.loads((root/'result.json').read_text())
    shutdown = json.loads((root/'service-shutdown.json').read_text())
    journal = [json.loads(line) for line in (root/'workflow/workflow.jsonl').read_text().splitlines()]
    server = journal[1]['deployment_witness']['native_processes']['memory']
    config = json.loads((root/'hermes-home/hindsight/config.json').read_text())
    endpoint = urlsplit(config['api_url'])
    if (root.name!='hindsight' or result['state']!='incomplete' or result['cleanup']!='unverified'
            or result.get('error')!='RuntimeError' or result['canary'] is not True
            or shutdown!={'active':True,'server_pid':server['pid']} or journal[-1]['phase']!='completion'
            or endpoint.hostname!='127.0.0.1' or not endpoint.port
            or 'Hindsight scoped listener remained alive after native shutdown' not in (root.parent/'run.log').read_text()):
        raise ValueError('Hindsight discrepancy was not limited to the original shutdown observation')
    logs = list((root/'fallback-home/.hindsight/profiles').glob('*.log'))
    log, = logs
    _verify_native_exit(log.read_text(), server['pid'], endpoint)
    try:
        if psutil.Process(server['pid']).status()!=psutil.STATUS_ZOMBIE and process_identity(server['pid'])==server:
            raise ValueError('Hindsight native server process remains active')
    except (OSError,psutil.NoSuchProcess):
        pass
    return dict(state='verified-after-exit',server=server,
                result=binding(root/'result.json'),initial=binding(root/'service-shutdown.json'),
                daemon_log=binding(log),controller_log=binding(root.parent/'run.log'))


def check_canary(root):
    """Re-audit the retained native document canary before starting a new account."""
    from pacbench.catalog_plugins import verify_retained_catalog_provider
    from pacbench.evidence_store import file_binding as binding
    from pacbench.judging.retained_scope import read_canary_binding as read
    from pacbench.judging.retained_week import audit_document_canary
    from pacbench.provider_clock import CEILING_MODE, audit_question

    audit = audit_document_canary(root, 'hindsight')
    root = audit.root
    clean = read(binding(root/'service-shutdown.json'))['active'] is False
    cleanup_binding = None
    if not clean:
        cleanup_binding = binding(root/'service-shutdown-reconciliation.json')
        cleanup = read(cleanup_binding)
        clean = {key: value for key, value in cleanup.items() if key != 'recorded_at'} == shutdown_recovery_evidence(root)
    verify_retained_catalog_provider('hindsight', root/'hermes-home')
    setup = json.loads((root/'native-bank-setup.json').read_text())
    runtime = json.loads(setup['stdout'].splitlines()[-1])['runtime_versions']
    condition = audit.condition
    expected_outcome = ('live-canary-complete', 'complete') if cleanup_binding is None else ('incomplete', 'unverified')
    if (condition['version'] != '1.2.1' or tuple(condition['tool_names']) != HERMES_TOOLS['hindsight']
            or condition['service_clock'] != OBSERVATION_CONDITION
            or runtime.get('hindsight-api-slim') != '1.2.1'
            or not clean or audit.outcome != expected_outcome):
        raise ValueError('Hindsight canary lacks its exact native runtime or shutdown proof')
    visible = [event for event in audit.events if event['phase'] == 'answer-visible']
    for turn, event in zip(audit.turns, visible, strict=True):
        surface = event['surface']
        evidence = surface['clock_evidence']
        desc = evidence['descriptor']
        adoption = evidence['gateway_process_adoption']
        owner = {'pid': adoption['pid'], 'start_time': adoption['process_start_ticks'], 'process_adoption': adoption}
        if (event['question'] != turn.id or desc['clock_ceiling'] != CEILING_MODE
                or desc['at'] != turn.at or desc['checkpoint'] != audit.spec_sha256
                or [owner['pid'], owner['start_time']] != surface['gateway_identity']
                or evidence != audit_question(root/'reuse-clock', desc,
                    {'prompt': turn.prompt, 'session_id': surface['session_id']}, owner)):
            raise ValueError('Hindsight canary lacks its bounded native admission chain')
    if cleanup_binding is not None:
        if cleanup['server'] != audit.deployment['native_processes']['memory']:
            raise ValueError('Hindsight shutdown proof belongs to another process')
        return {**audit.bindings, 'cleanup': cleanup_binding}
    return audit.bindings


def hindsight_model_settings(run_id: str, model: str, base: str, key: str, *, fresh_public_run=False) -> tuple[dict, dict]:
    """Use Hindsight's native OpenAI transport for DeepSeek, Meta for Spark."""
    from pacbench.openrouter_route import MODEL as OPENROUTER_MODEL
    provider = 'openai' if model == OPENROUTER_MODEL else 'meta'
    config = {'mode': 'local_external', 'profile': 'pacbench-' + run_id,
              'bank_id': 'pacbench-' + run_id, 'llm_provider': provider,
              'llm_model': model, 'llm_base_url': base, 'llm_api_key': key}
    env = {'HINDSIGHT_LLM_API_KEY': key, 'HINDSIGHT_API_LLM_API_KEY': key,
           'HINDSIGHT_API_LLM_BASE_URL': base, 'HINDSIGHT_API_LLM_MODEL': model,
           'HINDSIGHT_API_LLM_PROVIDER': provider, 'HINDSIGHT_API_ENABLE_API_KEY_AUTH': 'false'}
    if model == OPENROUTER_MODEL:
        env['HINDSIGHT_API_LLM_TIMEOUT']='300'
        # The optional "Say 'ok'" request only logs a warning on failure. Native
        # batch mode also uses this startup step to check backend compatibility.
        if fresh_public_run and os.getenv('HINDSIGHT_API_RETAIN_BATCH_ENABLED', 'false').lower() != 'true':
            env['HINDSIGHT_API_SKIP_LLM_VERIFICATION'] = os.getenv('HINDSIGHT_API_SKIP_LLM_VERIFICATION', 'true')
    return config, env


def _hindsight_plan(root, model, base, key):
    config, env = hindsight_model_settings('plan', model, base, key, fresh_public_run=True)
    return {'config': config, 'environment': env}


def _provision_hindsight(arm):
    root, home, env, model = arm.root, arm.home, arm.env, arm.model
    resume, run_id = arm.resume, arm.root_hash[:12]
    env['PACBENCH_HINDSIGHT_TRACE_DIR']=str((root/'private/hindsight-native-traces').resolve())
    save(root/'native-trace-observer.json',{'version':'hindsight-native-reflection-traces-v3',
        'route':'Read-only native /llm-requests API; observe the default trace writer',
        'native_writer_flush_s':0.5,'observation_timeout_s':3,'processing_forced':False,
        'schema_tools':'Recognize native 1.2 declarations, request schemas, outputs and ordered result replay',
        'private_raw_snapshots':True,
        'scope':'Reflection tools and original source chunks seen by the native model. Gateway remains authoritative for costs; trace tokens are separate native telemetry.'})
    # README local_external setup with a run-owned self-hosted native server.
    # Preserve failed embedded trials: the pinned plugin repeatedly restarts
    # the newer SDK daemon when it adds native profile environment fields.
    from pacbench.gateway_client import validate_route
    backend_python = harness.REPO / 'vendor/venv-hindsight/bin/python'
    if not backend_python.exists():
        raise RuntimeError('Install the isolated Hindsight server runtime in vendor/venv-hindsight; see vendor/README')
    from provider_adapters.tokenizer_cache import configure as configure_tokenizers
    configure_tokenizers(root,env)
    base, key = arm.memory_url, arm.memory_key
    validate_route(base,key)
    configured_model=model if model!='unconfigured' else 'muse-spark-1.3-contributor'
    folder=home/'hindsight'
    folder.mkdir(exist_ok=resume)
    hindsight_config, hindsight_env = hindsight_model_settings(
        run_id, configured_model, base, key, fresh_public_run=arm.inference_route == 'openrouter' and not resume)
    if resume:
        retained=json.loads((folder/'config.json').read_text())
        if any(retained.get(k)!=v for k,v in hindsight_config.items()):raise ValueError('Retained Hindsight profile/model differs')
    else:save(folder/'config.json', hindsight_config)
    os.chmod(folder/'config.json',0o600)
    env.update(hindsight_env)
    if not resume or arm.inference_route == 'openrouter':
        from pacbench.provider_versions import HINDSIGHT_PG0_INSTALLATION, hindsight_model_cache

        cache = str(hindsight_model_cache(harness.REPO))
        env.update(HF_HUB_CACHE=cache, SENTENCE_TRANSFORMERS_HOME=cache)
        if arm.inference_route == 'openrouter':
            env['HF_HUB_OFFLINE'] = '1'
            state = Path(env['HOME']) / '.pg0'
            if not resume or (state / 'instances' / ('hindsight-embed-pacbench-' + run_id)).is_dir():
                env['PG0_HOME'] = str(state)
            installed = harness.REPO / HINDSIGHT_PG0_INSTALLATION
            if installed.is_dir() and not {'PG0_EXECUTABLE', 'PG0_INSTALLATION_DIR'}.intersection(os.environ):
                env['PG0_INSTALLATION_DIR'] = str(installed)
    # Ordinary provisioning creates an empty bank, not starter memories or a
    # benchmark mission. Recall of a nonexistent bank is otherwise a 404.
    bootstrap='''
import json,sys
from importlib.metadata import version
from pathlib import Path
from hindsight import HindsightEmbedded
cfg=json.loads((Path(sys.argv[1])/'hindsight/config.json').read_text())
p=HindsightEmbedded(profile=cfg['profile'],llm_provider=cfg['llm_provider'],llm_model=cfg['llm_model'],
    llm_api_key=cfg['llm_api_key'],llm_base_url=cfg['llm_base_url'])
try:
    if sys.argv[3]=='resume':
        import urllib.request
        p._ensure_started()
        with urllib.request.urlopen(p._manager.get_url(cfg['profile'])+'/v1/default/banks',timeout=10) as response:
            result=json.load(response)
        assert sys.argv[2] in json.dumps(result), 'Retained Hindsight bank missing'
    else:result=p.create_bank(bank_id=sys.argv[2]).model_dump(mode='json')
    print(json.dumps({'endpoint':p._manager.get_url(cfg['profile']),'bank':result,
        'runtime_versions':{name:version(name) for name in ('hindsight-api-slim','hindsight-client','hindsight-embed')}}))
finally:p.close()
'''
    startup_timeout=240 if os.environ.get('PACBENCH_R2_LIVE_SCOPE') else 120
    proc=subprocess.run([str(backend_python),'-c',bootstrap,
                         str(home.resolve()),'pacbench-'+run_id,'resume' if resume else 'fresh'],
                        env={**os.environ,**env,'HERMES_HOME':str(home.resolve())},
                        cwd=harness.ISOLATED_TREE,capture_output=True,text=True,timeout=startup_timeout)
    save(root/'native-bank-setup.json',{'route':'Self-hosted Hindsight native server; create_bank defaults; no starter facts',
         'document_consolidation_protocol':'hindsight-document-facts-v1',
         'pg0_home':env.get('PG0_HOME', os.environ.get('PG0_HOME', str(Path(env['HOME']) / '.pg0'))),
         'pg0_installation_dir':env.get('PG0_INSTALLATION_DIR', os.environ.get('PG0_INSTALLATION_DIR')),
         'startup_llm_ping_enabled':env.get('HINDSIGHT_API_SKIP_LLM_VERIFICATION',
             os.getenv('HINDSIGHT_API_SKIP_LLM_VERIFICATION','false')).lower() != 'true',
         'returncode':proc.returncode,'stdout':proc.stdout.replace(key,'<gateway-token>'),
         'stderr':proc.stderr.replace(key,'<gateway-token>')})
    if proc.returncode:raise RuntimeError('Hindsight empty-bank setup failed; inspect native-bank-setup.json')
    endpoint=json.loads(proc.stdout.splitlines()[-1])['endpoint']
    cfg=json.loads((folder/'config.json').read_text())
    cfg['api_url']=endpoint
    save(folder/'config.json',cfg)
    env.update(HINDSIGHT_MODE='local_external',HINDSIGHT_API_URL=endpoint,
               HINDSIGHT_BANK_ID='pacbench-'+run_id,HINDSIGHT_API_KEY='')
    import atexit
    profile = 'pacbench-'+run_id
    log = Path(env['HOME']) / '.hindsight/profiles' / (profile+'.log')
    server_pid = None
    def stop():
        from urllib.parse import urlsplit

        script = """import sys
from hindsight_embed import get_embed_manager
sys.exit(0 if get_embed_manager().stop(sys.argv[1]) else 3)
"""
        offset = None
        with suppress(OSError):
            offset = log.stat().st_size
        deadline = time.monotonic()+30
        outcome = subprocess.run([str(backend_python), '-c', script, profile], env={**os.environ, **env},
                                 cwd=harness.ISOLATED_TREE, capture_output=True, timeout=30)
        if outcome.returncode == 3 and server_pid is not None and offset is not None:
            # The manager can time out while PostgreSQL closes or while the daemon awaits reaping.
            _wait_for_server_exit(server_pid, deadline)
            with log.open('rb') as stream:
                stream.seek(offset)
                _verify_native_exit(stream.read().decode(errors='replace'), server_pid, urlsplit(endpoint))
        else:
            outcome.check_returncode()
        atexit.unregister(stop)
        return {'state': 'stopped'}

    atexit.register(stop)
    with suppress(OSError), log.open('rb') as stream:
        for line in stream:
            if match := re.match(rb'INFO:\s+Started server process \[(\d+)\]', line):
                server_pid = int(match[1])
    return stop
