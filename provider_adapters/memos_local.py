"""Native MemOS raw-document import and unchanged Hermes bridge configuration."""
from __future__ import annotations

import atexit
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import time

from pacbench.evidence_store import save
from pacbench.gateway_client import validate_route
from pacbench.provider_versions import memos_model_cache
from provider_adapters.reme_memos_documents import request

REPO=Path(__file__).resolve().parents[1]


def stop_native(root,process,previous=None):
    """The shared stdio bridge can outlive its Hermes/probe parent."""
    from pacbench.process_cleanup import scan, cleanup_owned as cleanup
    owner='memos-native-stop'
    known,_=scan(root,owner)
    if process.poll() is None:
        process.terminate()
        try:process.wait(timeout=30)
        except subprocess.TimeoutExpired:process.kill();process.wait(timeout=5)
    proof=cleanup(root,owner,known=known,container_cleanup=False)  # Native MemOS is SQLite/Node, not Docker.
    if previous is not None:
        proof['previous_cleanup'] = previous
    code = process.poll()
    forced = (code == -signal.SIGKILL or any(row['signal'] == 'SIGKILL' for row in proof['signals'])
              or bool(previous and previous['forced_kill']))
    # The Node service exits zero only after its SIGTERM handler finishes core.shutdown().
    proof.update(pid=process.pid, returncode=code, forced_kill=forced, native_shutdown_complete=code == 0 and not forced)
    save(root/'native-service-stop.json',proof)
    return proof


def plan_config(root,model,base,key):
    config={'version':1,'llm':{'provider':'openai_compatible','endpoint':base,
        'model':model,'apiKey':key,'fallbackToHost':False},
        # L3/evolver inherit that same explicitly selected native LLM config.
        'embedding':{'provider':'local','model':'Xenova/all-MiniLM-L6-v2',
            'local':{'cacheDir':str(memos_model_cache(REPO)),'offline':True}},
        'hub':{'enabled':False},'telemetry':{'enabled':False}}
    condition=os.environ.get('PACBENCH_MEMOS_REASONING_CONDITION')
    if condition:
        if condition!='native-none-v1' or model!='openai/gpt-6-luna':raise ValueError('Unknown MemOS reasoning condition')
        config['llm']['reasoning']={'effort':'none'}
    return config


def start(root,env,model,base,key,*,resume=False):
    validate_route(base,key)
    root=Path(root).resolve()
    from .memos_semantic_ready import RAW, selected_condition
    ingest_condition = selected_condition()
    if resume and json.loads((root/'native-server-setup.json').read_text()).get('ingestion_condition', RAW) != ingest_condition:
        raise ValueError('Retained MemOS ingest condition differs; use a separate fresh arm')
    from pacbench.provider_versions import verify_memos_package
    package,release=verify_memos_package(REPO)
    revision=release['sha256']
    if not (package/'dist/bridge.cjs').exists():raise RuntimeError('Build the native MemOS package before execution')
    plugin=package/'adapters/hermes/memos_provider'
    link=root/'hermes-home/plugins/memtensor'
    if resume:
        if not link.is_symlink() or link.resolve()!=plugin.resolve():raise ValueError('Retained MemOS plugin differs')
    else:link.symlink_to(plugin,target_is_directory=True)
    memos_home=root/'memos-home';memos_home.mkdir(mode=0o700,exist_ok=resume)
    config=plan_config(root,model,base,key)
    if resume:
        if json.loads((memos_home/'config.yaml').read_text())!=config:raise ValueError('Retained MemOS model condition differs')
    else:save(memos_home/'config.yaml',config)
    (memos_home/'config.yaml').chmod(0o600)
    env.update(MEMOS_HOME=str(memos_home),MEMOS_HERMES_BRIDGE_MODE='shared',
        LLM_PROVIDER='openai_compatible',LLM_ENDPOINT=base,LLM_MODEL=model,LLM_API_KEY=key,
        LLM_FALLBACK_TO_HOST='false',L3_LLM_PROVIDER='openai_compatible',L3_LLM_ENDPOINT=base,
        L3_LLM_MODEL=model,L3_LLM_API_KEY=key,SKILL_EVOLVER_PROVIDER='openai_compatible',
        SKILL_EVOLVER_ENDPOINT=base,SKILL_EVOLVER_MODEL=model,SKILL_EVOLVER_API_KEY=key,
        TELEMETRY_ENABLED='false',HUB_ENABLED='false',EMBEDDING_PROVIDER='local')
    child={**os.environ,**env}
    with socket.socket() as listener:
        listener.bind(('127.0.0.1',0));port=listener.getsockname()[1]
    endpoint=f'http://127.0.0.1:{port}'
    log_path=root/'memos-native-http.private.log'
    with log_path.open('ab') as log:
        log_path.chmod(0o600)
        process=subprocess.Popen(['node',str(REPO/'provider_adapters/memos_service.mjs'),str(port)],
            cwd=root,env=child,stdin=subprocess.DEVNULL,stdout=log,stderr=log)
    receipt=None
    def stop():
        nonlocal receipt
        if receipt is None or receipt['state'] != 'verified-inventory-stopped':
            receipt = stop_native(root, process, receipt)
            if receipt['state'] == 'verified-inventory-stopped':
                atexit.unregister(stop)
        return receipt
    atexit.register(stop)
    deadline=time.monotonic()+90;health=None
    while time.monotonic()<deadline and process.poll() is None:
        try:
            candidate=request(endpoint,'/api/v1/health',None,2)
            if candidate.get('service')=='memos-local-plugin' or candidate.get('status')=='ok':
                health=candidate;break
        except Exception:pass
        time.sleep(.2)
    if health is None:
        stop();raise RuntimeError('Native MemOS HTTP service failed health check; inspect private log')
    # Our HTTP adapter awaits the public core.init() lifecycle before serving.
    if health.get('ok') is False:
        save(root/'native-startup-failure.json',{'state':'native-health-failed','health':health})
        stop();raise RuntimeError('Native MemOS reported unhealthy; no questions may run')
    from pacbench.source_policy import PREFETCH_PROTOCOL as VERSION
    declaration={'protocol':VERSION,'provider':'memos','state':'source',
        'reason':'This arm natively imports original text as raw document traces; generated extraction is not claimed'}
    save(root/'prefetch-provenance.json',declaration)
    env['PACBENCH_PREFETCH_PROVENANCE']=json.dumps(declaration)
    save(root/'memos-document-config.json',{'endpoint':endpoint,'ingestion_condition':ingest_condition})
    save(root/'native-server-setup.json',{'route':'Pinned native public core bootstrap and HTTP API; unchanged Hermes memtensor stdio bridge',
        'provider_revision':revision,'source_type':'official-npm-release','native_package_release':release,'endpoint':endpoint,'pid':process.pid,'health':health,
        'model':model,'reasoning_condition':os.environ.get('PACBENCH_MEMOS_REASONING_CONDITION','native-default'),'embedding':'Native local MiniLM384; verified cached assets; offline loading',
        'inference_overrides':'Exact selected OpenAI-compatible model; host fallback disabled; native output/reasoning/batching defaults unchanged',
        'http_role':'Hermes viewer role: autoRecovery false; native stdio bridge owns recovery writes',
        'ingestion_condition':ingest_condition,'extraction_performed':False,
        'retrieval_credit':'source-assisted','native_plugin_name':'memtensor',
        'provider_clock':'Real native processing clock; imported trace/source timestamps preserve original scenario dates',
        'plugin_source_sha256':hashlib.sha256((plugin/'__init__.py').read_bytes()).hexdigest()})
    return stop
