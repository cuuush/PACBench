"""Run-owned Hermes gateways never attach to or stop an unverified owner."""
import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from pacbench import hermes_gateway as gateway


def test_exited_unreaped_child_is_no_longer_live():
    import os
    import subprocess
    import sys

    with subprocess.Popen([sys.executable, '-c', 'pass']) as child:
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
        assert not gateway._live(child.pid)
    assert gateway._live(os.getpid())


def test_live_unknown_gateway_refuses_without_starting_or_signalling(tmp_path):
    (tmp_path / 'gateway.lock').write_text(json.dumps({'pid': 4242}))
    with patch.object(gateway, '_live', return_value=True), \
         patch.object(gateway.subprocess, 'Popen') as launch, \
         patch.object(gateway.os, 'kill') as signal:
        with pytest.raises(gateway.GatewayLifecycleError, match='live process'):
            with gateway.turn_gateway(tmp_path, Path('/python'), {'HERMES_HOME': str(tmp_path), 'HOME': str(tmp_path)}, cwd=tmp_path):
                pass
    launch.assert_not_called()
    signal.assert_not_called()


@pytest.mark.parametrize(('module', 'enrolled', 'cli'), [
    ('hermes_cli.main', '1', True),
    ('hermes_cli.main', '0', False),
    ('pacbench.gateway.observer', '1', False),
])
def test_failed_gateway_start_surfaces_once_in_its_launch_mode(tmp_path, module, enrolled, cli):
    home = tmp_path / 'hermes-home'
    home.mkdir()
    env = {'HOME': str(tmp_path), 'HERMES_HOME': str(home),
           'PACBENCH_CLI_GATEWAY': enrolled, 'HERMES_GATEWAY_MAX_STARTS': '5'}
    proc = Mock(pid=4242, returncode=1)
    proc.poll.return_value = 1
    with patch.object(gateway.subprocess, 'Popen', return_value=proc) as start, \
         patch.object(gateway, '_start_time', return_value=123):
        with pytest.raises(gateway.GatewayLifecycleError, match='exited during startup'):
            with gateway.turn_gateway(home, Path('/python'), env, cwd=tmp_path, runtime_module=module):
                pytest.fail('Failed gateway admitted a turn')
    start.assert_called_once()
    cmd, = start.call_args.args
    assert ('--idle-exit' in cmd) is cli
    assert start.call_args.kwargs['env']['HERMES_GATEWAY_MAX_STARTS'] == ('0' if cli else '5')
    assert env['HERMES_GATEWAY_MAX_STARTS'] == '5'
    receipt, = (tmp_path / 'gateway-lifecycles').glob('*.json')
    record = json.loads(receipt.read_text())
    assert record['returncode'] == 1 and record['stopped'] is False


def test_control_symlink_and_remote_gateway_are_refused(tmp_path):
    (tmp_path / 'gateway.lock').symlink_to(tmp_path / 'elsewhere')
    with pytest.raises(gateway.GatewayLifecycleError, match='symlinks'):
        gateway._assert_clear(tmp_path)
    with pytest.raises(gateway.GatewayLifecycleError, match='private home'):
        with gateway.turn_gateway(tmp_path, Path('/python'),
                                  {'HERMES_HOME': str(tmp_path), 'HERMES_TUI_GATEWAY_URL': 'ws://example'}, cwd=tmp_path):
            pass


def test_stop_checks_identity_before_planned_signal(tmp_path):
    proc = Mock(pid=42)
    proc.poll.return_value = None
    with patch.object(gateway, '_identity', side_effect=gateway.GatewayLifecycleError('foreign')):
        with pytest.raises(gateway.GatewayLifecycleError, match='foreign'):
            gateway._stop(tmp_path, proc, python=Path('/python'), env={}, timeout=0)
    proc.terminate.assert_not_called()
    assert not (tmp_path / '.gateway-planned-stop.json').exists()


def test_stop_uncertain_refuses_new_turn(tmp_path):
    proc = Mock(pid=42)
    proc.poll.return_value = None
    proc.wait.side_effect = gateway.subprocess.TimeoutExpired('gateway', 1)
    with patch.object(gateway, '_identity', return_value={'start_time': 12}):
        with pytest.raises(gateway.GatewayLifecycleError, match='did not stop cleanly'):
            gateway._stop(tmp_path, proc, python=Path('/python'), env={}, timeout=1)
    marker = json.loads((tmp_path / '.gateway-planned-stop.json').read_text())
    assert marker['target_pid'] == 42 and marker['target_start_time'] == 12
    proc.terminate.assert_called_once()
    with pytest.raises(gateway.GatewayLifecycleError, match='remains'):
        gateway._assert_clear(tmp_path)


@pytest.mark.parametrize('ownership_lost',[False,True])
def test_persistent_forced_cleanup_rechecks_identity_and_never_claims_clean(tmp_path,monkeypatch,ownership_lost):
    class Process:
        pid=4242;returncode=None;killed=False
        def poll(self):return self.returncode
        def terminate(self):pass
        def wait(self,timeout):
            if not self.killed:raise gateway.subprocess.TimeoutExpired('synthetic-owned-gateway',timeout)
        def kill(self):self.killed=True;self.returncode=-9
    proc=Process();calls=[]
    def identity(home,pid):
        calls.append(pid)
        if ownership_lost and len(calls)>=4:raise gateway.GatewayLifecycleError('identity changed')
        return {'start_time':123}
    def launch(*a,**kw):(tmp_path/'gateway.pid').write_text('{}');return proc
    monkeypatch.setattr(gateway.subprocess,'Popen',launch)
    monkeypatch.setattr(gateway,'_assert_clear',lambda *a:None)
    monkeypatch.setattr(gateway,'_identity',identity)
    monkeypatch.setattr(gateway,'_start_time',lambda pid:123)
    monkeypatch.setattr(gateway,'_published_ready',lambda *a:True)
    monkeypatch.setattr(gateway,'_control_ready',lambda *a,**kw:True)
    witness=None
    with pytest.raises(gateway.GatewayLifecycleError):
        with gateway.turn_gateway(tmp_path,Path('/offline-python'),{'HERMES_HOME':str(tmp_path),'HOME':str(tmp_path)},
            cwd=tmp_path,shutdown_timeout=0,runtime_module='pacbench.gateway.observer') as witness:pass
    assert proc.killed is (not ownership_lost)
    assert witness['stopped'] is False
    assert witness.get('forced_stopped',False) is (not ownership_lost)
    assert (tmp_path/'.gateway-planned-stop.json').exists()  # evidence retained


def test_simulated_process_clock_refuses_unverified_planned_stop(tmp_path):
    env = {'HERMES_HOME': str(tmp_path), 'HOME': str(tmp_path), 'LD_PRELOAD': '/clock.so'}
    with patch.object(gateway.subprocess, 'Popen') as launch:
        with pytest.raises(gateway.GatewayLifecycleError, match='process clock'):
            with gateway.turn_gateway(tmp_path, Path('/python'), env, cwd=tmp_path):
                pass
    launch.assert_not_called()


def test_timed_out_turn_still_exits_gateway_context(tmp_path, monkeypatch):
    import subprocess
    from contextlib import contextmanager
    from pacbench import harness

    events = []
    @contextmanager
    def owned(*args, **kwargs):
        witness = {'stopped': False}
        try:
            yield witness
        finally:
            witness['stopped'] = True
            events.append('stopped')
    monkeypatch.setattr('pacbench.providers.require_live_trials_ready', lambda: None)
    monkeypatch.setattr('pacbench.hermes_gateway.turn_gateway', owned)
    monkeypatch.setattr(harness, '_check_paths', lambda home: None)
    monkeypatch.setattr('pacbench.context_isolation.workspace_for', lambda home: tmp_path)
    monkeypatch.setattr('pacbench.context_isolation.actual_context', lambda *a, **kw: {'state': 'pass'})
    monkeypatch.setattr(harness, 'provider_trace_snapshot', lambda env: {})
    monkeypatch.setattr(harness, 'capture_provider_traces', lambda *a: None)
    monkeypatch.setattr(harness, 'enforce_provider_tools', lambda *a: None)
    monkeypatch.setattr(harness, '_recover_tool_results', lambda *a: None)
    monkeypatch.setattr(harness.subprocess, 'run', Mock(side_effect=subprocess.TimeoutExpired('hermes', 1)))
    result = harness.run_turn('q', at='2026-09-09T09:00:00-04:00', home=tmp_path, allowlist='')
    assert events == ['stopped'] and result.hermes_gateway['stopped']
    assert result.returncode == -1


def test_answer_receipt_precedes_cleanup_without_skipping_native_capture(tmp_path,monkeypatch):
    import subprocess
    from contextlib import contextmanager
    from datetime import datetime,timezone
    from pacbench import harness
    observed=[]
    @contextmanager
    def owned(*args,**kwargs):
        witness={'real_started_at':datetime.now(timezone.utc).isoformat(),'stopped':False}
        try:yield witness
        finally:
            assert witness.get('real_cli_result_received_at')
            observed.append('native-write-drain')
            witness.update(stopped=True,real_finished_at=datetime.now(timezone.utc).isoformat())
    monkeypatch.setattr('pacbench.providers.require_live_trials_ready',lambda:None)
    monkeypatch.setattr('pacbench.hermes_gateway.turn_gateway',owned)
    monkeypatch.setattr(harness,'_check_paths',lambda home:None)
    monkeypatch.setattr('pacbench.context_isolation.workspace_for',lambda home:tmp_path)
    monkeypatch.setattr('pacbench.context_isolation.actual_context',lambda *a,**kw:{'state':'pass'})
    monkeypatch.setattr(harness,'provider_trace_snapshot',lambda env:{})
    monkeypatch.setattr(harness,'capture_provider_traces',lambda *a:observed.append('captured'))
    monkeypatch.setattr(harness,'enforce_provider_tools',lambda *a:None)
    monkeypatch.setattr(harness,'_recover_tool_results',lambda *a:None)
    parse = Mock(wraps=harness._parse_turn)
    monkeypatch.setattr(harness, '_parse_turn', parse)
    events = [{'type':'tool_call','name':'search','input':{'query':'pizza'}},
              {'type':'result','session_id':'current','text':'Synthetic answer'}]
    monkeypatch.setattr(harness.subprocess,'run',lambda *a,**kw:subprocess.CompletedProcess(
        ['stub'],0,'\n'.join(map(json.dumps,events)),''))
    def preview(turn):
        observed.append('early grade')
        assert not turn.hermes_gateway['stopped']
        turn.tool_calls[0]['input']['query'] = 'changed'
        turn.hermes_gateway.clear()
    result=harness.run_turn('q',at='2026-10-06T09:00:00-04:00',home=tmp_path,allowlist='',on_answer_ready=preview)
    parse.assert_called_once()
    assert observed==['early grade','native-write-drain','captured'] and result.hermes_gateway['stopped']
    assert result.tool_calls[0]['input']=={'query':'pizza'}
    assert result.context_isolation['state']=='pass'
    assert result.lifecycle_timing['post_answer_cleanup_s'] is not None
    assert 'upper bound' in result.lifecycle_timing['answer_ready_evidence']


def test_simulated_clock_is_blocked_before_native_clock_advance(tmp_path, monkeypatch):
    from pacbench import harness
    monkeypatch.setattr('pacbench.providers.require_live_trials_ready', lambda: None)
    monkeypatch.setattr(harness, '_check_paths', lambda home: None)
    home = tmp_path / 'hermes-home'
    (tmp_path / 'provider-clock.json').write_text('{}')
    with patch('provider_adapters.honcho_clock.before_turn') as advance:
        with pytest.raises(gateway.GatewayLifecycleError, match='not verified current protocol'):
            harness.run_turn('q', at='2026-09-09T09:00:00-04:00', home=home, allowlist='')
    advance.assert_not_called()


def test_expired_startup_budget_never_launches_request(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from pacbench import harness

    @contextmanager
    def owned(*args, **kwargs):
        yield {'stopped': True}
    monkeypatch.setattr('pacbench.providers.require_live_trials_ready', lambda: None)
    monkeypatch.setattr('pacbench.hermes_gateway.turn_gateway', owned)
    monkeypatch.setattr('pacbench.context_isolation.workspace_for', lambda home: tmp_path)
    monkeypatch.setattr('pacbench.context_isolation.actual_context', lambda *a, **kw: {'state': 'pass'})
    monkeypatch.setattr(harness, '_check_paths', lambda home: None)
    monkeypatch.setattr(harness, 'provider_trace_snapshot', lambda env: {})
    monkeypatch.setattr(harness, 'capture_provider_traces', lambda *a: None)
    monkeypatch.setattr(harness, 'enforce_provider_tools', lambda *a: None)
    monkeypatch.setattr(harness, '_recover_tool_results', lambda *a: None)
    child = Mock()
    monkeypatch.setattr(harness.subprocess, 'run', child)
    times = iter([0., 11., 11.])
    monkeypatch.setattr(harness.time, 'monotonic', lambda: next(times))
    result = harness.run_turn('q', at='2026-09-09T09:00:00-04:00', home=tmp_path, allowlist='', timeout_s=10)
    child.assert_not_called()
    assert result.returncode == -1


def test_marker_clock_reads_same_verified_offset(tmp_path, monkeypatch):
    import hashlib
    from pacbench import provider_clock
    library = tmp_path / 'libfaketime.so.1'
    library.write_bytes(b'verified-test-library')
    monkeypatch.setattr(provider_clock, 'LIBRARY', library)
    monkeypatch.setattr(provider_clock, 'LIBRARY_SHA256', hashlib.sha256(library.read_bytes()).hexdigest())
    directory = tmp_path / 'provider-clock'; directory.mkdir()
    offset = directory / 'offset'; offset.write_text('+3600')
    home = tmp_path / 'hermes-home'; home.mkdir()
    env = {'LD_PRELOAD': str(library), 'FAKETIME_TIMESTAMP_FILE': str(offset),
           'FAKETIME_DONT_FAKE_MONOTONIC': '1', 'FAKETIME_NO_CACHE': '1'}
    monkeypatch.setattr(gateway.time, 'time', lambda: 100000.)
    run = Mock(return_value=Mock(stdout='103600.0\n'))
    monkeypatch.setattr(gateway.subprocess, 'run', run)
    result = gateway._gateway_marker_time(home, Path('/python'), env)
    assert result.timestamp() == 103600
    assert run.call_args.kwargs['env'] is env
    library.write_bytes(b'tampered')
    with pytest.raises(gateway.GatewayLifecycleError, match='process clock'):
        gateway._gateway_marker_time(home, Path('/python'), env)


def test_control_probe_requires_native_ready_and_same_environment(tmp_path, monkeypatch):
    probe = Mock(return_value=Mock(returncode=1))
    monkeypatch.setattr(gateway.subprocess, 'run', probe)
    env = {'HERMES_HOME': str(tmp_path)}
    assert not gateway._control_ready(tmp_path, 42, Path('/python'), env, timeout=3)
    probe.return_value.returncode = 0
    assert gateway._control_ready(tmp_path, 42, Path('/python'), env, timeout=3)
    assert probe.call_args.kwargs['env'] is env
    assert "p.get('pid')==int(sys.argv[2])" in probe.call_args.args[0][3]


def test_installed_client_validates_native_identity_and_endpoint_without_fork(tmp_path, monkeypatch):
    from pacbench.harness import ISOLATED_BIN
    discovery = pytest.importorskip('hermes_cli.gateway_runtime_discovery')
    runtime = pytest.importorskip('hermes_cli.gateway_runtime')
    python = ISOLATED_BIN.with_name('python')
    monkeypatch.setattr(gateway.sys, 'executable', str(python))
    monkeypatch.setattr(gateway.subprocess, 'run', Mock(side_effect=AssertionError('unexpected child')))
    identify = Mock(return_value={'pid':42})
    endpoint = Mock(return_value=Mock(state='starting'))
    monkeypatch.setattr(discovery, 'query_identify', identify)
    monkeypatch.setattr(runtime, '_endpoint', endpoint)
    assert not gateway._control_ready(tmp_path, 41, python, {}, timeout=.25)
    endpoint.assert_not_called()
    assert not gateway._control_ready(tmp_path, 42, python, {}, timeout=.25)
    endpoint.return_value.state = 'ready'
    assert gateway._control_ready(tmp_path, 42, python, {}, timeout=.25)
    identify.assert_called_with(tmp_path, timeout=.25)
    endpoint.assert_called_with({'pid':42}, tmp_path, control_home=tmp_path)
    identify.side_effect = TimeoutError
    assert not gateway._control_ready(tmp_path, 42, python, {}, timeout=.25)


@pytest.mark.parametrize('clock_in_parent', [False, True])
def test_installed_client_keeps_clocked_control_probe_in_its_child(tmp_path, monkeypatch, clock_in_parent):
    from pacbench.harness import ISOLATED_BIN
    python = ISOLATED_BIN.with_name('python')
    monkeypatch.setattr(gateway.sys, 'executable', str(python))
    probe = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(gateway.subprocess, 'run', probe)
    env = {}
    if clock_in_parent:
        monkeypatch.setenv('FAKETIME_NO_CACHE', '1')
    else:
        env['LD_PRELOAD'] = '/run-owned-clock.so'
    assert gateway._control_ready(tmp_path, 42, python, env, timeout=3)
    assert probe.call_args.kwargs['env'] is env


def test_simulated_clock_preflight_accepts_only_verified_v4(tmp_path):
    from provider_adapters import honcho_clock
    from pacbench.provider_clock import LEGACY_LIBRARY_SHA256, LIBRARY
    if not LIBRARY.exists():
        pytest.skip('Install pinned v4 clock runtime')
    honcho_clock.create(tmp_path, '2026-09-09T09:00:00-04:00')
    gateway.require_simulated_clock_ready(tmp_path)
    path = tmp_path / 'provider-clock.json'
    config = json.loads(path.read_text())
    config.update(version='honcho-wall-clock-v3', library_sha256=LEGACY_LIBRARY_SHA256)
    path.write_text(json.dumps(config))
    with pytest.raises(gateway.GatewayLifecycleError, match='not verified current protocol'):
        gateway.require_simulated_clock_ready(tmp_path)


def test_long_home_socket_pointer_does_not_mask_running_native_state(tmp_path,monkeypatch):
    monkeypatch.setattr(gateway,'_identity',lambda home,pid:{'start_time':123})
    (tmp_path/'gateway_state.json').write_text(json.dumps({'pid':42,'start_time':123,
        'hermes_home':str(tmp_path),'gateway_state':'running'}))
    (tmp_path/'gateway.sock.path').write_text('/private/native/short/control.sock')
    # _ready is the PID/state precheck; the separate native identify call must
    # authenticate the pointer and listener before turn_gateway yields.
    assert gateway._ready(tmp_path,42)
    with pytest.raises(gateway.GatewayLifecycleError,match='remains'):
        gateway._assert_clear(tmp_path)
