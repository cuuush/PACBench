"""Single-document native Cognee qualification, not a completed benchmark arm.

The caller supplies the pinned plugin's HttpBackend connected to a verified local
server. No extraction hints, authored facts, fake assistant turn or alternate
transport are introduced. A fresh dataset is required to avoid stale completion.
"""
from __future__ import annotations

import hashlib
import time
import sys
from contextlib import closing, contextmanager
from uuid import uuid4

from pacbench.gateway_client import loopback_url
from .cognee_capture_witness import original_path


class QualificationError(RuntimeError):
    pass


@contextmanager
def native_client(home, endpoint):
    plugin = str(home / 'plugins/cognee')
    sys.path.insert(0, plugin)
    try:
        from cognee_integration_hermes.http_backend import HttpBackend
    finally:
        sys.path.remove(plugin)
    with closing(HttpBackend(agent_session_name=f'pacbench-{uuid4().hex}')) as backend:
        backend.connect(url=endpoint, api_key='', timeout=30)
        yield backend


def dataset_documents(backend, dataset_id, remaining, error=QualificationError):
    documents = {}
    page_size = 1000  # Maximum supported by Cognee's dataset API.
    for offset in range(0, 1_000_001, page_size):
        page = backend.list_dataset_data(dataset_id=dataset_id, timeout=remaining(), limit=page_size, offset=offset)
        if not isinstance(page, list) or len(page) > page_size:
            raise error('Invalid native document page')
        for row in page:
            ident = row.get('id') if isinstance(row, dict) else None
            if not isinstance(ident, str) or not ident or ident in documents:
                raise error('Duplicate or invalid Cognee document ID')
            if row.get('datasetId', dataset_id) != dataset_id:
                raise error('Cognee document belongs to another dataset')
            documents[ident] = row
        if len(page) < page_size:
            return documents
    raise error('Native document listing exceeds bound')


def stored_bytes(backend, dataset_id, row, store, timeout):
    """Read the original named by the live dataset listing, just as Cognee's raw route does."""
    if store is not None and row.get('datasetId') == dataset_id and 'rawDataLocation' in row:
        raw = original_path(store, row['rawDataLocation']).read_bytes()
        # Cognee unseals encrypted files and its Hermes client unwraps JSON string literals.
        if not raw.startswith((b'COGNEEENC\x01', b'"')):
            raw.decode('utf-8')  # The native text client rejects malformed text.
            return raw
    return backend.read_raw_data(dataset_id=dataset_id, data_id=row['id'], timeout=timeout).encode()


def open_dataset(backend, service_url, dataset, text, timeout, poll_interval, clock):
    expected_url = loopback_url(service_url)
    actual_url = loopback_url(str(getattr(backend, 'url', '')))
    if actual_url != expected_url:
        raise QualificationError('Backend URL differs from the declared local service')
    if not dataset.startswith('pacbench_') or len(dataset) > 100:
        raise QualificationError('An isolated pacbench_ dataset is required')
    if not isinstance(text, str) or not text:
        raise QualificationError('Nonempty unmodified source text is required')
    if timeout <= 0 or poll_interval <= 0:
        raise ValueError('Positive deadline and polling interval required')
    deadline = clock() + timeout

    def remaining():
        value = deadline - clock()
        if value <= 0:
            raise QualificationError('Native Cognee qualification deadline elapsed; do not resubmit')
        return value

    backend.ensure_dataset(dataset=dataset, timeout=remaining())
    rows = [row for row in backend.list_datasets(timeout=remaining())
            if row.get('name') == dataset]
    if len(rows) != 1 or not rows[0].get('id'):
        raise QualificationError('Cannot resolve exactly one native dataset')
    return expected_url, rows[0]['id'], remaining


def qualify_document(backend, *, service_url, dataset, text, timeout=300,
                     poll_interval=1, clock=time.monotonic, sleep=time.sleep):
    """Deliver once and witness native extraction and identical stored source.

    Errors are deliberately not retried: a timeout may hide a completed write.
    The backend must implement the official Hermes plugin's MemoryBackend API.
    Locality is verified against the backend's actual URL as well as the caller's
    declared URL; a declaration alone is not proof of transport configuration.
    """
    expected_url, dataset_id, remaining = open_dataset(backend, service_url, dataset, text, timeout, poll_interval, clock)
    existing = backend.list_dataset_data(dataset_id=dataset_id, timeout=remaining(), limit=1, offset=0)
    if existing:
        raise QualificationError('Dataset is not empty; use a fresh isolated qualification scope')
    previous = backend.dataset_pipeline_status(dataset_id=dataset_id,
                                               pipeline='cognify_pipeline', timeout=remaining())
    if previous:
        raise QualificationError('Fresh dataset has prior pipeline state; completion would be ambiguous')
    # This shipped backend uploads UTF-8 bytes as a content-hash-named multipart
    # text file and starts the native cognify pipeline in the background.
    result = backend.remember_permanent(text=text, dataset=dataset,
                                        session_ids=[], timeout=remaining())
    raw = getattr(result, 'raw', {})
    accepted_status = raw.get('status') if isinstance(raw, dict) else None
    if accepted_status not in ('running', 'completed'):
        raise QualificationError('Native write lacks an explicit accepted status; outcome uncertain')
    statuses = []
    while True:
        status = backend.dataset_pipeline_status(dataset_id=dataset_id,
                                                 pipeline='cognify_pipeline', timeout=remaining())
        if not statuses or statuses[-1] != status:
            statuses.append(status)
        # These are Cognee's native dataset pipeline state names, not generic
        # process success or the code-graph pipeline.
        if status == 'DATASET_PROCESSING_ERRORED':
            raise QualificationError('Native Cognee document extraction failed')
        if status == 'DATASET_PROCESSING_COMPLETED':
            break
        sleep(min(poll_interval, remaining()))
    docs = backend.list_dataset_data(dataset_id=dataset_id, timeout=remaining(), limit=2, offset=0)
    if len(docs) != 1 or not docs[0].get('id'):
        raise QualificationError('Single-source dataset has unexpected stored document count')
    data_id = docs[0]['id']
    stored = backend.read_raw_data(dataset_id=dataset_id, data_id=data_id, timeout=remaining())
    if stored != text:
        raise QualificationError('Native stored raw document differs from delivered source')
    return {
        'protocol': 'cognee-native-document-qualification-v1',
        'service': expected_url, 'dataset': dataset, 'dataset_id': dataset_id,
        'data_id': data_id, 'source_sha256': hashlib.sha256(text.encode()).hexdigest(),
        'accepted_status': accepted_status, 'pipeline': 'cognify_pipeline',
        'observed_statuses': statuses, 'stored_source_verified': True,
        'processing_complete': True,
        'fresh_session_recall': 'not-run',
        'provider_qualified': False,
    }


def qualify_incremental_document(backend, *, service_url, dataset, text, prior,
        processing_status, timeout=600, poll_interval=1,
        clock=time.monotonic, sleep=time.sleep,native_captures=(), blocking_upload=None, root=None):
    """Witness this new item's extraction, independent of an older run status.

    `prior` contains only previously verified source IDs and raw-content hashes.
    The per-item completion endpoint is read-only; no pipeline is forced or
    resubmitted. A pre-existing completion for another item cannot pass.
    """
    expected_url, dataset_id, remaining = open_dataset(backend, service_url, dataset, text, timeout, poll_interval, clock)
    before = dataset_documents(backend, dataset_id, remaining)
    store = root.resolve() / 'cognee-data' if root is not None else None
    expected={p['data_id']:p['source_sha256'] for p in [*prior,*native_captures]}
    if len(expected)!=len(prior)+len(native_captures) or expected.keys()!=before.keys():
        raise QualificationError('Dataset differs from verified prior source receipts')
    for identifier,digest in expected.items():
        actual = stored_bytes(backend, dataset_id, before[identifier], store, remaining())
        if hashlib.sha256(actual).hexdigest()!=digest:
            raise QualificationError('Previously delivered native source changed')
    source_hash=hashlib.sha256(text.encode()).hexdigest()
    if source_hash in expected.values():
        raise QualificationError('Duplicate source; uncertain writes must not be resubmitted')
    if blocking_upload is None:
        result=backend.remember_permanent(text=text,dataset=dataset,session_ids=[],timeout=remaining())
        raw=getattr(result,'raw',{})
    else:
        raw=blocking_upload(backend, text, dataset, remaining())
    if not isinstance(raw,dict) or raw.get('status') not in ('running','completed'):
        raise QualificationError('Native write lacks accepted status; outcome uncertain')
    statuses=[];observations=[];data_id=None
    while True:
        status=backend.dataset_pipeline_status(dataset_id=dataset_id,pipeline='cognify_pipeline',timeout=remaining())
        if not statuses or statuses[-1]!=status:statuses.append(status)
        if status=='DATASET_PROCESSING_ERRORED':raise QualificationError('Native incremental extraction failed')
        docs = dataset_documents(backend, dataset_id, remaining).keys()
        if not expected.keys() <= docs or len(docs)>len(expected)+1:
            raise QualificationError('Unexpected native document addition/removal')
        added = docs - expected.keys()
        if added:
            identifier, = added
            if data_id is not None and data_id!=identifier:raise QualificationError('Native write identity changed')
            data_id=identifier
            stored=backend.read_raw_data(dataset_id=dataset_id,data_id=data_id,timeout=remaining())
            if stored!=text:raise QualificationError('Native stored raw document differs from delivered source')
        observed=processing_status(dataset_id=dataset_id,timeout=remaining())
        items=observed.get('items',[])
        ids=[i.get('id') for i in items]
        if (len(ids)!=len(set(ids)) or any(type(i.get('completed')) is not bool for i in items) or
                observed.get('total')!=len(items) or
                observed.get('completed')!=sum(i['completed'] for i in items) or
                observed.get('pending')!=sum(not i['completed'] for i in items)):
            raise QualificationError('Invalid native per-item completion response')
        if not observations or observations[-1]!=observed:observations.append(observed)
        if (data_id and status=='DATASET_PROCESSING_COMPLETED' and
                set(ids)==set(expected)|{data_id} and all(i['completed'] for i in items)):
            break
        if blocking_upload is not None:
            raise QualificationError('Completed native import lacks graph or item completion evidence')
        sleep(min(poll_interval,remaining()))
    return {'protocol':'cognee-native-incremental-document-v2',
        'service':expected_url,'dataset':dataset,'dataset_id':dataset_id,
        'data_id':data_id,'source_sha256':source_hash,'prior_sources':prior,'native_captures':list(native_captures),
        'accepted_status':raw['status'],'pipeline':'cognify_pipeline',
        'observed_statuses':statuses,'item_completion_observations':observations,
        'stored_source_verified':True,'processing_complete':True,
        'fresh_session_recall':'not-run','provider_qualified':False}
