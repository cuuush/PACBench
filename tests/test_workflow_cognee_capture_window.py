from contextlib import closing
from hashlib import sha256
import json
import sqlite3
from types import SimpleNamespace
from uuid import UUID

import pytest

from pacbench.providers.cognee import CogneeWitness


def store_original(root, text, metadata=None):
    db_path = root / 'cognee-system/databases/cognee_db'
    db_path.parent.mkdir(parents=True)
    path = root / 'cognee-data/original'
    path.parent.mkdir()
    path.write_bytes(text.encode())
    identifier = UUID(int=1)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute('CREATE TABLE data (id TEXT, dataset_id TEXT, external_metadata TEXT, raw_data_location TEXT)')
        db.execute('INSERT INTO data VALUES (?,?,?,?)', (identifier.hex, 'native-dataset', json.dumps(metadata or {}), path.as_uri()))
        db.execute('CREATE TABLE datasets (id TEXT, name TEXT)')
        db.execute('INSERT INTO datasets VALUES (?,?)', ('native-dataset', 'wrong'))
    return str(identifier), path


@pytest.mark.parametrize(('indices','accepted'), [([0],True),([1,2],True),([0,1,2],True),([0,2],False)])
def test_verify_exact_contiguous_native_promotion_windows(tmp_path, indices, accepted):
    turns = [
        {'native_session':'hermes_native','prompt':f'Question {i}','answer':f'Answer {i}','qa_id':f'id-{i}'}
        for i in range(3)
    ]
    text = 'Session ID: hermes_native\n\n' + ''.join(
        f"Question: {turns[i]['prompt']}\n\nAnswer: {turns[i]['answer']}\n\n" for i in indices
    )
    ident, _ = store_original(tmp_path, text, {'node_set': ['user_sessions_from_cache']})
    witness = SimpleNamespace(root=tmp_path, turns={'hermes_chat':turns}, sources={}, explicit_captures={})

    if accepted:
        [match] = CogneeWitness.prior_native_captures(witness)
        assert match['data_id'] == ident
        assert match['native_session']=='hermes_native' and match['session_id']=='hermes_chat'
        assert match['qa_ids']==[turns[i]['qa_id'] for i in indices]
    else:
        with pytest.raises(ValueError, match='without attributable native capture'):
            CogneeWitness.prior_native_captures(witness)


def test_explicit_cognee_write_requires_matching_native_tool_and_store(tmp_path):
    witness = CogneeWitness.__new__(CogneeWitness)
    witness.root = tmp_path
    witness.dataset = 'pacbench_fixture'
    witness.known_sources = set()
    witness.sources = {}
    witness.turns = {}
    witness.explicit_captures = {}
    text = 'The user corrected a synthetic note.'
    digest = sha256(text.encode()).hexdigest()
    identifier, path = store_original(tmp_path, text, {})
    database = tmp_path/'cognee-system/databases/cognee_db'
    call = {'name':'cognee_remember','input':{'content':' '+text+' '},'tool_call_id':'call-explicit'}
    result = {'success':True,'tool_call_id':'call-explicit',
              'text':json.dumps({'result':'Content stored in Cognee.','status':'running'})}
    surface = {'session_id':'test-chat','tool_calls':[call],'tool_results':[result]}

    result['tool_call_id'] = 'another-call'
    with pytest.raises(ValueError,match='exact native tool receipt'):
        witness.observe_explicit_captures(surface)
    result['tool_call_id'] = 'call-explicit'
    with pytest.raises(ValueError,match='outside the bound native dataset'):
        witness.observe_explicit_captures(surface)
    with sqlite3.connect(database) as db:
        db.execute('UPDATE datasets SET name=?',(witness.dataset,))
    witness.observe_explicit_captures(surface)
    [capture] = witness.prior_native_captures()
    assert capture=={'data_id':identifier,'source_sha256':digest,'native_capture_kind':'explicit_remember',
                    'session_id':'test-chat','tool_call_id':'call-explicit'}
    path.write_bytes(b'changed after acceptance')
    with pytest.raises(ValueError,match='without attributable native capture'):
        witness.prior_native_captures()


def test_checkpoint_reads_each_original_once_and_rechecks_seal_next_observation(monkeypatch):
    from unittest.mock import Mock
    from provider_adapters import cognee_checkpoint as checkpoint

    prompt = 'test prompt'
    bodies = {'source':prompt, **{f'old-{i}':'old question' for i in range(99)},
              'stale':f'Session ID: native\n\nQuestion: {prompt}\n\nAnswer: old\n\n',
              'foreign':f'Session ID: other\n\nQuestion: {prompt}\n\nAnswer: saved\n\n',
              'substring':'Source containing '+prompt,
              'promotion':f'Session ID: native\n\nQuestion: {prompt}\n\nAnswer: saved\n\n'}
    backend = Mock()
    backend.list_dataset_data.side_effect = lambda offset,limit,**_: [{'id':key} for key in list(bodies)[offset:offset+limit]]
    backend.read_raw_data.side_effect = lambda data_id, **_: bodies[data_id]
    backend.list_datasets.return_value = [{'id': 'dataset-id', 'name': 'ours'}]
    monkeypatch.setattr(checkpoint, 'native_client', lambda *_: closing(backend))
    monkeypatch.setattr(checkpoint, 'pipeline_rows', lambda _:[])
    session = {'name':'cognee','endpoint':'local','dataset':'ours','native_session':'native','close_requested_improve':False}
    drain = {'sessions':[{'session_id':'sid','providers':[session],
                          'sync_dispatches':[{'prompt_sha256':sha256(prompt.encode()).hexdigest()}]}]}
    observation = dict(endpoint='local', dataset='ours', native_root='.', prior_pipeline_ids=[],
                       source_documents={'source':sha256(prompt.encode()).hexdigest()})
    turn = SimpleNamespace(prompt=prompt, answer='saved', session_id='sid')
    result = checkpoint.verify_turn(observation, turn, drain)
    assert result == {'native_promoted_documents':['promotion'], 'source_readback':'unchanged'}
    assert [call.kwargs['data_id'] for call in backend.read_raw_data.call_args_list] == list(bodies)
    del bodies['promotion']
    backend.get_session.return_value = {'qas':[{'qa_id':'earlier','question':prompt,'answer':'old'}]}
    with pytest.raises(checkpoint.GatewayLifecycleError, match='not readable'):
        checkpoint.verify_turn(observation, turn, drain)
    bodies['source'] += 'changed after close'
    with pytest.raises(checkpoint.GatewayLifecycleError, match='sealed source'):
        checkpoint.verify_turn(observation, turn, drain)
    session['dataset'] = 'foreign'
    with pytest.raises(checkpoint.GatewayLifecycleError, match='endpoint or dataset'):
        checkpoint.verify_turn(observation, turn, drain)
    assert backend.close.call_count == 3


@pytest.mark.parametrize('outcome', ['succeeded', 'failed', None])
def test_blocking_import_requires_current_terminal_improve(monkeypatch, outcome):
    from unittest.mock import Mock
    from pacbench.providers import cognee as workflow
    from provider_adapters import cognee_documents

    doc = SimpleNamespace(cutoff='tonight', filename='file.txt', text='released')
    witness = workflow.CogneeWitness(None, None, None, 'local', 'ours', None, [doc], [], None)
    witness.cutoff = doc.cutoff
    witness.prior_native_captures = lambda: []
    old = dict(id='old', pipeline_run_id='old-run', operation_name='improve', ended_at='then', outcome='succeeded')
    new = dict(id='new', pipeline_run_id='new-run', operation_name='improve', ended_at=None, outcome=None)
    end = {**new, 'id':'done','ended_at':'now','outcome':outcome}
    after = Mock(return_value=[old, new, end] if outcome else [old, new])
    qualify = Mock(return_value={'data_id':'doc-id'})
    monkeypatch.setattr(workflow, 'pipeline_rows', lambda _: [old])
    monkeypatch.setattr(cognee_documents, 'pipeline_rows', after)
    monkeypatch.setattr(cognee_documents, 'qualify_incremental_document', qualify)
    if outcome == 'succeeded':
        assert witness.submit(doc)['request']['data_id'] == 'doc-id'
        assert witness.pending[doc.filename]['native_operation_completion'] == [new, end]
    else:
        with pytest.raises(workflow.QualificationError, match='failed|lacks automatic improve'):
            witness.submit(doc)
        assert not witness.pending
    after.assert_called_once_with(witness.root)
    assert qualify.call_args.kwargs['blocking_upload'] is cognee_documents.upload_document


@pytest.mark.parametrize('other_session', [False, True])
def test_duplicate_native_windows_are_ambiguous(tmp_path, other_session):
    row = dict(native_session='native', prompt='same', answer='answer', qa_id='first')
    duplicate = {**row, 'qa_id': 'second'}
    turns = {'first': [row], 'second': [duplicate]} if other_session else {'first': [row, duplicate]}
    store_original(tmp_path, 'Session ID: native\n\nQuestion: same\n\nAnswer: answer\n\n',
                   {'node_set': ['user_sessions_from_cache']})
    witness = SimpleNamespace(root=tmp_path, turns=turns, sources={}, explicit_captures={})
    with pytest.raises(ValueError, match='without attributable native capture'):
        CogneeWitness.prior_native_captures(witness)


def test_a_question_embedded_in_an_answer_is_not_a_promoted_turn(tmp_path):
    turns = [dict(native_session='native', prompt='first', answer='café\n\nQuestion: overlap\n\nAnswer: 文', qa_id='id')]
    store_original(tmp_path, 'Session ID: native\n\nQuestion: overlap\n\nAnswer: 文\n\n',
                   {'node_set': ['user_sessions_from_cache']})
    witness = SimpleNamespace(root=tmp_path, turns={'chat': turns}, sources={}, explicit_captures={})
    with pytest.raises(ValueError, match='without attributable native capture'):
        CogneeWitness.prior_native_captures(witness)


def test_sources_only_need_no_conversation_scan(tmp_path):
    ident, _ = store_original(tmp_path, 'source', {})
    witness = SimpleNamespace(root=tmp_path, turns=None, sources={'release': {'data_id': ident}}, explicit_captures={})
    assert CogneeWitness.prior_native_captures(witness) == []


def test_public_import_verifies_multiturn_original_against_native_order_and_each_turn_file(tmp_path, monkeypatch):
    import sys
    from types import ModuleType
    from provider_adapters.cognee_capture_witness import captures
    plugin = ModuleType('cognee_integration_hermes')
    plugin.memory_credit = SimpleNamespace(strip_credit_lines=lambda value: value)
    plugin.recall_notice = SimpleNamespace(strip_notice=lambda value: value)
    monkeypatch.setitem(sys.modules, plugin.__name__, plugin)
    monkeypatch.setitem(sys.modules, plugin.__name__ + '.provider', SimpleNamespace(_safe_session_component=lambda value: value))
    root = tmp_path
    original = 'Session ID: hermes_chat\n\nQuestion: same\n\nAnswer: earlier\n\nQuestion: same\n\nAnswer: later\n\n'
    ident, path = store_original(root, original, {'node_set': ['user_sessions_from_cache']})
    saved = []
    for name, answer in [('z', 'earlier'), ('a', 'later')]:
        file = root/'turns'/name/'turn.json'
        file.parent.mkdir(parents=True)
        file.write_text(json.dumps(dict(session_id='chat', prompt='same', answer=answer, returncode=0, at='same-clock')))
        saved.append(file)
    # Before the native order can be proven, the two files cannot certify a combined original.
    with pytest.raises(ValueError, match='without attributable'):
        captures(root, [])
    home = root/'hermes-home'
    home.mkdir()
    db = home/'state.db'
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('create table messages(id integer primary key, session_id text, role text, content text)')
        conn.executemany("insert into messages(session_id,role,content) values('chat',?,?)",
                         [('user', 'same'), ('assistant', 'earlier'), ('user', 'same'), ('assistant', 'later')])
    [proof] = captures(root, [], only={ident})
    assert proof['protocol'] == 'cognee-native-observed-turn-window-v1'
    assert [[b['turn_file'], b['turn_sha256']] for b in proof['turns']] == [
        [str(file.relative_to(root)), sha256(file.read_bytes()).hexdigest()] for file in saved]
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("update messages set content='different' where id=4")
    with pytest.raises(ValueError, match='without attributable'):
        captures(root, [])
    path.write_bytes(original.replace('Question: same\n\nAnswer: later\n\n', '').encode())
    [single] = captures(root, [])
    assert single['protocol'] == 'cognee-native-observed-turn-qa-v1' and single['turn_file'] == 'turns/z/turn.json'
