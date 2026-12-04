"""Single-source native Cognee extraction; never synthesize ingestion turns."""
from __future__ import annotations

import json
import hashlib
from pathlib import Path
import sys
import time
from .cognee_completion import pipeline_rows, completed, require_idle

from provider_adapters.cognee_local import qualify_incremental_document,QualificationError
from provider_adapters.reme_memos_documents import document


def upload_document(backend, text, dataset, timeout):
    """Use Cognee's blocking document API so a failed graph build reaches the caller."""
    from cognee_integration_hermes.http_backend import _multipart_body
    content = text.encode('utf-8')
    name = 'memory-' + hashlib.sha256(content).hexdigest()[:32] + '.txt'
    form = _multipart_body({'datasetName': dataset, 'run_in_background': 'false'}, {'data': (name, content)})
    result = backend._request('POST', '/api/v1/remember', timeout=timeout, multipart=form)
    if (not isinstance(result, dict) or result.get('status') != 'completed' or result.get('error')
            or result.get('improve_error') or result.get('improve_skipped') or result.get('after_run_error')):
        raise QualificationError('Native blocking document import did not finish successfully')
    return result


def import_completed_document(backend, root, endpoint, dataset, text, prior, captures, before):
    from uuid import UUID

    def processing_status(*, dataset_id, timeout):
        path = f'/api/v1/datasets/{UUID(dataset_id)}/processing-status?pipeline=cognify_pipeline'
        return backend._request('GET', path, timeout=timeout)

    prior_ids = {r['id'] for r in before}
    result = qualify_incremental_document(backend, service_url=endpoint, dataset=dataset,
        text=text, prior=prior, processing_status=processing_status, timeout=1800,
        native_captures=captures, blocking_upload=upload_document)
    rows = pipeline_rows(root)
    if not completed(rows, prior_ids):
        raise QualificationError('Completed native import lacks automatic improve evidence')
    return result, [r for r in rows if r['id'] not in prior_ids]


def ingest(source, root):
    root = Path(root).resolve()
    config = json.loads((root / 'cognee-document-config.json').read_text())
    text, manifest, digest = document(Path(source))
    # Import exactly the installed native directory plugin used by Hermes.
    sys.path.insert(0, str(root / 'hermes-home/plugins/cognee'))
    from cognee_integration_hermes.http_backend import HttpBackend
    backend = HttpBackend()
    backend.connect(url=config['service_url'], api_key='', timeout=30)
    from .cognee_wire_audit import observe
    observe(backend,root,source,text,manifest)
    prior=[]
    for path in sorted((root/'ingestion').glob('*.json')):
        record=json.loads(path.read_text())
        recovery=root/'ingestion-recovery'/path.name
        if recovery.exists():
            overlay=json.loads(recovery.read_text())
            if overlay.get('original_record_sha256')!=hashlib.sha256(path.read_bytes()).hexdigest():
                raise RuntimeError('Recovery evidence does not bind the original failed import')
            record=overlay['verified_record']
        native=record.get('result',{})
        if record.get('ready') is not True or native.get('processing_complete') is not True:
            raise RuntimeError('Prior Cognee ingestion is uncertain; do not continue or resubmit')
        prior.append({'data_id':native['data_id'],'source_sha256':native['source_sha256']})
    idle_deadline=time.monotonic()+120
    while True:
        before=pipeline_rows(root)
        try:require_idle(before);break
        except QualificationError:
            if time.monotonic()>=idle_deadline:raise
            from pacbench.process_cleanup import check_stop
            check_stop()
            time.sleep(.2)
    from .cognee_capture_witness import captures
    result, rows = import_completed_document(backend, root, config['service_url'], config['dataset'],
        text, prior, captures(root, prior), before)
    result['native_operation_completion'] = {'state': 'pass', 'rows': rows}
    return {**result, 'ready': result['processing_complete'],
            'interface': 'Native Cognee /api/v1/remember (blocking document upload)',
            'ingestion_condition': 'native-document-extraction-v1',
            'document_sha256': digest, 'source_ids': manifest['source_ids'],
            'source_at': manifest['at'], 'hermes_ingestion_turns': 0}
