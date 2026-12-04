"""Run-owned OpenViking server using documented local/model configuration."""
from __future__ import annotations
import atexit
import json
import os
import re
import signal
import socket
import subprocess
import time
import urllib.request
from pathlib import Path

from pacbench.evidence_store import save
from pacbench.gateway_client import validate_route



def plan_config(root, model, base, key, *, port):
    """Build native config without starting a server or accessing the network."""
    config={'storage':{'workspace':str((root/'openviking-data').resolve())},
         'embedding':{'dense':{'provider':'ollama','model':'nomic-embed-text',
             'api_base':'http://127.0.0.1:11435/v1','dimension':768,'input':'text'}},
         'vlm':{'provider':'openai','model':model,'api_base':base,'api_key':key},
         'server':{'host':'127.0.0.1','port':port,'observability':{
             'traces':{'enabled':True,'protocol':'local','local_path':str((root/'provider-api-calls.jsonl').resolve())},
             'dump_body':{'enabled':True,'max_bytes':8_000_000}}}}
    if os.environ.get('PACBENCH_OPENVIKING_IMPORT_CONDITION', 'native-defaults') != 'native-defaults':
        raise ValueError('The historical OpenViking import condition requires its reviewed checkout')
    return config


def shutdown_warnings(log_path, offset):
    """Read only native shutdown diagnostics emitted since this stop began."""
    warning = re.compile(rb'\[QueueManager\] (?:Drain timeout for [\w.-]+, cancelling \d+ in-flight task\(s\)'
                         rb'|Worker thread [\w.-]+ did not exit in time)|OpenVikingService close (?:failed|cancelled) during shutdown')
    with log_path.open('rb') as stream:
        stream.seek(offset)
        return [match.group().decode() for line in stream if (match := warning.search(line))]


def drain_queues(endpoint, stop_file):
    from pacbench.providers.openviking import SESSION_COMMIT_TIMEOUT_S, native_queue_barrier

    def read(path, body=None, *, timeout):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(endpoint + path, data=data, headers={
            'Content-Type':'application/json', 'X-OpenViking-Account':'default', 'X-OpenViking-User':'default'})
        # A dead observer is a quick failure. Only known native work warrants a long wait.
        with urllib.request.urlopen(req, timeout=min(2, timeout) if body is None else timeout) as response:
            return json.load(response)

    barrier = native_queue_barrier(read, read, deadline=time.monotonic() + SESSION_COMMIT_TIMEOUT_S,
                                  required={'Embedding','Semantic','SessionCommit'}, stop_file=stop_file)
    return {key:barrier[key] for key in ('state','initial_state','queues','waits')}


def stop_server(process, endpoint, log_path, *, healthy, stop_file):
    requested = process.poll() is None
    try:
        offset = log_path.stat().st_size
    except OSError:
        offset = None
    drain = {'state':'unavailable'}
    if requested:
        if healthy:
            try:
                drain = drain_queues(endpoint, stop_file)
            except Exception as exc:
                # Even an unavailable native observer must let the owned process exit.
                drain['state'] = type(exc).__name__
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    code = process.returncode
    # The stock launcher maps Uvicorn's replayed SIGTERM to SystemExit(143).
    expected = code == 0 or (requested and code in (-signal.SIGTERM, 128 + signal.SIGTERM))
    try:
        warnings = shutdown_warnings(log_path, offset) if offset is not None else None
    except OSError:
        warnings = None
    drain.update(log_offset=offset, shutdown_warnings=warnings)
    return {'pid':process.pid, 'returncode':code, 'expected_exit':expected, 'forced_kill':code == -signal.SIGKILL,
            'native_shutdown_complete': expected and drain['state'] == 'ready' and warnings == [],
            'queue_drain':drain}


def start(root,env,model,base,key):
    validate_route(base,key)
    binary=Path(__file__).resolve().parents[1]/'vendor/venv-openviking/bin/openviking-server'
    if not binary.exists():raise RuntimeError('Install OpenViking in vendor/venv-openviking first')
    version=subprocess.check_output([str(binary.parent/'python'),'-c',
        'from importlib.metadata import version; print(version("openviking"))'],text=True,timeout=15).strip()
    with socket.socket() as s:
        s.bind(('127.0.0.1',0));port=s.getsockname()[1]
    cfg=plan_config(root,model,base,key,port=port)
    save(root/'import-condition.json',{'condition':'native-defaults', 'vlm_max_concurrent':32,
                                      'comparison_caveat':'Native default concurrency'})
    path=root/'ov.conf';save(path,cfg);os.chmod(path,0o600)
    endpoint=f'http://127.0.0.1:{port}'
    env.update(OPENVIKING_ENDPOINT=endpoint,OPENVIKING_CONFIG_FILE=str(path.resolve()),
               OPENVIKING_API_KEY='',OPENVIKING_ACCOUNT='default',OPENVIKING_USER='default',OPENVIKING_AGENT='')
    # Current upstream CLI accepts --config; its validated configuration is the
    # manual setup route. No prompts, missions or extraction settings are changed.
    log_path = root / 'openviking-server.log'
    log=log_path.open('ab')
    process=subprocess.Popen([str(binary),'--config',str(path.resolve())],
        env={**os.environ,**env},cwd=root,stdout=log,stderr=log)
    log.close()
    receipt = health = None
    def stop():
        nonlocal receipt
        if receipt is None:
            receipt = stop_server(process, endpoint, log_path, healthy=health is not None, stop_file=env.get('PACBENCH_STOP_FILE'))
            atexit.unregister(stop)
        return receipt
    atexit.register(stop)
    deadline=time.monotonic()+120
    while time.monotonic()<deadline and process.poll() is None:
        try:
            with urllib.request.urlopen(endpoint+'/health',timeout=2) as response:health=json.load(response)
            break
        except (OSError,ValueError):time.sleep(.2)
    save(root/'native-server-setup.json',{'route':'OpenViking documented ov.conf and --config',
        'version':version,'endpoint':endpoint,'health':health,'pid':process.pid,
        'model':model,'embedding':'local Ollama nomic-embed-text','starter_facts':False})
    if health is None:
        stop();raise RuntimeError('OpenViking local startup failed; inspect openviking-server.log')
    return stop
