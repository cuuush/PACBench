import pacbench.providers.provision as provider_setup
from pacbench.usage import provider_model_health, snapshot
import sqlite3


def call(number, *, project='provider', role='memory_provider', status=400, finished='done'):
    return {'id': str(number), 'project': project, 'role': role,
            'http_status': status, 'finished': finished, 'state': 'uncertain',
            'accounted_upper_bound_usd': .1}


def test_repeated_provider_bad_requests_stop_without_releasing_costs():
    health = provider_model_health({'state': 'captured', 'calls': [call(n) for n in range(3)]})
    assert health['state'] == 'stop'
    assert len(health['failed_requests']) == 3
    assert sum(c['accounted_upper_bound_usd'] for c in health['failed_requests']) > .29


def test_fallback_pending_missing_usage_other_roles_and_projects_do_not_stop():
    calls = [call(1), call(2, status=422), call(3, finished=None),
             call(4, status=200), call(5, role='hermes'), call(6, project='other')]
    assert provider_model_health({'state': 'captured', 'calls': calls})['state'] == 'captured'
    assert provider_model_health({'state': 'unavailable'})['state'] == 'unavailable'


def test_repeated_unmetered_successes_stop_only_their_arm_without_claiming_http_failure():
    missing=[call(n,status=200) for n in range(3)]
    health=provider_model_health({'state':'captured','calls':missing})
    assert health['state']=='stop' and not health['failed_requests']
    assert len(health['unmetered_requests'])==3
    assert 'cost-observability blocker' in health['reason']
    assert provider_model_health({'state':'captured','calls':[
        missing[0],missing[1],{**missing[2],'finished':None}]})['state']=='captured'
    assert provider_model_health({'state':'captured','calls':[
        missing[0],missing[1],{**missing[2],'project':'other'}]})['state']=='captured'


def test_snapshot_includes_actual_http_status(tmp_path):
    with sqlite3.connect(tmp_path/'ledger.sqlite3') as db:
        db.execute('CREATE TABLE calls(id,project,model,endpoint,started,finished,state,input_tokens,output_tokens,accounted,reserved,http_status)')
        db.execute("INSERT INTO calls VALUES('bad','provider','spark','responses','t0','t1','uncertain',NULL,NULL,100000000,100000000,400)")
    capture = snapshot({'provider': 'memory_provider'}, tmp_path)
    assert capture['state'] == 'captured'
    assert capture['calls'][0]['http_status'] == 400
    assert capture['calls'][0]['finish_reason'] is None
    assert capture['calls'][0]['reasoning_tokens'] is None
    with sqlite3.connect(tmp_path/'ledger.sqlite3') as db:
        db.execute('ALTER TABLE calls ADD COLUMN finish_reason TEXT')
        db.execute('ALTER TABLE calls ADD COLUMN reasoning_tokens INTEGER')
        db.execute("UPDATE calls SET finish_reason='length',reasoning_tokens=2498")
    updated=snapshot({'provider':'memory_provider'},tmp_path)['calls'][0]
    assert updated['finish_reason']=='length' and updated['reasoning_tokens']==2498
    assert updated['accounted']==capture['calls'][0]['accounted']


def test_cost_stop_invokes_only_the_failed_arms_native_shutdown(tmp_path, monkeypatch):
    from pacbench.workflows import native_run as native_pilot
    from pacbench import process_cleanup
    first, other = tmp_path/'first', tmp_path/'other'
    stopped, cleaned = [], []
    monkeypatch.setattr(provider_setup, '_ARM_SHUTDOWNS', {
        first.resolve(): lambda: stopped.append('first'),
        other.resolve(): lambda: stopped.append('other')})
    monkeypatch.setattr(process_cleanup, 'cleanup_run_processes', lambda root: cleaned.append(root) or [])
    provider_setup.stop_arm_model_work(first)
    provider_setup.stop_arm_model_work(first)
    assert stopped == ['first']
    assert cleaned == [first, first]
    assert other.resolve() in provider_setup._ARM_SHUTDOWNS


def test_inventory_shuts_down_each_owned_backend_before_starting_the_next(tmp_path,monkeypatch):
    import atexit
    import json
    from unittest.mock import Mock
    from pacbench.workflows import native_run as native_pilot
    from pacbench import providers as live_trials
    monkeypatch.setattr(live_trials, 'require_live_trials_ready', lambda: None)
    events=[]
    monkeypatch.setattr(provider_setup,'provision',lambda root,provider,*a,**kw:events.append(('start',provider)) or {})
    monkeypatch.setattr(provider_setup,'probe',lambda *a,**kw:{'available':True,'tools':[]})
    monkeypatch.setattr(provider_setup,'stop_arm_model_work',lambda root:events.append(('stop',root.name)))
    unregister = Mock(wraps=atexit.unregister)
    monkeypatch.setattr(atexit, 'unregister', unregister)
    report=native_pilot.run(None,tmp_path/'matrix',providers=['memcal','honcho'])
    assert report['state']=='inventory'
    assert events==[('start','memcal'),('stop','memcal'),('start','honcho'),('stop','honcho')]
    assert json.loads((tmp_path/'matrix/post-run-process-cleanup.json').read_text()) == []
    unregister.assert_called_once()
    assert unregister.call_args.args[0].args == (tmp_path/'matrix',)
