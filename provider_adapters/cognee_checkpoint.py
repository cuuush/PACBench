"""Verify native Cognee observation credentials and turn persistence."""
import hashlib
from pathlib import Path
import time

from pacbench.judging.retained_scope import read_canary_binding as read
from pacbench.gateway_reuse import atomic
from pacbench.hermes_gateway import GatewayLifecycleError
from .cognee_capture_witness import CaptureHistory
from .cognee_completion import completed, pipeline_rows, require_idle
from .cognee_local import dataset_documents, native_client, stored_bytes


def verified_promotions(backend, dataset_id, sealed, native_session, history, root):
    # A close can promote a suffix ending in this exact turn.
    header = f'Session ID: {native_session}\n\n'.encode()
    transcript = None
    documents = dataset_documents(backend, dataset_id, lambda: 75, error=GatewayLifecycleError)
    if not sealed.keys() <= documents.keys():
        raise GatewayLifecycleError('Cognee checkpoint missing a sealed source')
    store = root.resolve() / 'cognee-data'
    captured = []
    for ident, row in documents.items():
        raw = stored_bytes(backend, dataset_id, row, store, 75)
        if ident in sealed:
            if hashlib.sha256(raw).hexdigest() != sealed[ident]:
                raise GatewayLifecycleError('Cognee observation write changed a sealed source document')
        elif raw.startswith(header):
            if transcript is None:
                transcript = CaptureHistory(history)
            if next(transcript.windows(raw[len(header):], suffix=True), None) is not None:
                captured.append(ident)
    if len(captured) > 1:
        raise GatewayLifecycleError('Cognee checkpoint promotion is ambiguous')
    return captured


def bind_profile(home, observation, endpoint):
    # Use the credential with which this specific restored native endpoint has
    # already answered authenticated reads. Keep it out of turn/export receipts.
    auth = observation['native_auth']
    expected = Path(observation['native_root']) / 'native-auth.private.json'
    if Path(auth['path']) != expected or expected.stat().st_mode & 0o077:
        raise GatewayLifecycleError('Cognee local observation credential is not private')
    data = read(auth)
    if data['endpoint'] != endpoint or not isinstance(data['api_key'], str) or not data['api_key'].strip():
        raise GatewayLifecycleError('Cognee credential does not bind this native endpoint')
    atomic(home / 'cognee.json', {'service_url': endpoint, 'dataset': observation['dataset'],
                                  'transport': 'http', 'embedded': False, 'recall_mode': 'pinned',
                                  'api_key': data['api_key']})


def verify_turn(observation, turn, drain):
    root = Path(observation['native_root'])
    prompt_sha256 = hashlib.sha256(turn.prompt.encode()).hexdigest()
    sessions = [p for s in drain['sessions'] if s['session_id'] == turn.session_id
                and any(dispatch['prompt_sha256'] == prompt_sha256 for dispatch in s.get('sync_dispatches', []))
                for p in s['providers'] if p['name'] == 'cognee']
    matches = [p for p in sessions if p['endpoint'] == observation['endpoint'] and p['dataset'] == observation['dataset']]
    if len(matches) != 1:
        raise GatewayLifecycleError('Cognee native observation endpoint or dataset differs')
    session = matches[0]
    deadline = time.monotonic() + 180
    wants_improve = session.get('close_requested_improve')
    prior_ids = set(observation['prior_pipeline_ids'])
    rows = pipeline_rows(root)
    while wants_improve is not False and not completed(rows, prior_ids):
        if time.monotonic() >= deadline:
            raise GatewayLifecycleError('Cognee native session promotion did not reach completion')
        time.sleep(.5)
        rows = pipeline_rows(root)
    require_idle(rows)
    if any(r.get('outcome') not in {None, 'succeeded'} for r in rows if r['id'] not in prior_ids):
        raise GatewayLifecycleError('Cognee submitted native work did not succeed')
    with native_client(root / 'hermes-home', observation['endpoint']) as backend:
        options = [row['id'] for row in backend.list_datasets(timeout=75) if row['name'] == observation['dataset']]
        if len(options) != 1:
            raise GatewayLifecycleError('Cognee native dataset identity differs')
        dataset_id, = options
        native_session = session.get('native_session')
        if not native_session or not turn.answer:
            raise GatewayLifecycleError('Missing Cognee native session or exact answer')
        history = observation.get('verified_qa_history') or [
            {'prompt':turn.prompt, 'answer':turn.answer, 'native_session':native_session}]
        if (any(row['native_session'] != native_session for row in history)
                or history[-1]['prompt'] != turn.prompt or history[-1]['answer'] != turn.answer):
            raise GatewayLifecycleError('Cognee history differs from the selected native turn')
        if sum(row['prompt'] == turn.prompt for row in history) > 1 and not history[-1].get('qa_id'):
            raise GatewayLifecycleError('Repeated Cognee prompt needs a native QA identity')
        dispatches = [dispatch for row in drain['sessions'] if row['session_id'] == turn.session_id
                      for dispatch in row.get('sync_dispatches', [])
                      if dispatch['prompt_sha256'] == prompt_sha256]
        if len(dispatches) != 1 and not history[-1].get('qa_id'):
            raise GatewayLifecycleError('Ambiguous Cognee dispatch for this prompt')
        captured = verified_promotions(backend, dataset_id, observation['source_documents'], native_session, history, root)
        if captured:
            return {'native_promoted_documents': captured, 'source_readback': 'unchanged'}
        if wants_improve is not False or not session.get('native_session'):
            raise GatewayLifecycleError('Cognee native promoted user question was not readable')
        cache = backend.get_session(session_id=session['native_session'], timeout=20) or {}
        entries = [q['qa_id'] for q in cache.get('qas', []) if q.get('question') == turn.prompt
                   and q.get('answer') == turn.answer and q.get('qa_id')
                   and q['qa_id'] == history[-1].get('qa_id', q['qa_id'])]
        if len(entries) != 1:
            raise GatewayLifecycleError('Cognee close skipped promotion and its native Q&A write was not readable')
        return {'native_session_qa_ids': entries, 'source_readback': 'unchanged',
                'promotion': 'stock close did not request improve'}
