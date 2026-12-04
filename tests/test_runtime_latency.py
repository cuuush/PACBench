from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import threading

import pytest


def test_concurrent_requests_reserve_settle_and_filter_by_project(tmp_path):
    from pacbench.run_budget import Budget
    from pacbench.openrouter_route import MODEL
    budget = Budget(tmp_path / 'ledger.sqlite3', cap='0.0004', context_tokens=100,
                    prompt_per_million='1', completion_per_million='2', max_completion_tokens=50,
                    new_run=True)
    started = threading.Barrier(3)
    release = threading.Event()
    def send(_):
        started.wait(3)
        assert release.wait(3)
        return 200, b'{"usage":{"cost":"0.00002","prompt_tokens":8,"completion_tokens":3}}'
    with ThreadPoolExecutor(2) as pool:
        jobs = [pool.submit(budget.request, p, {'model': MODEL}, send) for p in ('answer', 'judge')]
        try:
            started.wait(3)
            assert budget.health()['accounted_usd'] == 0.0004
            assert {r['project'] for r in budget.snapshot(['judge'])} == {'judge'}
        finally:
            release.set()
        for job in jobs:
            assert job.result()[0] == 200
    assert sum(Decimal(r['accounted']) for r in budget.snapshot()) == Decimal('0.00004')


def test_migrate_json_preserves_uncertain_liability(tmp_path):
    from pacbench.run_budget import Budget, BudgetRefused
    from pacbench.openrouter_route import MODEL
    opts = dict(cap='0.0003', context_tokens=100, prompt_per_million='1', completion_per_million='2',
                max_completion_tokens=50)
    path = tmp_path / 'legacy.json'
    other = Budget(tmp_path / 'old-config.sqlite3', **opts)
    path.write_text(json.dumps({'version': 1, 'config': other.config, 'calls': [
        {'id':'uncertain', 'project':'old', 'accounted':'0.0002', 'reserved':'0.0002',
         'state':'uncertain', 'finished':None, 'http_status':None}]}))
    recovered = Budget(path, **opts)
    with pytest.raises(BudgetRefused):
        recovered.request('new', {'model':MODEL}, lambda _: pytest.fail('spent past cap'))
    assert recovered.snapshot()[0]['accounted'] == '0.0002'


def test_cognee_drains_progress_and_authenticates_exit(tmp_path):
    from provider_adapters.cognee_runtime import stop_server
    path = tmp_path / 'server.log'
    script = """
import os, signal, time
def drain(*args):
    for _ in range(3):
        time.sleep(0.17)
        print('Task completed: write', flush=True)
    print('Application shutdown complete.', flush=True)
    print('Finished server process [%d]' % os.getpid(), flush=True)
    raise SystemExit
signal.signal(signal.SIGTERM, drain)
print('ready', flush=True)
signal.pause()
"""
    with path.open('wb') as log:
        proc = subprocess.Popen([sys.executable, '-c', script], stdout=log, start_new_session=True)
    import time
    try:
        for _ in range(200):
            if path.read_bytes():
                break
            time.sleep(.01)
        proof = stop_server(proc, path, 0, idle_timeout=.35)
        assert proof['native_shutdown_complete'] and not proof['forced_kill']
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_cognee_hung_worker_cannot_reuse_old_clean_markers(tmp_path):
    from provider_adapters.cognee_runtime import stop_server
    path = tmp_path / 'server.log'
    script = "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready',flush=True); signal.pause()"
    with path.open('ab') as log:
        proc = subprocess.Popen([sys.executable, '-c', script], stdout=log, start_new_session=True)
    import time
    try:
        for _ in range(200):
            if path.read_bytes():
                break
            time.sleep(.01)
        with path.open('ab') as stream:
            stream.write(f'Application shutdown complete.\nFinished server process [{proc.pid}]\n'.encode())
        result = stop_server(proc, path, 0, idle_timeout=.05)
        assert result['forced_kill'] and not result['native_shutdown_complete'] and proc.poll() is not None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


@pytest.mark.parametrize('version', ['answer-visible-evidence-v1','answer-visible-evidence-v2'])
def test_index_equals_cited_frozen_evidence(tmp_path, version):
    from unittest.mock import patch
    from pacbench.corpus import evaluation
    from pacbench.corpus.audit import open_prepared
    from pacbench.corpus.evaluation import evidence_for_checks, judge_evidence
    manifest = Path(__file__).resolve().parents[1] / 'datasets/pizza-week/week.json'
    with open_prepared(manifest, destination=tmp_path / 'prep') as p:
        context = p.evaluation_plan['context']
        assert evidence_for_checks(p.root, p.messages, p.resolved, p.evaluations, context, None) is None
        with patch.object(evaluation, 'indexed_judge_evidence', wraps=evaluation.indexed_judge_evidence) as build:
            evidence = evidence_for_checks(p.root, p.messages, p.resolved, p.evaluations, context, version)
            build.assert_not_called()
            with ThreadPoolExecutor(3) as pool:
                actual = list(pool.map(evidence, (r for r, _, _ in p.evaluations)))
            build.assert_called_once()
        for found, (row, contract, _) in zip(actual, p.evaluations, strict=True):
            all_rows = judge_evidence(p.root, p.messages, p.resolved, row, context,
                                      diagnostic_version=version)
            cited = {key for claim in contract.claims for key in claim.evidence}
            assert found == {key: all_rows[key] for key in cited if key in all_rows}


def test_honcho_document_receipt_rejects_missing_or_reordered_chunks():
    from pacbench.providers.honcho import verify_document
    text = 'one\ntwo'
    digest = hashlib.sha256(text.encode()).hexdigest()
    session = 'source-' + digest[:24]
    rows = [dict(id=str(i), content=part, session_id=session, peer_id='user',
                 metadata={'document_sha256':digest, 'collected_at':'day'}) for i, part in enumerate(('one\n','two'))]
    verify_document(rows, text, digest, 'day', session, 'user')
    for wrong in (rows[:1], rows[::-1], rows + rows[:1]):
        with pytest.raises(ValueError):
            verify_document(wrong, text, digest, 'day', session, 'user')


@pytest.mark.parametrize('clocked', [False, True])
def test_independent_grade_overlaps_next_native_turn_and_preserves_history(tmp_path, clocked):
    from tests.test_evaluation import checkpoints, correct_judge
    from pacbench.harness import TurnResult
    from pacbench.workflows.native_run import run_checks
    checks = checkpoints(tmp_path)
    arm = tmp_path / 'arm'
    if clocked:
        arm.mkdir()
        (arm / 'provider-clock.json').write_text('{}')
    grading_first, answered_second = threading.Event(), threading.Event()
    prompts = []
    def answer(prompt, **kwargs):
        assert ('on_answer_ready' in kwargs) == (not clocked)
        if prompt == checks[1][1].question:
            assert grading_first.wait(3)
            answered_second.set()
        return TurnResult(prompt=prompt, at=kwargs['at'], session_id='s', answer=prompt,
                          tool_calls=[], tool_results=[], policy_blocks=0, latency_s=1,
                          returncode=0, stderr_tail='', raw_events=0)
    def judge(prompt):
        prompts.append(prompt)
        if checks[1][1].question not in prompt:
            grading_first.set()
            assert answered_second.wait(3)
        return correct_judge(prompt)
    with ThreadPoolExecutor(3) as pool:
        result = run_checks(checks, 'shared', arm, judge, '', {},
                            question_dir=tmp_path / 'questions', run_turn=answer,
                            judge_pool=pool, concurrent_judge=judge)
    assert result['state'] == 'diagnostic'
    assert len(prompts) == 2 and checks[0][1].question in prompts[1]


def test_clocked_dependency_uses_guarded_judge_before_dispatch(tmp_path):
    from pacbench.workflows.native_run import run_checks
    from tests.test_evaluation import checkpoints, correct_judge
    from tests.test_week import runner_result

    checks = checkpoints(tmp_path)
    checks[1][0]['requires'] = [checks[0][0]['id']]
    arm = tmp_path / 'arm'
    arm.mkdir()
    (arm / 'provider-clock.json').write_text('{}')
    events = []
    def answer(prompt, **kwargs):
        assert 'on_answer_ready' not in kwargs
        events.append('answer')
        return runner_result(prompt, kwargs)
    def guarded(prompt):
        events.append('guarded grade')
        return correct_judge(prompt)
    def independent(prompt):
        events.append('independent grade')
        return correct_judge(prompt)
    with ThreadPoolExecutor(3) as pool:
        result = run_checks(checks, 'isolated', arm, guarded, '', {}, question_dir=tmp_path / 'q',
                            run_turn=answer, judge_pool=pool, concurrent_judge=independent)
    assert result['state'] == 'diagnostic'
    assert events == ['answer', 'guarded grade', 'answer', 'independent grade']


@pytest.mark.parametrize('usable_grade', [True, False])
def test_only_dependent_questions_wait_for_a_prerequisite_grade(tmp_path, usable_grade):
    from pacbench.workflows.native_run import run_checks
    from tests.test_evaluation import checkpoints, correct_judge
    from tests.test_week import runner_result

    first, middle = checkpoints(tmp_path)
    last = ({**middle[0], 'id':'last', 'at':'2026-09-11T09:03:00-04:00', 'requires':[first[0]['id']]},
            middle[1], middle[2])
    middle_answered, grade_returned = threading.Event(), threading.Event()
    admissions = []
    def answer(prompt, **kwargs):
        admissions.append(kwargs['at'])
        if kwargs['at'] == middle[0]['at']:
            middle_answered.set()
        if kwargs['at'] == last[0]['at']:
            assert grade_returned.is_set()
        return runner_result(prompt, kwargs)
    def judge(prompt):
        if first[1].question in prompt:
            assert middle_answered.wait(2), 'An unrelated question was blocked by a later dependency'
            grade_returned.set()
            if not usable_grade:
                raise ValueError('Unusable judgment')
        return correct_judge(prompt)

    with ThreadPoolExecutor(3) as pool:
        report = run_checks([first, middle, last], 'isolated', tmp_path/'arm', judge, '', {},
                            question_dir=tmp_path/'q', run_turn=answer, judge_pool=pool, concurrent_judge=judge)
    assert grade_returned.is_set()
    assert admissions == [first[0]['at'], middle[0]['at']] + ([last[0]['at']] if usable_grade else [])
    assert [c['state'] for c in report['checks']] == (
        ['diagnostic'] * 3 if usable_grade else ['ungraded', 'diagnostic', 'skipped'])


def test_completed_later_grade_frees_its_slot_while_first_is_still_running(tmp_path):
    from pacbench.workflows.native_run import run_checks
    from tests.test_evaluation import checkpoints, correct_judge
    from tests.test_week import runner_result

    checks = checkpoints(tmp_path)
    row, contract, policy = checks[-1]
    for i in (3, 4, 5):
        checks.append(({**row, 'id': f'event-{i}', 'at': f'2026-09-11T09:0{i}:00-04:00'}, contract, policy))
    third_grade, fourth_answer, fifth_answer = (threading.Event() for _ in range(3))
    calls = []
    def answer(prompt, **kwargs):
        calls.append(prompt)
        if len(calls) == 4:
            assert third_grade.wait(3), 'An available judge worker was left idle'
            fourth_answer.set()
        if len(calls) == 5:
            fifth_answer.set()
        return runner_result(prompt, kwargs, answer=f'answer-{len(calls)}')
    def judge(prompt):
        if 'answer-3' in prompt:
            third_grade.set()
            assert fourth_answer.wait(3)
        if 'answer-1' in prompt or 'answer-2' in prompt:
            assert fifth_answer.wait(3), 'A finished later grade should free a slot'
        return correct_judge(prompt)

    with ThreadPoolExecutor(3) as pool:
        report = run_checks(checks, 'isolated', tmp_path/'arm', judge, '', {}, question_dir=tmp_path/'q',
                            run_turn=answer, judge_pool=pool, concurrent_judge=judge)
    assert report['state'] == 'diagnostic'
    assert [c['id'] for c in report['checks']] == [r['id'] for r, _, _ in checks]


def test_live_evaluation_survives_interruption_without_rewriting_prior_turns(tmp_path):
    from pacbench.evidence_store import save
    from pacbench.workflows.evaluation_report import read_evaluation
    from pacbench.workflows.native_run import run_checks
    from tests.test_evaluation import checkpoints, correct_judge
    from tests.test_week import runner_result

    checks = checkpoints(tmp_path)
    root = tmp_path / 'arm'
    path = root / 'evaluation.json'
    headers = []
    def before_check(row, _):
        headers.append(path.read_bytes())
        live = read_evaluation(path)
        assert [item['id'] for item in live['checks']] == [c[0]['id'] for c in checks[:len(headers)]]
        if len(headers) == 2:
            assert live['checks'][0]['state'] == 'diagnostic'
            raise KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        run_checks(checks, 'isolated', root, correct_judge, '', {}, question_dir=tmp_path/'q',
                   before_check=before_check, run_turn=lambda prompt, **kw: runner_result(prompt, kw))
    assert headers[0] == headers[1]
    assert [item['state'] for item in read_evaluation(path)['checks']] == ['diagnostic', 'ungraded']
    with pytest.raises(ValueError, match='complete diagnostic prefix'):
        run_checks(checks, 'isolated', root, correct_judge, '', {}, question_dir=tmp_path/'q', resume_prefix=2)
    save(root/'turns'/checks[1][0]['id']/'status.json', {'id':'wrong'})
    with pytest.raises(ValueError, match='does not match'):
        read_evaluation(path)


def test_openrouter_turn_window_keeps_new_and_late_calls_in_project(tmp_path, monkeypatch):
    from pacbench.openrouter_proxy import make_server
    from pacbench.openrouter_route import MODEL
    from pacbench.run_budget import Budget
    from pacbench.usage import activity_snapshot, provider_model_health, window

    budget = Budget(tmp_path/'calls.sqlite3', cap='1', context_tokens=100,
                    prompt_per_million='1', completion_per_million='2', max_completion_tokens=50)
    server = make_server(0, 'local-test', 'unused', budget)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    monkeypatch.setenv('PACBENCH_TRANSPORT', 'openrouter')
    monkeypatch.setattr('pacbench.gateway_client.client_settings',
                        lambda _: (f'http://127.0.0.1:{server.server_port}/p/test/v1','local-test'))
    accepted, finish = threading.Event(), threading.Event()
    body = {'model':MODEL}
    def completed(_):
        return 200, b'{"usage":{"cost":0.00001,"prompt_tokens":2,"completion_tokens":1}}'
    def background(req):
        accepted.set()
        assert finish.wait(5)
        return completed(req)
    try:
        budget.request('memory', body, completed)
        with ThreadPoolExecutor(1) as pool:
            background_request = pool.submit(budget.request, 'memory', body, background)
            try:
                assert accepted.wait(5)
                roles = {'memory':'memory_provider'}
                before = activity_snapshot(roles)
                older, = before['calls']
                assert older['finished'] is None
                budget.request('different', body, completed)
                budget.request('memory', body, completed)
            finally:
                finish.set()
            background_request.result()
        after = activity_snapshot(roles, before)
        assert len(after['calls']) == 2
        delta = window(before, after)
        later, = delta['model_calls']
        assert later['id'] != older['id']
        assert [r['id'] for r in delta['late_settlements']] == [older['id']]
        assert len(budget.snapshot()) == 4
        for _ in range(3):
            budget.request('memory', body, lambda _: (422, b'{}'))
        problems = activity_snapshot(roles)
        assert len(problems['calls']) == 3
        assert provider_model_health(problems)['state'] == 'stop'
    finally:
        server.shutdown()
        server.server_close()
        worker.join()
