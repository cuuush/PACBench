import io
import json
import signal
import time
from unittest.mock import Mock

import pytest

from pacbench.providers.openviking import native_queue_barrier
from provider_adapters import openviking_local


QUEUES = ('Embedding', 'Semantic', 'SessionCommit')
CANCEL = b'[QueueManager] Drain timeout for SessionCommit, cancelling 1 in-flight task(s)'


def snapshot(names=QUEUES, busy=False):
    rows = [{'queue':name, 'pending':0, 'in_progress':int(busy and name == 'Embedding'), 'errors':0}
            for name in (*names, 'Semantic-Nodes')]
    return {'status':'ok', 'result':{'is_healthy':True, 'has_errors':False, 'status':{'queues':rows}}}


def completed(names=QUEUES):
    return {'status':'ok', 'result':{name:{'error_count':0, 'errors':[]} for name in names}}


@pytest.mark.parametrize(('case', 'events', 'clean'), [
    ('idle', ['observe'], True),
    ('busy', ['observe','wait','observe'], True),
    ('cancelled', ['observe'], False),
    ('worker-timeout', ['observe'], False),
    ('service-error', ['observe'], False),
    ('missing-log', ['observe'], False),
    ('invalid', ['observe'], False),
    ('incomplete-inventory', ['observe'], False),
    ('incomplete-drain', ['observe','wait'], False),
    ('unavailable', ['observe'], False),
    ('operator-stop', [], False),
])
def test_native_drain_and_exit_must_agree(tmp_path, monkeypatch, case, events, clean):
    log = tmp_path / 'openviking-server.log'
    if case != 'missing-log':
        log.write_bytes(CANCEL + b'\n')  # An earlier server used this same log.
    observed = []

    def request(req, timeout):
        if req.get_method() == 'POST':
            assert req.full_url.endswith('/api/v1/system/wait') and json.loads(req.data) == {}
            assert 2 < timeout <= 120
            observed.append('wait')
            result = completed(QUEUES[:-1] if case == 'incomplete-drain' else QUEUES)
        else:
            assert req.full_url.endswith('/api/v1/observer/queue?format=json') and timeout <= 2
            first = not observed
            observed.append('observe')
            if case == 'unavailable':
                raise TimeoutError()
            result = snapshot(QUEUES[:-1] if case == 'incomplete-inventory' else QUEUES,
                              busy=first and case in ('busy','incomplete-drain'))
            if case == 'invalid':
                result = []
        return io.BytesIO(json.dumps(result).encode())

    monkeypatch.setattr(openviking_local.urllib.request, 'urlopen', request)
    stop_file = tmp_path / 'STOP'
    if case == 'operator-stop':
        stop_file.touch()
    process = Mock(pid=42, returncode=128 + signal.SIGTERM)
    process.poll.return_value = None
    warnings = {'cancelled':CANCEL, 'worker-timeout':b'[QueueManager] Worker thread Semantic did not exit in time',
                'service-error':b'OpenVikingService close failed during shutdown: private native details'}

    def terminate():
        observed.append('terminate')
        if case in warnings:
            with log.open('ab') as stream:
                stream.write(warnings[case] + b'\n')

    process.terminate.side_effect = terminate
    receipt = openviking_local.stop_server(process, 'http://127.0.0.1:1', log, healthy=True, stop_file=stop_file)
    assert observed == events + ['terminate']
    assert receipt['native_shutdown_complete'] is clean and receipt['expected_exit'] and not receipt['forced_kill']
    assert bool(receipt['queue_drain']['shutdown_warnings']) == (case in warnings)
    if clean:
        assert receipt['queue_drain']['initial_state'] == ('busy' if case == 'busy' else 'ready')
        assert receipt['queue_drain']['waits'] == events.count('wait')
    assert 'private native details' not in str(receipt)
    process.kill.assert_not_called()


def test_import_preserves_required_native_wait_and_observes_new_work():
    get = Mock(side_effect=[snapshot(busy=True), snapshot()])
    post = Mock(side_effect=[completed(), completed()])
    result = native_queue_barrier(get, post, deadline=time.monotonic()+10, wait_first=True)
    assert result['state'] == 'ready' and result['waits'] == get.call_count == post.call_count == 2
    assert result['completion'] == completed() and result['observation'] == snapshot()


def test_tree_work_reported_only_by_observer_does_not_spin(monkeypatch):
    active = snapshot()
    active['result']['status']['queues'][-1]['pending'] = 1
    get = Mock(side_effect=[active, snapshot()])
    post = Mock()
    sleep = Mock()
    monkeypatch.setattr('pacbench.providers.openviking.time.sleep', sleep)
    result = native_queue_barrier(get, post, deadline=time.monotonic()+10)
    assert result['state'] == 'ready' and result['initial_state'] == 'busy'
    post.assert_not_called()
    sleep.assert_called_once_with(.25)
