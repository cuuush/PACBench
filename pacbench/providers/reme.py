"""Configure the ReMe service and verify native resource receipts."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

from pacbench.evidence_store import binding_digest
from pacbench.gateway_client import local_endpoint as local_endpoint


def shutdown_log(path, pid, offset, length=None):
    """Bind the native shutdown and process-exit messages to the same byte range."""
    digest = hashlib.sha256()
    closed = finished = False
    exit_message = f'Finished server process [{pid}]'.encode()
    with path.open('rb') as stream:
        size = os.fstat(stream.fileno()).st_size
        if type(offset) is not int or not 0 <= offset <= size:
            raise ValueError('Invalid ReMe shutdown log offset')
        length = size - offset if length is None else length
        if type(length) is not int or not 0 <= length <= size - offset:
            raise ValueError('Invalid ReMe shutdown log length')
        stream.seek(max(0, offset - 1))
        starts_line = offset == 0 or stream.read(1) == b'\n'
        remaining = length
        while remaining:
            line = stream.readline(remaining)
            if not line:
                raise ValueError('Truncated ReMe shutdown log')
            remaining -= len(line)
            digest.update(line)
            if starts_line and line.startswith(b'INFO:') and line.endswith(b'\n'):
                message = line[5:].strip()
                if message == b'Application shutdown complete.':
                    closed = True
                elif closed and message == exit_message:
                    finished = True
            starts_line = True
    return {'native_shutdown_complete': finished,
            'log_slice': {'path': str(path), 'offset': offset, 'length': length, 'sha256': digest.hexdigest()}}


def verified_shutdown_log(record):
    proof = record.get('log_slice')
    if not isinstance(proof, dict) or type(proof.get('length')) is not int:
        return False
    try:
        observed = shutdown_log(Path(proof['path']), record['pid'], proof['offset'], proof['length'])
    except (KeyError, OSError, TypeError, ValueError):
        return False
    return observed['native_shutdown_complete'] and observed['log_slice'] == proof


def check_canary(root):
    """Re-audit the pinned native source, capture, shutdown, and receipts."""
    from pacbench.evidence_store import file_binding as binding
    from pacbench.judging.retained_scope import read_canary_binding as read
    from pacbench.judging.retained_week import (
        audit_document_canary,
        verify_listener_stopped,
    )

    audit = audit_document_canary(root, 'reme')
    root = audit.root
    setup = read(binding(root/'native-server-setup.json'))
    shutdown = read(binding(root/'native-service-stop.json'))
    proof = shutdown['log_slice']
    log = Path(proof['path'])
    if (setup['provider_revision'] != PINS['reme'][1]
            or setup['pid'] != audit.deployment['native_processes']['memory']['pid']
            or setup['pid'] != shutdown['pid'] or shutdown['forced_kill'] or not shutdown['native_shutdown_complete']
            or shutdown['returncode'] not in (0, -15) or log != root/'reme-native-service.private.log'
            or not verified_shutdown_log(shutdown)):
        raise ValueError('ReMe canary lacks its native shutdown proof')
    verify_listener_stopped(setup['endpoint'], 'ReMe')
    return audit.bindings


PINS = {
    "reme": ("https://github.com/agentscope-ai/ReMe.git", "36c23674ad8c599dae20b0687af40acd8ecb990e"),
    "memos": ("https://registry.npmjs.org/@memtensor/memos-local-plugin/-/memos-local-plugin-2.0.21.tgz", "3a3634e4469bf0e22c520954653959e28e6db130371d1a3b171fe7186d5ea539"),
}


def settings(provider: str, root: Path, endpoint: str, model: str) -> dict:
    endpoint = local_endpoint(endpoint)
    if not model.strip():
        raise ValueError("An explicit local model name is required")
    root = root.resolve()
    if provider == "reme":
        return {
            "plugin_name": "reme",
            "plugin_config_path": "hermes-home/reme/config.json",
            "plugin_config": {"mode": "embedded", "workspace_dir": str(root / "reme-workspace"), "reme_config": "default"},
            "environment": {
                "LLM_BACKEND": "openai", "LLM_MODEL_NAME": model,
                "LLM_BASE_URL": endpoint, "LLM_API_KEY": "local-not-a-secret",
            },
        }
    if provider == "memos":
        return {
            "plugin_name": "memtensor",
            "plugin_config_path": "memos-home/config.yaml",
            "plugin_config": {
                "version": 1,
                "llm": {"provider": "openai_compatible", "endpoint": endpoint, "model": model,
                        "apiKey": "", "fallbackToHost": False},
                "embedding": {"provider": "local", "local": {"offline": True}},
                "hub": {"enabled": False}, "telemetry": {"enabled": False},
            },
            "environment": {
                "MEMOS_HOME": str(root / "memos-home"), "MEMOS_HERMES_BRIDGE_MODE": "shared",
                "LLM_PROVIDER": "openai_compatible", "LLM_ENDPOINT": endpoint,
                "LLM_MODEL": model, "LLM_API_KEY": "", "LLM_FALLBACK_TO_HOST": "false",
                "L3_LLM_PROVIDER": "openai_compatible", "L3_LLM_ENDPOINT": endpoint,
                "L3_LLM_MODEL": model, "L3_LLM_API_KEY": "",
                "SKILL_EVOLVER_PROVIDER": "openai_compatible", "SKILL_EVOLVER_ENDPOINT": endpoint,
                "SKILL_EVOLVER_MODEL": model, "SKILL_EVOLVER_API_KEY": "",
                "EMBEDDING_PROVIDER": "local", "EMBEDDING_API_KEY": "",
                "TELEMETRY_ENABLED": "false", "HUB_ENABLED": "false",
            },
        }
    raise ValueError(f"Unsupported provider: {provider}")


def prepare(provider: str, root: Path, source: Path, endpoint: str, model: str) -> dict:
    """Prepare a new run-owned home; refuse to replace existing runtime state."""
    source = source.resolve()
    pin = PINS[provider][1]
    if provider == 'memos':
        from pacbench.provider_versions import verify_memos_package
        package,release=verify_memos_package(Path(__file__).resolve().parents[2])
        if source != package.resolve():
            raise ValueError('Select the verified official MemOS local release package')
        actual=release['sha256']
        plugin=source/'adapters/hermes/memos_provider'
    else:
        actual = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
        plugin=source/'integrations/hermes_agent'
    if actual != pin:
        raise ValueError(f"Provider source pin differs: expected {pin}, got {actual}")
    cfg = settings(provider, root, endpoint, model)
    if not (plugin / "__init__.py").is_file():
        raise ValueError("Native provider package is missing")
    root = root.resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    home = root / "hermes-home"
    home.mkdir(mode=0o700)
    plugins = home / "plugins"
    plugins.mkdir(mode=0o700)
    (plugins / cfg["plugin_name"]).symlink_to(plugin, target_is_directory=True)
    path = root / cfg["plugin_config_path"]
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg["plugin_config"], indent=2) + "\n")
    path.chmod(0o600)
    hermes_config = {"memory": {"provider": cfg["plugin_name"]}, "updates": {"check": False}}
    (home / "config.yaml").write_text(json.dumps(hermes_config, indent=2) + "\n")
    (home / "config.yaml").chmod(0o600)
    env = {**cfg["environment"], "HERMES_HOME": str(home)}
    report = {"provider": provider, "provider_revision": actual, "environment": env,
              "qualification": "configuration-only", "ingestion_verified": False,
              "fresh_session_recall_verified": False}
    (root / "runtime.json").write_text(json.dumps(report, indent=2) + "\n")
    return report


def audit_reme_resource_receipt(result, day, text, source_ids):
    """Require actual native action and indexed source-linked card witnesses."""
    errors=[]
    digest=hashlib.sha256(text.encode()).hexdigest()
    relative=f'resource/{day}/source-{digest}.txt'
    receipt=result.get('native_result',{})
    response=receipt.get('response',{})
    items=response.get('metadata',{}).get('results',[])
    matches=[i for i in items if i.get('path')==relative]
    metadata=(matches[0].get('metadata') or {}) if len(matches)==1 else {}
    nodes = receipt.get('hook_metadata', {}).get('observed_index_nodes', [])
    linked = {node.get('path'): node.get('front_matter', {}).get('source_resource')
              for node in nodes if node.get('chunk_ids')}
    added = [i for i in items if (i.get('metadata') or {}).get('action') == 'added']
    expected = {i['metadata'].get('path'): f"[[{i.get('path')}]]" for i in added}
    card=result.get('card_text')
    if (result.get('ingestion_condition')!='native-resource-document-extraction-v1' or
            result.get('resource_path')!=relative or result.get('document_sha256')!=digest or
            result.get('stored_source_sha256')!=digest or result.get('source_ids')!=source_ids or
            result.get('source_readback_exact') is not True or result.get('manual_job_invocations')!=0 or
            result.get('native_defaults') is not True):
        errors.append('ReMe native document delivery/source binding is unproven')
    if (receipt.get('protocol')!='reme-native-resource-observer-v1' or
            receipt.get('processing_forced') is not False or response.get('success') is not True or
            receipt.get('response_sha256')!=binding_digest(response) or
            len(matches)!=1 or matches[0].get('success') is not True or
            metadata.get('action')!='added' or metadata.get('source_resource')!=f'[[{relative}]]' or
            'error' in (metadata.get('index') or {})):
        errors.append('ReMe native resource processing did not complete')
    if (not isinstance(card,str) or hashlib.sha256(card.encode()).hexdigest()!=result.get('card_sha256') or
            f'[[{relative}]]' not in (card or '') or result.get('card_path')!=metadata.get('path') or
            not str(result.get('card_path','')).startswith(f'daily/{day}/') or
            receipt.get('hook_metadata',{}).get('index_observation_complete') is not True or
            len(nodes) != len(added) or len(linked) != len(nodes) or linked != expected or
            linked.get(result.get('card_path')) != f'[[{relative}]]'):
        errors.append('ReMe generated memory card/index provenance is unproven')
    return errors
