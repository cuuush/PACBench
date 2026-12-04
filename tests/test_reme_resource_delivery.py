import hashlib
import json
from types import SimpleNamespace

from provider_adapters import reme_resource
from provider_adapters.reme_service import record_resource_result

import pytest

from pacbench.source_policy import policy_record
from provider_adapters.reme_resource import ingest


def fixture(tmp_path):
    source, root = tmp_path / "source", tmp_path / "reme"
    source.mkdir()
    root.mkdir()
    workspace = root / "reme-workspace"
    workspace.mkdir()
    receipts = root / "reme-native-resource-results"
    receipts.mkdir()
    text = "[2026-09-10T18:00:00-04:00] Pat\nOriginal unmodified thread.\n"
    digest = hashlib.sha256(text.encode()).hexdigest()
    (source / "messages.txt").write_text(text)
    (source / "source.json").write_text(json.dumps({"document_sha256": digest,
        "source_ids": ["m1"], "at": "2026-09-10T18:00:00-04:00"}))
    (root / "reme-resource-config.json").write_text(json.dumps({"workspace": str(workspace), "receipts": str(receipts), "receipt_notification": "fifo-v1"}))
    relative = f"resource/2026-09-10/source-{digest}.txt"
    return source, root, workspace, receipts, relative, text


def complete(receipts, workspace, relative, *, failure=None):
    note = 'daily/2026-09-10/native-card.md'
    card = workspace / note
    card.parent.mkdir(parents=True, exist_ok=True)
    card.write_text(f"---\nsource_resource: '[[{relative}]]'\n---\nNative generated card.\n")
    other = 'resource/2026-09-10/unrelated.txt'
    results = [{'success': True, 'path': path,
                'metadata': {'path': name, 'source_resource': f'[[{path}]]', 'action': 'added'}}
               for name, path in [(note, relative), ('daily/2026-09-10/other.md', other)]]
    nodes = [{'path': item['metadata']['path'], 'front_matter': {'source_resource': item['metadata']['source_resource']},
              'chunk_ids': ['native-chunk']} for item in results]
    if failure == 'wrong source':
        nodes[0]['front_matter']['source_resource'] = f'[[{other}]]'
    if failure == 'missing chunks':
        nodes[0]['chunk_ids'] = []
    if failure == 'extra node':
        nodes.append(nodes[0])
    response = {'success': failure != 'job failed', 'metadata': {'results': results}}
    record_resource_result(receipts, job_name='auto_resource', response=SimpleNamespace(model_dump=lambda **_: response),
                           kwargs={}, metadata={'index_observation_complete': True, 'observed_index_nodes': nodes})


@pytest.mark.parametrize('failure', [None, 'job failed', 'wrong source', 'missing chunks', 'extra node'])
def test_resource_delivery_requires_native_completion_and_index_witness(tmp_path, monkeypatch, failure):
    source, root, workspace, receipts, relative, text = fixture(tmp_path)
    complete(receipts, workspace, relative)  # A real but pre-existing matching receipt is ineligible.
    publish = reme_resource.publish_resource

    def publish_and_finish(*args):
        assert publish(*args).read_text() == text
        # Deliberately finish before publish_resource returns to the waiter.
        (receipts / 'irrelevant.json').write_text('{}')
        complete(receipts, workspace, relative, failure=failure)

    monkeypatch.setattr(reme_resource, 'publish_resource', publish_and_finish)
    result = ingest(source, root, timeout=1)
    assert result['ready'] is (failure is None)
    assert result['manual_job_invocations'] == 0
    if failure is None:
        assert result['source_readback_exact'] is True
    with pytest.raises(ValueError, match="resubmitted"):
        ingest(source, root)


def test_stale_receipt_does_not_prove_completion_and_timeout_does_not_resubmit(tmp_path):
    source, root, workspace, receipts, relative, _ = fixture(tmp_path)
    complete(receipts, workspace, relative)
    assert ingest(source, root, timeout=.05)['ready'] is False
    with pytest.raises(ValueError, match="resubmitted"):
        ingest(source, root)


def test_wait_detects_stop_before_or_during_submission(tmp_path, monkeypatch):
    from pacbench.process_cleanup import OperatorStop
    source, root, workspace, receipts, relative, _ = fixture(tmp_path)
    marker = tmp_path / 'STOP'
    monkeypatch.setenv('PACBENCH_STOP_FILE', str(marker))
    marker.touch()
    with pytest.raises(OperatorStop):
        ingest(source, root)
    assert not (workspace / relative).exists()
    marker.unlink()
    publish = reme_resource.publish_resource

    def publish_and_stop(*args):
        publish(*args)
        marker.touch()

    monkeypatch.setattr(reme_resource, 'publish_resource', publish_and_stop)
    with pytest.raises(OperatorStop):
        ingest(source, root, timeout=1)
    assert (workspace / relative).exists()


def test_resource_delivery_rejects_changed_frozen_source(tmp_path):
    source, root, workspace, *_ = fixture(tmp_path)
    (source / "messages.txt").write_text("changed")
    with pytest.raises(ValueError, match="frozen manifest"):
        ingest(source, root)
    assert not list(workspace.rglob("*.txt"))


def test_empty_tools_are_only_allowed_for_verified_prefetch_only_provider():
    policy = policy_record("reme", [])
    assert policy["allowed_tools"] == []
    assert policy["native_mode"] == "automatic-prefetch-only"
    for provider in ("mem0", "honcho", "unknown"):
        with pytest.raises(ValueError):
            policy_record(provider, [])

def test_older_service_can_deliver_its_existing_json_only_receipt(tmp_path, monkeypatch):
    source, root, workspace, receipts, relative, _ = fixture(tmp_path)
    config = root / 'reme-resource-config.json'
    config.write_text(json.dumps({'workspace': str(workspace), 'receipts': str(receipts)}))
    publish = reme_resource.publish_resource

    def publish_and_finish(*args):
        publish(*args)
        complete(receipts, workspace, relative)

    monkeypatch.setattr(reme_resource, 'publish_resource', publish_and_finish)
    assert ingest(source, root, timeout=1)['ready']

def test_terminal_job_without_an_item_wakes_the_exact_submitter(tmp_path, monkeypatch):
    source, root, workspace, receipts, relative, _ = fixture(tmp_path)
    publish = reme_resource.publish_resource

    def publish_and_fail(*args):
        path = publish(*args)
        response = SimpleNamespace(model_dump=lambda **_: {'success': False, 'metadata': {}})
        record_resource_result(receipts, job_name='auto_resource', response=response,
                               kwargs={'changes': [{'path': str(path), 'change': 'added'}]}, metadata={})

    monkeypatch.setattr(reme_resource, 'publish_resource', publish_and_fail)
    result = ingest(source, root, timeout=1)
    assert not result['ready'] and result['native_result']['response']['success'] is False
    assert 'without a result' in result['readiness']
    assert not list(receipts.glob('*.fifo'))


def test_snapshot_uses_exact_source_bytes_and_reopened_card(tmp_path, monkeypatch):
    import subprocess
    import sys

    from pacbench.hermes_gateway import GatewayLifecycleError
    from pacbench.providers.reme import PINS, shutdown_log
    from pacbench.workflows.turn_evidence import COLLECTOR_PROTOCOL, verify_collector_snapshot

    source, root, workspace, receipts, _, _ = fixture(tmp_path)
    day = '2026-09-10'
    raw = b"Pat\r\nPizza on Friday.\rSecond line.\n"
    digest = hashlib.sha256(raw).hexdigest()
    inputs = source / 'messages.txt'
    inputs.write_bytes(raw)
    manifest = json.loads((source / 'source.json').read_bytes())
    (source / 'source.json').write_text(json.dumps({**manifest, 'document_sha256': digest}))
    publish = reme_resource.publish_resource

    def publish_and_finish(workspace, relative, text):
        publish(workspace, relative, text)
        complete(receipts, workspace, relative)

    monkeypatch.setattr(reme_resource, 'publish_resource', publish_and_finish)
    result = ingest(source, root, timeout=1)
    assert result['ready']
    receipt = root / 'ingestion.json'
    receipt.write_text(json.dumps({'result': result}))
    with subprocess.Popen([sys.executable, '-c', 'pass']) as child:
        assert child.wait(timeout=5) == 0
    log = root / 'service.log'
    log.write_text(f'INFO:     Application shutdown complete.\nINFO:     Finished server process [{child.pid}]\n')
    shutdown = {'pid': child.pid, 'forced_kill': False, 'returncode': 0, **shutdown_log(log, child.pid, 0)}
    card = {'card_path': result['card_path'], 'source_resource': f"[[{result['resource_path']}]]",
            'chunk_ids': ['native-chunk'], 'keyword_hit_ids': ['native-chunk']}
    closure = {'protocol': COLLECTOR_PROTOCOL, 'provider': 'reme', 'checkpoint_sha256': 'checkpoint',
               'ingested_batch_ids': [day], 'source_only': True, 'pending_work': [], 'pins': {'reme': PINS['reme'][1]},
               'expected_cards': 1, 'native_ingest_worker_pids': [child.pid], 'latest_shutdown': shutdown,
               'native_reopen': {'provider': 'reme', 'llm_inference_requested': False,
                   'memory_mutation_requested': False, 'jobs_started': False, 'cards': [card]}}
    evidence = root / 'reopened.json'
    evidence.write_text(json.dumps(closure))
    proof = {'input_documents': {day: {'path': str(inputs)}}, 'baseline': str(workspace),
             'ingestion_receipts': {day: {'path': str(receipt)}}, 'native_closure': {'evidence': [{'path': str(evidence)}]}}
    schedule = [{'id': day, 'document_sha256': digest, 'source_ids': manifest['source_ids']}]

    def verify():
        verify_collector_snapshot('reme', proof, schedule, [day], {'sha256': 'checkpoint'})

    verify()
    resource = workspace / result['resource_path']
    resource.write_bytes(raw.replace(b'\r\n', b'\n'))
    with pytest.raises(GatewayLifecycleError, match='persisted source/card bytes differ'):
        verify()
    resource.write_bytes(raw)
    card['source_resource'] = '[[unrelated-resource]]'
    evidence.write_text(json.dumps(closure))
    with pytest.raises(GatewayLifecycleError, match='reopened card provenance differs'):
        verify()
