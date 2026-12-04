"""Interrupted imports must not replay good data or overwrite answers."""
import pacbench.providers.provision as provider_setup
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from pacbench.workflows.source_plan import VERSION
from pacbench.workflows.delivery import prepare_sources
from pacbench.evidence_store import save
from pacbench.providers.openviking import ready_prefix
from tests.test_document_ingestion import message


def checkpoint(tmp_path, *, grouped=False):
    rows=[{**message('first'), 'text':'Friday plans\r\nPizza at noon.'},{**message('second',stamp='2026-09-11T18:00:00-04:00'),
          'collected_at':'2026-09-11T23:00:00-04:00'}]
    cutoff = '2026-09-12T10:00:00-04:00'
    schedule=prepare_sources(tmp_path,rows,'America/New_York', question_times=[cutoff] if grouped else None)
    root=tmp_path/'repeat-1/openviking';row=schedule[0]
    meta=json.loads((tmp_path/'sources'/row['id']/'source.json').read_text())
    save(root/row['file'],{'provider':'openviking','ready':True,'state':'ready',
        'source_ids':row['source_ids'],'at':row['at'],'document_sha256':meta['document_sha256'],
        'result':{'result':{'result':{'status':'success','root_uri':'viking://resources/'+row['id'],
                                   'queue_status':{'Semantic':{'errors':[]}}}}}})
    report={'ingestion_schedule':schedule,'ingestion_version':VERSION,'process_timezone':'America/New_York'}
    if grouped:
        save(tmp_path/'resolved-spec.json', {'question_at':cutoff})
        report['source_layout']='checkpoint-documents-v1'
    return rows,root,report


def test_resume_keeps_only_successful_prefix_and_rejects_changed_source(tmp_path):
    rows,root,report=checkpoint(tmp_path)
    assert ready_prefix(tmp_path,report,rows)==[('2026-09-10','viking://resources/2026-09-10')]
    (tmp_path/'sources/2026-09-10/messages.txt').write_text('Changed source')
    with pytest.raises(ValueError,match='source delivery changed'):ready_prefix(tmp_path,report,rows)


def test_resume_accepts_one_verified_document_covering_multiple_days(tmp_path):
    messages, _, report = checkpoint(tmp_path, grouped=True)
    day = '2026-09-11'
    assert ready_prefix(tmp_path, report, messages) == [(day, 'viking://resources/'+day)]
    source = tmp_path/'sources'/day/'messages.txt'
    source.write_bytes(source.read_bytes().replace(b'\r\n', b'\n'))
    with pytest.raises(ValueError, match='source delivery changed'):
        ready_prefix(tmp_path, report, messages)


@pytest.mark.parametrize('damage',['failed-import','gap','native-error','prior-answer','prior-grade'])
def test_resume_rejects_partial_processing_or_prior_evaluation(tmp_path,damage):
    rows,root,report=checkpoint(tmp_path);path=root/report['ingestion_schedule'][0]['file']
    record=json.loads(path.read_text())
    if damage=='failed-import':record['ready']=False;save(path,record)
    if damage=='gap':
        row=report['ingestion_schedule'][1];save(root/row['file'],record);path.unlink()
    if damage=='native-error':
        record['result']['result']['result']['queue_status']['Semantic']['errors']=['failed'];save(path,record)
    if damage=='prior-answer':save(root/'turns/recall/turn.json',{'answer':'Already answered'})
    if damage=='prior-grade':save(root/'evaluation.json',{'checks':[{'verdict':'pass'}]})
    with pytest.raises(ValueError):ready_prefix(tmp_path,report,rows)


@pytest.mark.parametrize('damage', ['missing', 'invalid', 'changed', None])
def test_catalog_resume_verifies_retained_home_before_bootstrap(tmp_path, monkeypatch, damage):
    from pacbench.workflows import native_run as native_pilot
    from pacbench.catalog_plugins import CATALOG, SOURCE_VERSIONS, _expected_source

    monkeypatch.setattr(native_pilot.harness, 'ISOLATED_TREE', tmp_path/'hermes-tree')
    monkeypatch.setattr('pacbench.providers.require_live_trials_ready', lambda: None)
    client_calls = []
    def settings(project):
        client_calls.append(project)
        return 'http://127.0.0.1:8099/p/unit/v1', 'offline-test'
    monkeypatch.setattr(provider_setup, 'client_settings', settings)
    home=tmp_path/'hermes-home'
    plugin=home/'plugins/openviking'
    plugin.mkdir(parents=True)
    (home/'config.yaml').write_text('original config')
    (plugin/'plugin.yaml').write_text(f'name: openviking\nversion: "{SOURCE_VERSIONS["openviking"]}"\n')
    index=plugin.parent/'.install-metadata.json'
    source, sha = CATALOG['openviking']
    if damage == 'invalid':
        index.write_text('{')
    elif damage != 'missing':
        save(index, {'openviking': {'pinned': True, 'source': _expected_source(source),
                                    'revision': sha if damage is None else 'changed'}})
    with patch('pacbench.workflows.native_run.harness.provision_home') as bootstrap, \
         patch('provider_adapters.openviking_local.start', return_value=None) as backend:
        if damage is None:
            env = provider_setup.provision(tmp_path, 'openviking', 'muse-spark-1.3-contributor', resume=True)
            backend.assert_called_once_with(tmp_path, env, 'muse-spark-1.3-contributor',
                                            'http://127.0.0.1:8099/p/unit/v1', 'offline-test')
        else:
            with pytest.raises(ValueError,match='catalog plugin metadata|Retained catalog source differs'):
                provider_setup.provision(tmp_path,'openviking','muse-spark-1.3-contributor',resume=True)
            backend.assert_not_called()
            assert not client_calls
            assert not (tmp_path/'fallback-home').exists()
    bootstrap.assert_not_called()
    assert (home/'config.yaml').read_text()=='original config'


def test_changed_frozen_identity_blocks_resume_before_backend_or_paid_work(tmp_path, monkeypatch):
    monkeypatch.setattr('pacbench.providers.require_live_trials_ready', lambda: None)
    from types import SimpleNamespace
    from pacbench.providers.openviking import resume
    rows,root,report=checkpoint(tmp_path)
    save(tmp_path/'summary.json',{**report,'state':'incomplete','source':'.',
        'question_prompt_protocol':'native-question-v2','clock_context_protocol':'native-question-v2',
        'results':[{'provider':'openviking','repetition':1}],
        'input_hash':'changed','contract_hash':'contract','bundle_hash':'bundle'})
    with patch('pacbench.workflows.native_run.read_prepared',return_value=(rows,
            SimpleNamespace(contract_hash='contract'),{'timezone':'America/New_York'})), \
         patch('pacbench.gateway_client.require_live_cost_boundary') as boundary, \
         patch('pacbench.providers.provision.provision') as backend:
        with pytest.raises(ValueError,match='frozen input identity'):resume(tmp_path)
    boundary.assert_not_called();backend.assert_not_called()


def test_resume_renews_deleted_workspace_only_before_any_native_session(tmp_path):
    import sqlite3
    from pacbench.providers.openviking import renew_empty_workspace
    from pacbench.context_isolation import VERSION
    root=tmp_path/'run';history=root/'resumes/1';history.mkdir(parents=True)
    save(root/'recall-workspace.json',{'version':VERSION,'workspace':str(tmp_path/'deleted')})
    workspace=renew_empty_workspace(root,history)
    assert workspace.is_dir() and list(workspace.iterdir())==[]
    assert json.loads((history/'recall-workspace.json').read_text())['workspace'].endswith('/deleted')
    home=root/'hermes-home';home.mkdir()
    with sqlite3.connect(home/'state.db') as db:
        db.execute('CREATE TABLE sessions (id TEXT)');db.execute("INSERT INTO sessions VALUES ('existing')")
    receipt=(root/'recall-workspace.json').read_bytes()
    with pytest.raises(RuntimeError,match='without ingestion conversations'):
        renew_empty_workspace(root,root/'resumes/2')
    assert (root/'recall-workspace.json').read_bytes()==receipt


@pytest.mark.parametrize('key', ['provenance_version', 'evidence_diagnostic_protocol', 'judge_protocol'])
def test_resume_rejects_unknown_protocol_before_model_access(tmp_path, key, monkeypatch):
    monkeypatch.setattr('pacbench.providers.require_live_trials_ready', lambda: None)
    import json
    from pacbench.providers.openviking import resume
    (tmp_path / 'summary.json').write_text(json.dumps({key: 'unknown-protocol'}))
    with pytest.raises(ValueError, match='Unsupported'):
        resume(tmp_path)


@pytest.mark.parametrize('protocol', [None, 'simulated-now-prefix-v1', 'unknown'])
def test_resume_rejects_changed_question_condition_before_model_access(tmp_path, protocol, monkeypatch):
    monkeypatch.setattr('pacbench.providers.require_live_trials_ready', lambda: None)
    from pacbench.providers.openviking import resume
    summary = {} if protocol is None else {'question_prompt_protocol': protocol}
    save(tmp_path / 'summary.json', summary)
    with patch('pacbench.gateway_client.require_live_cost_boundary') as boundary, \
         patch('pacbench.providers.provision.provision') as backend:
        with pytest.raises(ValueError, match='question prompt protocol'):
            resume(tmp_path)
    boundary.assert_not_called()
    backend.assert_not_called()
