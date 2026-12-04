"""Provision Mem0 OSS and verify retained canary evidence."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess

from pacbench import harness
from pacbench.evidence_store import save
from pacbench.providers import HERMES_TOOLS

def check_canary(root):
    """Re-audit the saved canary without opening the retired provider account."""
    from pacbench.evidence_store import file_sha as sha
    from pacbench.gateway_reuse import MEM0_PLUGIN_SHA256
    from pacbench.judging.retained_week import audit_document_canary

    audit = audit_document_canary(root, 'mem0')
    installed = audit.root/'hermes-home/plugins/mem0'
    plugin_files = {p.name: sha(p) for p in sorted(installed.glob('*.py'))}
    installed_sha = hashlib.sha256(json.dumps(plugin_files, sort_keys=True).encode()).hexdigest()
    if (audit.condition['version'] != 'OSS 2.2.1'
            or audit.condition['tool_names'] != list(HERMES_TOOLS['mem0'])
            or installed_sha != MEM0_PLUGIN_SHA256):
        raise ValueError('Mem0 canary static runtime differs from the Week condition')
    return audit.bindings


def mem0_model_settings(model: str, base: str, *, openrouter: bool = False) -> dict:
    """Fields applied to the native Mem0 SDK config after its setup builder."""
    settings = {'openai_base_url': base}
    if openrouter:
        # Native Mem0 gives this setting precedence over openai_base_url.
        settings['openrouter_base_url'] = base
    from pacbench.openrouter_route import MODEL as OPENROUTER_MODEL
    if model in {'muse-spark-1.3-contributor', OPENROUTER_MODEL}:
        settings['is_reasoning_model'] = True
    return settings


def _mem0_plan(root, model, base, key):
    return {'model': model, **mem0_model_settings(model, base, openrouter=True)}


def _check_mem0_resume(arm):
    home, model, memory_key = arm.home, arm.model, arm.memory_key
    config=json.loads((home/'mem0.json').read_text())
    expected = 'pacbench-' + arm.root_hash[:24]
    if (config.get('mode')!='oss' or config.get('user_id')!=expected or
        config['oss']['llm']['config']['model']!=model or config['oss'].get('graph_store') or
        config['oss']['llm']['config']['api_key']!=memory_key):raise ValueError('Retained Mem0 native configuration differs')
    from pacbench.gateway_client import validate_route
    validate_route(config['oss']['llm']['config']['openai_base_url'],memory_key)


def _provision_mem0(arm):
    if arm.resume:
        _check_mem0_resume(arm)
        return
    root, home, env, model = arm.root, arm.home, arm.env, arm.model
    client_key, memory_key = arm.driver_key, arm.memory_key
    inference_route = arm.inference_route
    identity = "pacbench-" + arm.root_hash[:24]
    extraction_url = arm.memory_url
    configured_model = model if model != "unconfigured" else os.environ.get("MODEL", "muse-spark-1.3-contributor")
    # Invoke the documented agent-driven OSS setup, not a custom SDK shim.
    command = [str(harness.ISOLATED_BIN), "memory", "setup", "mem0", "--mode", "oss",
               "--oss-llm", "openai", "--oss-llm-model", configured_model,
               "--oss-llm-url", extraction_url, "--oss-embedder", "ollama",
               "--oss-embedder-model", "nomic-embed-text", "--oss-embedder-url", "http://127.0.0.1:11435",
               "--oss-vector", "qdrant", "--oss-vector-path", str((root / "qdrant").resolve()),
               "--user-id", identity]
    proc = subprocess.run(command, env={**os.environ, **env, "HERMES_HOME": str(home.resolve())},
                          capture_output=True, text=True, timeout=90)
    save(root / "native-setup.json", {"command": command, "returncode": proc.returncode,
                                     "stdout": proc.stdout, "stderr": proc.stderr})
    if proc.returncode or not (home / "mem0.json").exists():
        # The pinned top-level argparse rejects flags documented by its plugin.
        # Use the README's manual mem0.json path and the plugin's own config builder.
        builder = '''
import json,sys
from pathlib import Path
sys.path.insert(0, sys.argv[4])
from pacbench.providers import provider_module
build_oss_config = provider_module("mem0", "_setup").build_oss_config
Mem0MemoryProvider = provider_module("mem0").Mem0MemoryProvider
flags=json.loads(sys.argv[1])
oss,_=build_oss_config(flags)
Mem0MemoryProvider().save_config({"mode":"oss","user_id":sys.argv[2],"oss":oss},sys.argv[3])
'''
        flags = {"oss_llm": "openai", "oss_llm_model": configured_model,
                 "oss_llm_url": extraction_url, "oss_embedder": "ollama",
                 "oss_embedder_model": "nomic-embed-text", "oss_embedder_url": "http://127.0.0.1:11435",
                 "oss_vector": "qdrant", "oss_vector_path": str((root / "qdrant").resolve())}
        proc = subprocess.run([str(harness.ISOLATED_BIN.parent / "python"), "-c", builder,
                               json.dumps(flags), identity, str(home.resolve()), str(harness.REPO)],
                              env={**os.environ, **env, "HERMES_HOME": str(home.resolve())},
                              cwd=harness.ISOLATED_TREE, capture_output=True, text=True, timeout=30)
        save(root / "native-manual-setup.json", {"route": "README manual OSS mem0.json",
             "flags": flags, "returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr})
        if proc.returncode or not (home / "mem0.json").exists():
            raise RuntimeError("documented manual Mem0 setup failed; see native-manual-setup.json")
    config = json.loads((home / "mem0.json").read_text())
    # README recommends 6000 characters for 8k-context embedders.
    from pacbench.gateway_client import validate_route
    actual_url = config["oss"]["llm"]["config"]["openai_base_url"]
    validate_route(actual_url, client_key)
    if actual_url != extraction_url:
        raise RuntimeError("Mem0 model endpoint differs from the isolated gateway project")
    config['oss']['llm']['config'].update(mem0_model_settings(
        configured_model, extraction_url, openrouter=inference_route == 'openrouter'))
    config['oss']['llm']['config']['api_key'] = memory_key
    config["sync_max_chars"] = 6000
    # The README's manual setup documents this SDK flag for reasoning
    # models. Its name heuristic knows GPT/o-series, but not Spark/DeepSeek. Let
    # the native SDK choose its reasoning-model request parameters rather
    # than treating Spark as a legacy chat model with a 2,000-token cap.
    if config['oss']['llm']['config'].get('is_reasoning_model') is True:
        save(root/'model-compatibility.json',{
            'model':configured_model,'is_reasoning_model':True,
            'route':'Hermes Mem0 README manual OSS configuration; native SDK explicit model classification',
            'output_budget_override':False,'reasoning_effort_override':False})
    # Leave output budgets and reasoning effort to the native SDK.
    save(home / "mem0.json", config)
    os.chmod(home / "mem0.json", 0o600)
    (home / ".env").write_text("OPENAI_API_KEY=" + memory_key + "\n")
    os.chmod(home / ".env", 0o600)
