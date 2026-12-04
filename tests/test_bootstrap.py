import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from pacbench import bootstrap


def test_setup_installs_verifies_and_starts_by_default(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(bootstrap, 'install_blockers', lambda _: [])
    monkeypatch.setattr(bootstrap, 'install', calls.append)
    monkeypatch.setattr(bootstrap, 'verify',
                        lambda _, *, warm_models: calls.append(('verify', warm_models)) or {'state': 'pass'})
    monkeypatch.setattr(bootstrap, 'start_services', lambda: calls.append('start') or {'state': 'ready'})

    assert bootstrap.main([]) == 0
    assert calls == [*bootstrap.COMPONENTS, ('verify', True), 'start']
    assert '"state": "ready"' in capsys.readouterr().out


def test_installer_environment_removes_model_keys_preserves_proxy(monkeypatch, tmp_path):
    monkeypatch.setenv('OPENROUTER_API_KEY', 'secret')
    monkeypatch.setenv('PACBENCH_OPENROUTER_DIRECT_TOKEN', 'private')
    monkeypatch.setenv('META', 'legacy')
    monkeypatch.setenv('PACBENCH_DIRECT_UPSTREAM_KEY', 'legacy-direct')
    monkeypatch.setenv('HTTPS_PROXY', 'http://proxy:8080')
    monkeypatch.delenv('XDG_CACHE_HOME', raising=False)
    env = bootstrap.environment(tmp_path)
    assert 'OPENROUTER_API_KEY' not in env
    assert 'PACBENCH_OPENROUTER_DIRECT_TOKEN' not in env
    assert 'META' not in env
    assert 'PACBENCH_DIRECT_UPSTREAM_KEY' not in env
    assert env['HTTPS_PROXY'] == 'http://proxy:8080'
    assert env['XDG_CACHE_HOME'] == str(tmp_path / '.bootstrap-cache')


def test_existing_source_mismatch_is_preserved(monkeypatch, tmp_path):
    monkeypatch.setattr(bootstrap, 'output', lambda *_: 'different-revision')
    monkeypatch.setattr(bootstrap, 'command', lambda *_: pytest.fail('modified existing source'))
    with pytest.raises(RuntimeError, match='preserve/move'):
        bootstrap.source('unused', 'expected', tmp_path)


def test_failed_source_setup_leaves_destination_available_for_retry(tmp_path):
    origin = tmp_path / 'upstream'
    subprocess.run(['git', 'init', '--quiet', str(origin)], check=True)
    (origin / 'provider.txt').write_text('original\n')
    subprocess.run(['git', '-C', str(origin), 'add', 'provider.txt'], check=True)
    subprocess.run(['git', '-C', str(origin), '-c', 'user.name=PACBench',
                    '-c', 'user.email=pacbench@example.test', 'commit', '--quiet', '-m', 'Source'], check=True)
    revision = subprocess.check_output(['git', '-C', str(origin), 'rev-parse', 'HEAD'], text=True).strip()
    destination = tmp_path / 'runtime' / 'provider'
    patch = tmp_path / 'invalid.diff'
    patch.write_text('invalid patch')

    with pytest.raises(subprocess.CalledProcessError):
        bootstrap.source(str(tmp_path / 'missing'), revision, destination)
    assert list(destination.parent.iterdir()) == []
    with pytest.raises(subprocess.CalledProcessError):
        bootstrap.source(str(origin), revision, destination, patch=patch)
    assert list(destination.parent.iterdir()) == []

    bootstrap.source(str(origin), revision, destination)
    assert (destination / 'provider.txt').read_text() == 'original\n'
    assert list(destination.parent.iterdir()) == [destination]


def test_existing_download_mismatch_is_preserved(tmp_path):
    path = tmp_path / 'asset'
    path.write_bytes(b'original')
    with pytest.raises(RuntimeError, match='refusing to replace'):
        bootstrap.download('https://unused', path, 'wrong')
    assert path.read_bytes() == b'original'


def test_valid_download_reuses_offline_file(tmp_path, monkeypatch):
    path = tmp_path / 'asset'
    path.write_bytes(b'verified')
    monkeypatch.setattr(bootstrap.urllib.request, 'urlopen', lambda *_: pytest.fail('unexpected download'))
    bootstrap.download('https://unused', path, hashlib.sha256(b'verified').hexdigest())


def test_source_patch_comparison_uses_fixed_abbreviation(tmp_path, monkeypatch):
    patch = tmp_path / 'reviewed.diff'
    patch.write_bytes(b'exact patch')
    monkeypatch.setattr(bootstrap, 'output', lambda args: 'revision' if 'rev-parse' in args else '' if 'ls-files' in args else ' M file')
    def diff(args):
        assert '--abbrev=8' in args
        return b'exact patch'
    monkeypatch.setattr(bootstrap.subprocess, 'check_output', diff)
    bootstrap.source('unused', 'revision', tmp_path, patch=patch)


@pytest.mark.parametrize('damage', [None, 'weights', 'parameters'])
def test_native_nomic_provenance_requires_unchanged_original(tmp_path, damage):
    blobs = tmp_path / 'blobs'
    blobs.mkdir()
    def blob(data):
        digest = hashlib.sha256(data).hexdigest()
        (blobs / ('sha256-' + digest)).write_bytes(data)
        return {'digest': 'sha256:' + digest, 'size': len(data), 'mediaType': 'application/vnd.ollama.image.model'}
    original = {'config': blob(b'config'), 'layers': [blob(b'weights')]}
    data = json.dumps(original).encode()
    reference = blob(data)
    reference['mediaType'] = 'application/vnd.docker.distribution.manifest.v2+json'
    expected = reference['digest'].split(':')[1]
    native = {**original, 'layers': [*original['layers'], reference]}
    if damage == 'weights':
        (blobs / original['layers'][0]['digest'].replace(':', '-')).write_bytes(b'changed')
    elif damage == 'parameters':
        native['config'] = blob(b'changed')
    manifest = tmp_path / 'manifests/registry.ollama.ai/library/nomic-embed-text/latest'
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps(native))
    if damage:
        with pytest.raises(RuntimeError):
            bootstrap.verify_nomic(tmp_path, expected)
    else:
        bootstrap.verify_nomic(tmp_path, expected)


def test_start_services_is_explicit_and_does_not_run_after_failed_identity_check(monkeypatch,capsys):
    monkeypatch.setattr(bootstrap,'verify',lambda _:dict(state='pass'))
    monkeypatch.setattr(bootstrap,'start_services',lambda:dict(state='ready',paid_calls=0))
    assert bootstrap.main(['--check','--start-services'])==0
    assert json.loads(capsys.readouterr().out)['services']['paid_calls']==0
    monkeypatch.setattr(bootstrap,'verify',lambda _:dict(state='blocked'))
    monkeypatch.setattr(bootstrap,'start_services',lambda:pytest.fail('started with failed identities'))
    assert bootstrap.main(['--check','--start-services'])==1


def test_check_does_not_install_or_start_services(monkeypatch, capsys):
    monkeypatch.setattr(bootstrap, 'install_blockers', lambda _: pytest.fail('checked installation tools'))
    monkeypatch.setattr(bootstrap, 'install', lambda _: pytest.fail('installed from offline check'))
    monkeypatch.setattr(bootstrap, 'verify', lambda _: {'state': 'pass'})
    monkeypatch.setattr(bootstrap, 'start_services', lambda: pytest.fail('started from offline check'))
    assert bootstrap.main(['--check']) == 0
    assert json.loads(capsys.readouterr().out) == {'state': 'pass'}


def test_services_require_verified_embeddings():
    with pytest.raises(SystemExit) as exc:
        bootstrap.main(['--check', '--start-services', '--components', 'cognee'])
    assert exc.value.code == 2


def test_check_prints_install_command_for_blocked_components(monkeypatch, capsys):
    checks = [{'component': 'hermes', 'state': 'pass'}, {'component': 'embeddings', 'state': 'blocked'}]
    monkeypatch.setattr(bootstrap, 'verify', lambda _: {'state': 'blocked', 'checks': checks})
    assert bootstrap.main(['--check']) == 1
    report = json.loads(capsys.readouterr().out)
    assert './scripts/setup --install --components embeddings' in report['next_step']


def test_install_checks_tools_for_selected_components_only(monkeypatch, capsys):
    monkeypatch.setattr(bootstrap.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(bootstrap.platform, 'machine', lambda: 'x86_64')
    monkeypatch.setattr(bootstrap.shutil, 'which', lambda command: None)
    monkeypatch.setattr(bootstrap, 'install', lambda *_: pytest.fail('installed without required tools'))
    assert bootstrap.main(['--install', '--components', 'hermes']) == 1
    report = json.loads(capsys.readouterr().out)
    assert report['blockers'] == ['Required commands missing from PATH: git, uv']
    assert bootstrap.install_blockers(['supermemory']) == []


def test_backend_install_uses_reviewed_python_cpu_wheel_and_constraints(tmp_path,monkeypatch):
    folder=tmp_path/'vendor/runtime-locks';folder.mkdir(parents=True)
    lock=folder/'cognee.txt';lock.write_text('torch==2.15.0+cpu\nlitellm==1.109.1\n')
    (folder/'manifest.json').write_text(json.dumps({'components':{'cognee':{'python':'3.12.14','sha256':hashlib.sha256(lock.read_bytes()).hexdigest()}}}))
    monkeypatch.setattr(bootstrap,'ROOT',tmp_path);calls=[]
    monkeypatch.setattr(bootstrap,'command',lambda args,**kw:calls.append(args))
    bootstrap.venv('cognee',['cognee==1.6.8'],cpu_torch=True)
    assert calls[0][-2:] == ['3.12.14',tmp_path/'vendor/venv-cognee']
    assert 'torch==2.15.0+cpu' in calls[1] and '--no-deps' in calls[1]
    assert '--constraint' in calls[2] and lock in calls[2] and 'torch==2.15.0+cpu' in calls[2]


def test_cognee_tokenizer_offline_check_uses_runtime_cache(monkeypatch):
    def run(args, *, env, capture_output, **kwargs):
        assert 'local_files_only=True' in args[-1]
        assert 'tokenizer.json' in args[-1] and 'tokenizer_config.json' in args[-1]
        assert env['HF_HUB_CACHE'] == '/explicit/hub'
        assert capture_output
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.delenv('XDG_CACHE_HOME', raising=False)
    monkeypatch.setenv('HF_HUB_CACHE', '/explicit/hub')
    monkeypatch.setattr(bootstrap.subprocess, 'run', run)
    with pytest.raises(RuntimeError, match='unavailable in the local Hugging Face cache'):
        bootstrap.cognee_tokenizer(offline=True)


def test_hindsight_publishes_only_complete_postgres_software(monkeypatch, tmp_path):
    monkeypatch.setattr(bootstrap, 'ROOT', tmp_path)
    monkeypatch.setenv('PG0_EXECUTABLE', '/outside/pg0')
    destination = tmp_path / bootstrap.HINDSIGHT_PG0_INSTALLATION
    attempts = []

    def extract(args, *, env, **kwargs):
        binaries, state = Path(env['PG0_INSTALLATION_DIR']), Path(env['PG0_HOME'])
        assert not destination.exists() and 'PG0_EXECUTABLE' not in env
        state.mkdir()
        (state/'trial-data').touch()
        binaries.mkdir()
        (binaries/'postgres').touch()
        attempts.append(binaries)
        if len(attempts) == 1:
            raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(bootstrap.subprocess, 'run', extract)
    with pytest.raises(subprocess.CalledProcessError):
        bootstrap.install_hindsight_postgres()
    assert not destination.exists()
    bootstrap.install_hindsight_postgres()
    bootstrap.install_hindsight_postgres()
    assert len(attempts) == 2 and list(destination.iterdir()) == [destination/'postgres']
    assert list(destination.parent.iterdir()) == [destination]


def test_hindsight_warmup_and_offline_check_share_native_cache(monkeypatch, tmp_path):
    choice = tmp_path / 'native-hub'
    monkeypatch.setenv('SENTENCE_TRANSFORMERS_HOME', str(choice))
    monkeypatch.setenv('HF_HUB_CACHE', str(tmp_path / 'generic-hub'))
    monkeypatch.delenv('HF_HUB_OFFLINE', raising=False)
    modes = []

    def run(args, *, env, capture_output, **kwargs):
        assert args[0].endswith('vendor/venv-hindsight/bin/python')
        assert 'LocalSTEmbeddings().initialize()' in args[-1]
        assert 'LocalSTCrossEncoder().initialize()' in args[-1]
        assert env['SENTENCE_TRANSFORMERS_HOME'] == env['HF_HUB_CACHE'] == str(choice)
        modes.append((env.get('HF_HUB_OFFLINE'), capture_output))

    monkeypatch.setattr(bootstrap.subprocess, 'run', run)
    bootstrap.hindsight_models(offline=False)
    bootstrap.hindsight_models(offline=True)
    assert modes == [(None, False), ('1', True)]


def test_dependency_drift_is_blocked_optional_packages_are_not_required(tmp_path,monkeypatch):
    folder=tmp_path/'vendor/runtime-locks';folder.mkdir(parents=True)
    lock=folder/'cognee.txt';lock.write_text('litellm==1.109.1\npytest==9.1.1\n')
    (folder/'manifest.json').write_text(json.dumps({'components':{'cognee':{'python':'3.12.14','sha256':hashlib.sha256(lock.read_bytes()).hexdigest()}}}))
    monkeypatch.setattr(bootstrap,'ROOT',tmp_path)
    monkeypatch.setattr(bootstrap,'output',lambda _:json.dumps({'python':'3.12.14','packages':{'litellm':'1.109.1'}}))
    assert bootstrap.verify_constraints('cognee','unused')['installed_versions_checked']==1
    monkeypatch.setattr(bootstrap,'output',lambda _:json.dumps({'python':'3.12.14','packages':{'litellm':'1.110.0'}}))
    with pytest.raises(RuntimeError,match='version drift'):bootstrap.verify_constraints('cognee','unused')
    lock.write_text('litellm==changed\n')
    with pytest.raises(RuntimeError,match='reviewed manifest'):bootstrap.runtime_lock('cognee')


def test_memos_lock_checks_selected_dependencies_and_native_addons(tmp_path,monkeypatch):
    folder=tmp_path/'vendor/runtime-locks';folder.mkdir(parents=True)
    lock=folder/'memos-package-lock.json';lock.write_text(json.dumps({'packages':{'node_modules/selected':{'version':'1.2.3'},'node_modules/optional':{'version':'2.0.0'}}}))
    (folder/'manifest.json').write_text(json.dumps({'components':{'memos':{'sha256':hashlib.sha256(lock.read_bytes()).hexdigest()}}}))
    package=tmp_path/'package'
    for name,version in [('selected','1.2.3'),('@img/sharp-linux-x64','0.34.5'),('@img/sharp-libvips-linux-x64','1.2.4')]:
        path=package/'node_modules'/name/'package.json';path.parent.mkdir(parents=True);path.write_text(json.dumps({'version':version}))
    monkeypatch.setattr(bootstrap,'ROOT',tmp_path)
    assert bootstrap.verify_memos_dependencies(package)['installed_versions_checked']==1
    (package/'node_modules/selected/package.json').write_text('{"version":"1.2.4"}')
    with pytest.raises(RuntimeError,match='differs from lock'):bootstrap.verify_memos_dependencies(package)


def test_memos_installs_native_addons_with_the_reviewed_npm_lock(tmp_path, monkeypatch):
    vendor = tmp_path / 'vendor'
    package = vendor / 'memos-local-plugin/package'
    package.mkdir(parents=True)
    (vendor / 'MEMOS_LOCAL_PIN.json').write_text(json.dumps({'tarball': 'unused', 'sha256': 'unused'}))
    locks = vendor / 'runtime-locks'
    locks.mkdir()
    lock = locks / 'memos-package-lock.json'
    lock.write_text('reviewed lock')
    manifest = {'components': {'memos': {'sha256': hashlib.sha256(lock.read_bytes()).hexdigest()}}}
    (locks / 'manifest.json').write_text(json.dumps(manifest))
    calls = []
    monkeypatch.setattr(bootstrap, 'ROOT', tmp_path)
    monkeypatch.setattr(bootstrap, 'download', lambda *_: None)
    monkeypatch.setattr(bootstrap, 'verify_memos_package', lambda _: None)
    monkeypatch.setattr(bootstrap, 'command', lambda args, *, cwd: calls.append((args, cwd)))

    bootstrap.install('memos')

    assert (package / 'package-lock.json').read_bytes() == lock.read_bytes()
    assert calls == [(['npm', 'ci', '--omit=dev', '--include=optional', '--legacy-peer-deps'], package)]
