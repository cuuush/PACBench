"""Inspect and smoke-test one plugin inside the pinned Hermes interpreter."""
import hashlib
import inspect
import json
import os
from pathlib import Path
import sys


def capabilities(provider):
    if provider is None:
        return {'available': False, 'reason': 'native provider failed to load', 'tools': []}
    available = provider.is_available()
    location = inspect.getsourcefile(type(provider))
    return {'available': available, 'reason': '' if available else (provider.unavailable_reason() or 'native setup incomplete'),
            'tools': [schema.get('name', schema.get('function', {}).get('name')) for schema in provider.get_tool_schemas()],
            'loaded_native_provider': provider.name, 'loaded_provider_module': location,
            'loaded_source_sha256': hashlib.sha256(Path(location).read_bytes()).hexdigest() if location else None}


def read_only_smoke(provider):
    from hermes_constants import get_hermes_home

    try:
        provider.initialize('pacbench-read-only-smoke', hermes_home=str(get_hermes_home()), platform='cli')
        thread = getattr(provider, '_init_thread', None)
        if thread is not None:
            thread.join()  # The parent bounds the entire smoke, including readiness and shutdown.
        name = provider.name
        tool, args = None, {}
        if name == 'cognee':
            output = json.dumps({'success': provider._is_usable(), 'mode': 'native read-only dataset inventory',
                                 'datasets': provider._backend.list_datasets(timeout=10)})
        elif name == 'reme':
            output = json.dumps({'success': provider._backend_available is True,
                                 'mode': 'native health; automatic-prefetch-only'})
        else:
            tool = {'memtensor': 'memos_skill_list', 'holographic': 'fact_store', 'memcal': 'memcal_list_days',
                    'mem0': 'mem0_search', 'hindsight': 'hindsight_recall', 'openviking': 'viking_search',
                    'supermemory': 'supermemory-profile', 'honcho': 'honcho_profile'}[name]
            if name == 'holographic':
                args = {'action': 'list'}
            elif name in {'mem0', 'hindsight', 'openviking'}:
                args = {'query': 'native read-only capability check'}
            output = provider.handle_tool_call(tool, args)
        return {'tool': tool, 'arguments': args, 'output': output}
    finally:
        provider.shutdown()


if __name__ == '__main__':
    # Match python -c in the Hermes checkout. PACBench's sibling modules
    # (e.g. mem0.py) must never shadow the installed native SDKs.
    if not sys.flags.safe_path:
        sys.path[0] = ''
    name, descriptor, mode = sys.argv[1:]
    fd = int(descriptor)
    os.set_inheritable(fd, False)
    with os.fdopen(fd, 'w', encoding='utf-8') as receipts:
        from plugins.memory import load_memory_provider

        provider = load_memory_provider(name, register_skills=False)
        info = capabilities(provider)
        print(json.dumps(info), file=receipts, flush=True)
        if mode == 'smoke' and info['available']:
            print(json.dumps(read_only_smoke(provider)), file=receipts, flush=True)
