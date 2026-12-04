import hashlib
import json
import sys

import pytest

from pacbench.providers import provision


@pytest.fixture
def native_plugin(tmp_path, monkeypatch):
    tree = tmp_path / 'hermes'
    plugin = tree / 'plugins/memory/__init__.py'
    plugin.parent.mkdir(parents=True)
    (tree / 'plugins/__init__.py').touch()
    (tree / 'hermes_constants.py').write_text("def get_hermes_home(): return 'home'\n")
    package = tmp_path / 'site-packages'
    package.mkdir()
    (package / 'mem0.py').write_text('sdk_loaded = True\n')
    plugin.write_text("""
import json, os, time
from pathlib import Path
import mem0

def record(event):
    with Path(os.environ['PROBE_EVENTS']).open('a') as log:
        print(event, file=log)

class Provider:
    name = 'mem0'
    def is_available(self): return os.getenv('FAULT') != 'unavailable'
    def unavailable_reason(self): return 'unavailable'
    def get_tool_schemas(self): return [{'function': {'name': 'mem0_search'}}]
    def initialize(self, *_args, **_kw):
        record('initialize')
        assert mem0.sdk_loaded
    def handle_tool_call(self, tool, arguments):
        record('read')
        if os.getenv('FAULT') == 'timeout': time.sleep(30)
        return json.dumps({'result': 'empty'})
    def shutdown(self):
        record('shutdown')
        if os.getenv('FAULT') == 'shutdown': raise RuntimeError

def load_memory_provider(_name, *, register_skills):
    assert not register_skills
    print('native log can contain JSON: {}', flush=True)
    record('load')
    return Provider()
""")
    executable = tmp_path / 'bin/python'
    executable.parent.mkdir()
    executable.symlink_to(sys.executable)
    monkeypatch.setattr(provision.harness, 'ISOLATED_TREE', tree)
    monkeypatch.setattr(provision.harness, 'ISOLATED_BIN', executable.with_name('hermes'))
    events = tmp_path / 'events'
    return plugin, events, {'PYTHONPATH': str(package), 'PROBE_EVENTS': str(events)}


@pytest.mark.parametrize('fault,smoke,expected', [
    ('', True, ['load', 'initialize', 'read', 'shutdown']),
    ('', False, ['load']),
    ('unavailable', True, ['load']),
    ('shutdown', True, ['load', 'initialize', 'read', 'shutdown']),
    ('timeout', True, ['load', 'initialize', 'read']),
])
def test_native_preflight_preserves_each_stage(tmp_path, native_plugin, fault, smoke, expected):
    plugin, events, env = native_plugin
    result = provision.probe(tmp_path, 'mem0', {**env, 'FAULT': fault}, smoke=smoke,
                             smoke_timeout_s=0.5 if fault == 'timeout' else 5)
    assert events.read_text().splitlines() == expected
    assert result['loaded_source_sha256'] == hashlib.sha256(plugin.read_bytes()).hexdigest()
    assert result['available'] == (fault != 'unavailable')
    assert result['tools'] == ['mem0_search'] and result['live_verified'] is False
    if fault in ('timeout', 'shutdown'):
        assert result['read_only_smoke'] == {'error': 'TimeoutExpired' if fault == 'timeout' else 'ValueError'}
        assert not provision.smoke_succeeded(result)
    elif not smoke or fault == 'unavailable':
        assert 'read_only_smoke' not in result
    else:
        assert provision.smoke_succeeded(result)
        assert json.loads(result['read_only_smoke']['output']) == {'result': 'empty'}
