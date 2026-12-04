"""Saved native prompt and project-discovery isolation; no provider accuracy mocks."""
from contextlib import nullcontext
import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from pacbench import harness
from pacbench.context_isolation import actual_context, workspace_for


def native_prompt(home, cwd, prompt):
    home.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(prompt.encode()).hexdigest()
    with sqlite3.connect(home / 'state.db') as db:
        db.execute('CREATE TABLE system_prompts (hash TEXT, prompt TEXT)')
        db.execute('CREATE TABLE sessions (id TEXT, cwd TEXT, system_prompt TEXT, system_prompt_hash TEXT)')
        db.execute('INSERT INTO system_prompts VALUES (?,?)', (digest, prompt))
        db.execute('INSERT INTO sessions VALUES (?,?,NULL,?)', ('native-session', str(cwd), digest))


def test_actual_prompt_rejects_project_context_even_with_clean_cwd(tmp_path):
    home = tmp_path / 'arm/hermes-home'
    workspace = workspace_for(home)
    native_prompt(home, workspace, 'Native agent\n# Project Context\nPrivate benchmark notes')
    result = actual_context(home, 'native-session', workspace)
    assert result['state'] == 'fail' and 'project context' in result['reason']


def test_actual_prompt_rejects_native_cwd_mismatch(tmp_path):
    home = tmp_path / 'arm/hermes-home'
    workspace = workspace_for(home)
    native_prompt(home, harness.REPO, 'Native provider instructions')
    assert actual_context(home, 'native-session', workspace)['state'] == 'fail'


def test_actual_prompt_requires_native_evidence(tmp_path):
    home = tmp_path / 'arm/hermes-home'
    workspace = workspace_for(home)
    assert actual_context(home, 'native-session', workspace)['state'] == 'fail'
    native_prompt(home, workspace, 'Native provider instructions')
    assert actual_context(home, 'native-session', workspace)['state'] == 'pass'
    assert actual_context(home, 'different-session', workspace)['state'] == 'fail'
    assert workspace_for(home) == workspace


def test_concurrent_turns_share_one_workspace_and_remain_auditable_after_shutdown(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from pacbench.providers.provision import stop_arm_model_work

    home = tmp_path / 'arm/hermes-home'
    with ThreadPoolExecutor(max_workers=8) as turns:
        paths = list(turns.map(workspace_for, [home] * 8))
    workspace, = set(paths)
    native_prompt(home, workspace, 'Original native prompt')
    captured = actual_context(home, 'native-session', workspace, capture=True)
    with subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], cwd=workspace) as owned:
        assert stop_arm_model_work(home.parent)['cleanup_complete']
        assert owned.poll() is not None
        records = json.loads((home.parent / 'recall-workspace-cleanup.json').read_text())
        assert [(r['pid'], r['process_stopped']) for r in records] == [(owned.pid, True)]
    assert not workspace.exists()
    assert actual_context(home, 'native-session', workspace, receipt_version=captured['version'],
                          prompt_hash=captured['system_prompt_sha256']) == captured


def test_retained_receipt_does_not_grant_ownership_of_another_workspace(tmp_path):
    from pacbench.providers.provision import stop_arm_model_work

    original, copy = tmp_path / 'original', tmp_path / 'copy'
    workspace = workspace_for(original / 'hermes-home')
    copy.mkdir()
    (copy / 'recall-workspace.json').write_bytes((original / 'recall-workspace.json').read_bytes())
    assert workspace_for(copy / 'hermes-home') == workspace
    try:
        assert stop_arm_model_work(copy)['cleanup_complete']
        assert workspace.exists()
        assert not (copy / 'recall-workspace-cleanup.json').exists()
    finally:
        stop_arm_model_work(original)


def test_replaced_recall_directory_is_never_cleaned(tmp_path):
    from pacbench.providers.provision import stop_arm_model_work

    workspace = workspace_for(tmp_path / 'hermes-home')
    original = workspace.with_suffix('.original')
    workspace.rename(original)
    try:
        workspace.mkdir()
        with subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], cwd=workspace) as unrelated:
            try:
                with pytest.raises(RuntimeError, match='shutdown incomplete'):
                    stop_arm_model_work(tmp_path)
                assert unrelated.poll() is None and workspace.is_dir()
            finally:
                unrelated.terminate()
    finally:
        workspace.rmdir()
        original.rename(workspace)
        stop_arm_model_work(tmp_path)


def test_forced_workspace_cleanup_cannot_be_retried_into_a_clean_write(tmp_path, monkeypatch):
    from functools import partial
    from pacbench import process_cleanup
    from pacbench.providers.provision import UnverifiedShutdown, stop_arm_model_work

    monkeypatch.setattr(process_cleanup, 'cleanup_run_processes',
                        partial(process_cleanup.cleanup_run_processes, grace_s=.1))
    workspace = workspace_for(tmp_path / 'hermes-home')
    worker = 'import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); print("ready", flush=True); signal.pause()'
    with subprocess.Popen([sys.executable, '-c', worker], cwd=workspace, stdout=subprocess.PIPE) as owned:
        try:
            assert owned.stdout.readline() == b'ready\n'
            for _ in range(2):
                with pytest.raises(UnverifiedShutdown):
                    stop_arm_model_work(tmp_path)
                assert not json.loads((tmp_path / 'shutdown-observation.json').read_text())['cleanup_complete']
            assert owned.poll() is not None
        finally:
            owned.kill()


def test_shared_session_can_audit_its_original_native_prompt_revision(tmp_path):
    home = tmp_path / 'arm/hermes-home'; workspace = workspace_for(home)
    native_prompt(home, workspace, 'Initial native provider context')
    initial = actual_context(home, 'native-session', workspace)
    changed = 'Updated native provider context'
    digest = hashlib.sha256(changed.encode()).hexdigest()
    with sqlite3.connect(home / 'state.db') as db:
        db.execute('INSERT INTO system_prompts VALUES (?,?)', (digest, changed))
        db.execute('UPDATE sessions SET system_prompt_hash=?', (digest,))
    assert actual_context(home, 'native-session', workspace,
                          prompt_hash=initial['system_prompt_sha256']) == initial
    assert actual_context(home, 'native-session', workspace)['system_prompt_sha256'] == digest
    assert actual_context(home, 'native-session', workspace, prompt_hash='invented')['state'] == 'fail'


def test_recall_launches_outside_benchmark_without_disabling_memory_hooks(tmp_path):
    home = tmp_path / 'arm/hermes-home'; home.mkdir(parents=True)
    def run(args, **kwargs):
        workspace = Path(kwargs['cwd'])
        assert not workspace.is_relative_to(harness.REPO)
        assert kwargs['env']['TERMINAL_CWD'] == str(workspace)
        assert '--ignore-rules' not in args
        assert args[args.index('-q') + 1] == 'Recall my plan'
        assert kwargs['env']['PACBENCH_NOW'] == '2026-09-11T09:00:00-04:00'
        native_prompt(home, workspace, 'Native provider instructions')
        event = {'type': 'system', 'subtype': 'init', 'session_id': 'native-session'}
        return subprocess.CompletedProcess(args, 0, json.dumps(event), '')
    with patch('pacbench.providers.require_live_trials_ready'), \
         patch('pacbench.hermes_gateway.turn_gateway', return_value=nullcontext({'state': 'mock'})), \
         patch('pacbench.harness.subprocess.run', side_effect=run):
        turn = harness.run_turn('Recall my plan', at='2026-09-11T09:00:00-04:00',
                                home=home, allowlist='mem0_search')
    assert turn.context_isolation['state'] == 'pass'


def test_native_context_discovery_sees_no_benchmark_files(tmp_path):
    python = harness.ISOLATED_BIN.parent / 'python'
    if not python.exists():pytest.skip('Native Hermes unavailable')
    home = tmp_path / 'arm/hermes-home'; home.mkdir(parents=True)
    workspace = workspace_for(home)
    code = ('from agent.prompt_builder import build_context_files_prompt; '
            'import json,sys; print(json.dumps(build_context_files_prompt(cwd=sys.argv[1], '
            'skip_soul=True,home_override=__import__("pathlib").Path(sys.argv[2]))))')
    proc = subprocess.run([str(python), '-c', code, str(workspace), str(home)],
        cwd=harness.ISOLATED_TREE, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == ''


def test_turn_env_discards_inherited_and_explicit_prompt_overrides(tmp_path, monkeypatch):
    for key in ('HERMES_EPHEMERAL_SYSTEM_PROMPT', 'HERMES_ENVIRONMENT_HINT',
                'HERMES_IGNORE_RULES', 'HERMES_DESKTOP_TERMINAL'):
        monkeypatch.setenv(key, 'inherited override')
    env = harness.turn_env('2026-09-11T09:00:00-04:00', tmp_path, '',
                           {'HERMES_EPHEMERAL_SYSTEM_PROMPT': 'explicit override'})
    assert all(key not in env for key in ('HERMES_EPHEMERAL_SYSTEM_PROMPT',
        'HERMES_ENVIRONMENT_HINT', 'HERMES_IGNORE_RULES', 'HERMES_DESKTOP_TERMINAL'))


@pytest.mark.parametrize('protocol',['user-clock-prefix-v1','ephemeral-system-clock-v2','unknown'])
def test_historical_instruction_conditions_cannot_execute_again(tmp_path,protocol, monkeypatch):
    monkeypatch.setattr('pacbench.providers.require_live_trials_ready', lambda: None)
    home=tmp_path/'hermes-home';home.mkdir()
    with patch('pacbench.harness.subprocess.run') as launch:
        with pytest.raises(ValueError,match='New execution requires native-question-v2'):
            harness.run_turn('Recall my plan',at='2026-09-11T09:00:00-04:00',home=home,
                allowlist='mem0_search',extra_env={'PACBENCH_CLOCK_CONTEXT_PROTOCOL':protocol})
    launch.assert_not_called()
def test_private_native_prompt_snapshot_survives_database_gc(tmp_path):
    from pacbench.context_isolation import SNAPSHOT_VERSION
    home = tmp_path / 'arm/hermes-home'; workspace = workspace_for(home)
    native_prompt(home, workspace, 'First native prompt')
    first = actual_context(home, 'native-session', workspace, capture=True)
    assert first['state'] == 'pass' and first['version'] == SNAPSHOT_VERSION
    second = 'Second native prompt'; digest = hashlib.sha256(second.encode()).hexdigest()
    with sqlite3.connect(home / 'state.db') as db:
        db.execute('INSERT INTO system_prompts VALUES (?,?)', (digest, second))
        db.execute('UPDATE sessions SET system_prompt_hash=?', (digest,))
        db.execute('DELETE FROM system_prompts WHERE hash=?', (first['system_prompt_sha256'],))
    assert actual_context(home, 'native-session', workspace,
        prompt_hash=first['system_prompt_sha256'], receipt_version=SNAPSHOT_VERSION) == first
    snapshot = next((home / 'private-system-prompts').rglob('*.json'))
    original = snapshot.read_text()
    data = json.loads(original); data['prompt'] = 'changed'; snapshot.write_text(json.dumps(data))
    assert actual_context(home, 'native-session', workspace,
        prompt_hash=first['system_prompt_sha256'], receipt_version=SNAPSHOT_VERSION)['state'] == 'fail'
    snapshot.write_text(original)
    data = json.loads(original); data['session_id'] = 'another-session'; snapshot.write_text(json.dumps(data))
    assert actual_context(home, 'native-session', workspace,
        prompt_hash=first['system_prompt_sha256'], receipt_version=SNAPSHOT_VERSION)['state'] == 'fail'
    snapshot.unlink()
    assert actual_context(home, 'native-session', workspace,
        prompt_hash=first['system_prompt_sha256'], receipt_version=SNAPSHOT_VERSION)['state'] == 'fail'


def test_private_snapshot_never_overrides_corrupt_database_or_missing_session(tmp_path):
    from pacbench.context_isolation import SNAPSHOT_VERSION
    home = tmp_path / 'arm/hermes-home'; workspace = workspace_for(home)
    native_prompt(home, workspace, 'First native prompt')
    first = actual_context(home, 'native-session', workspace, capture=True)
    digest = first['system_prompt_sha256']
    with sqlite3.connect(home / 'state.db') as db:
        db.execute('UPDATE system_prompts SET prompt=? WHERE hash=?', ('changed', digest))
    assert actual_context(home, 'native-session', workspace, prompt_hash=digest,
                          receipt_version=SNAPSHOT_VERSION)['state'] == 'fail'
    with sqlite3.connect(home / 'state.db') as db:
        db.execute('DELETE FROM sessions')
    assert actual_context(home, 'native-session', workspace, prompt_hash=digest,
                          receipt_version=SNAPSHOT_VERSION)['state'] == 'fail'


def test_bad_temporary_root_is_rejected_before_native_source_work(tmp_path,monkeypatch):
    from pacbench.context_isolation import validate_recall_environment
    (tmp_path/'.git').mkdir()
    (tmp_path/'.git/HEAD').write_text('ref: refs/heads/main\n')
    monkeypatch.setattr('pacbench.context_isolation.tempfile.gettempdir',lambda:str(tmp_path))
    with pytest.raises(RuntimeError,match='before native ingestion'):
        validate_recall_environment()


@pytest.mark.parametrize('kind', ['empty', 'file', 'symlink', 'metadata'])
def test_sandbox_placeholder_does_not_admit_real_git_ancestors(tmp_path, kind):
    from pacbench.context_isolation import outside_project
    marker = tmp_path/'.git'
    if kind == 'file':
        marker.write_text('gitdir: external-worktree')
    elif kind == 'symlink':
        marker.symlink_to(tmp_path/'absent-metadata')
    else:
        marker.mkdir()
        if kind == 'metadata':
            (marker/'HEAD').write_text('ref: refs/heads/main\n')
    child = tmp_path/'empty-recall'
    child.mkdir()
    assert outside_project(child) is (kind == 'empty')
