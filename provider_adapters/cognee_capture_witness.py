"""Attribute Cognee's stored originals to exact, independently observed turns."""
import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from itertools import chain
from pathlib import Path
from urllib.parse import unquote, urlparse
from uuid import UUID


def original_path(store, location):
    uri = urlparse(location)
    path = Path(unquote(uri.path) if uri.scheme == 'file' else location)
    if uri.scheme not in ('', 'file') or uri.netloc or not path.is_absolute():
        raise ValueError('Cognee original lacks a local absolute file location')
    path = path.resolve()
    if not path.is_relative_to(store) or not path.is_file():
        raise ValueError('Cognee document original lies outside the run-owned store or is missing')
    return path


def originals(root):
    """Yield the native ID, metadata and private original path without loading every body."""
    root = root.resolve()
    store = root / 'cognee-data'
    db = (root / 'cognee-system/databases/cognee_db').resolve()
    if not store.resolve().is_relative_to(root) or not db.is_relative_to(root):
        raise ValueError('Cognee store lies outside its run')
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as connection:
        rows = connection.execute('SELECT id,external_metadata,raw_data_location FROM data').fetchall()
    seen = set()
    for identifier, metadata, location in rows:
        ident = str(UUID(identifier))
        if ident in seen:
            raise ValueError('Cognee native duplicate document identity')
        seen.add(ident)
        yield ident, json.loads(metadata) if metadata else {}, original_path(store, location)


def qa_entry(prompt, answer):
    return f'Question: {prompt}\n\nAnswer: {answer}\n\n'.encode()


class CaptureHistory:
    """Search the native transcript only at complete, verified Q&A boundaries."""

    def __init__(self, rows):
        self.body = bytearray()
        self.boundaries = {0: 0}
        for i, row in enumerate(rows, 1):
            self.body.extend(qa_entry(row['prompt'], row['answer']))
            self.boundaries[len(self.body)] = i

    def windows(self, body, *, suffix=False):
        if not body or len(body) > len(self.body):
            return
        offset = len(self.body) - len(body) if suffix else 0
        while (start := self.body.find(body, offset)) != -1:
            end = start + len(body)
            if start in self.boundaries and end in self.boundaries:
                yield self.boundaries[start], self.boundaries[end]
            offset = start + 1


def session_index(turns):
    sessions = {}
    for sid, rows in turns:
        native_session, = {row['native_session'] for row in rows}
        sessions.setdefault(f'Session ID: {native_session}'.encode(), []).append((sid, rows, CaptureHistory(rows)))
    return sessions


def matched_turns(raw, sessions):
    header, _, body = raw.partition(b'\n\n')
    matches = ((sid, rows, start, end) for sid, rows, history in sessions.get(header, ())
               for start, end in history.windows(body))
    match = next(matches, None)
    if match is None or next(matches, None) is not None:
        raise ValueError('Cognee prior dataset contains a document without attributable native capture')
    sid, rows, start, end = match
    return sid, rows[start:end]


def captures(root, prior, *, only=None):
    root = Path(root).resolve()
    sources = {str(UUID(p['data_id'])) for p in prior}
    stored = {}
    for ident, meta, path in originals(root):
        if ident in sources or (only is not None and ident not in only):
            continue
        if meta.get('node_set') != ['user_sessions_from_cache']:
            raise ValueError('Unattributed native dataset document; do not ingest another source')
        stored[ident] = path
    if not stored:
        return []
    # An archive can contain executable plugins. Use only the local pinned integration.
    integration = str(Path(__file__).resolve().parents[1] / 'vendor/cognee-integrations/integrations/hermes-agent')
    if integration not in sys.path:
        sys.path.insert(0, integration)
    from cognee_integration_hermes import memory_credit, recall_notice
    from cognee_integration_hermes.provider import _safe_session_component

    def plain(answer):
        return memory_credit.strip_credit_lines(recall_notice.strip_notice(answer))

    observed = {}
    session_names = {}
    turns = (root / 'turns').resolve()
    if not turns.is_relative_to(root.resolve()):
        raise ValueError('Cognee turn files lie outside their run')
    for path in chain(turns.glob('*/turn.json'), turns.glob('*/followups/combined/turn.json')):
        if not path.resolve().is_relative_to(turns):
            raise ValueError('Cognee capture turn file lies outside the run')
        raw = path.read_bytes()
        turn = json.loads(raw)
        sid = turn.get('session_id')
        if turn.get('returncode') or not turn.get('answer') or not sid:
            continue
        session_names[sid] = 'hermes_' + _safe_session_component(sid)
        key = (sid, turn['prompt'], plain(turn['answer']))
        observed.setdefault(key, []).append({'turn_file': str(path.relative_to(root)),
                                             'turn_sha256': hashlib.sha256(raw).hexdigest(), 'session_id': sid})

    # Hermes message IDs establish physical order, including repeated prompts and clock ties.
    by_sid = {}
    db = (root / 'hermes-home/state.db').resolve()
    if not db.is_relative_to(root):
        raise ValueError('Cognee native message history lies outside its run')
    if db.is_file():
        with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as connection:
            for sid, role, content in connection.execute(
                    "SELECT session_id,role,content FROM messages WHERE role IN ('user','assistant') ORDER BY id"):
                if sid not in session_names:
                    continue
                if role == 'user':
                    by_sid.setdefault(sid, []).append(dict(native_session=session_names[sid], prompt=content, answer=None))
                elif content and by_sid.get(sid):
                    by_sid[sid][-1]['answer'] = plain(content)
    indexed = {(sid, row['prompt'], row['answer']) for sid, rows in by_sid.items() for row in rows}
    # Old single-turn receipts need only their exact original and retained turn file.
    singles = ((sid, [dict(native_session=session_names[sid], prompt=q, answer=a)]) for sid, q, a in observed.keys() - indexed)
    sessions = session_index(chain(by_sid.items(), singles))
    proofs = []
    for ident, path in stored.items():
        raw = path.read_bytes()
        sid, rows = matched_turns(raw, sessions)
        files = []
        for row in rows:
            bindings = observed.get((sid, row['prompt'], row['answer']), ())
            if len(bindings) != 1:
                raise ValueError('Cognee promotion lacks a unique verified turn file')
            files.append(bindings[0])
        proof = {'data_id': ident, 'source_sha256': hashlib.sha256(raw).hexdigest()}
        if len(files) == 1:
            proof.update(files[0], protocol='cognee-native-observed-turn-qa-v1')
        else:
            proof.update(session_id=sid, turns=files, protocol='cognee-native-observed-turn-window-v1')
        proofs.append(proof)
    return proofs
