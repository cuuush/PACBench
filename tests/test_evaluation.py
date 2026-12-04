"""Synthetic sequence integrity tests, not memory-provider performance evidence."""
import json
from types import SimpleNamespace

import pytest

def _combined_fixture(model):
    """Adapt legacy per-review mock responses to one combined model call."""
    def call(prompt):
        if prompt.startswith('Independently perform both reviews'):
            claim, question = prompt.split('CLAIM REVIEW:\n',1)[1].split('\n\nQUESTION REVIEW:\n',1)
            if '\n\nSHARED CONTEXT:\n' in question:
                question, context = question.split('\n\nSHARED CONTEXT:\n', 1)
                context = context.replace('Proposed claims / expected facts: ', 'Proposed claims: ')
                claim += '\n' + context
                question += '\n' + context
            return json.dumps({'claim_review':json.loads(model(claim)), 'question_review':json.loads(model(question))})
        return model(prompt)
    return call


from pacbench.corpus.evaluation import resolve_checks
from pacbench.judging.recovery import freeze_policy
from pacbench.harness import TurnResult
from pacbench.native_audit import audit_checks
from pacbench.workflows.native_run import run_checks
from pacbench.corpus.contract import ContractClaim, EvaluationContract, build_contract


@pytest.mark.parametrize('story',['pizza_week','bike_pickup'])
@pytest.mark.parametrize('review_rejects',[False,True])
def test_recheck_normalizes_days_or_weeks_and_requires_fresh_corpus_review(tmp_path,monkeypatch,story,review_rejects):
    from pathlib import Path
    from pacbench.corpus import evaluation
    from pacbench.evidence_store import save
    from pacbench.corpus.prepare import resolve_spec
    from pacbench.corpus.review import VERSION
    source=tmp_path/'source';source.mkdir()
    authored=json.loads(Path('specs',story+'.json').read_text())
    _,_,original=resolve_spec(authored,source,week_start='2026-10-19')
    save(source/'spec.json',authored);save(source/'resolved-spec.json',original)
    save(source/'summary.json',{'bundle_hash':'original-bundle'})
    save(source/'contract.json',{'contract_hash':'original-contract'})
    save(source/'bundle.json',{'source':'unchanged'})
    messages=[{'source_id':'m1','text':'Unchanged verified source'}]
    monkeypatch.setattr('pacbench.workflows.native_run.read_prepared',lambda *a:(messages,None,original))
    seen=[]
    def freeze(resolved,actual,target,model,output,**kwargs):
        assert resolved['scenes']==original['scenes'] and actual==messages
        directory=output/'evaluations/check'
        save(directory/'contract.json',{'contract_hash':'new-contract'})
        save(directory/'followup-plan.json',{})
        return {'plan_hash':'new-plan','checks':[{'id':'check','contract_hash':'new-contract'}]}
    def review(actual,resolved,model,output):
        seen.append(resolved['checks'])
        assert actual==messages
        if review_rejects:raise ValueError('Independent corpus review rejected')
        save(output/'realism-review.json',{'state':'pass','review_version':VERSION})
    monkeypatch.setattr(evaluation,'freeze_evaluations',freeze)
    monkeypatch.setattr('pacbench.corpus.review.review_corpus',review)
    monkeypatch.setattr('pacbench.corpus.audit.audit_prepared',lambda r:{'state':'pass'})
    output=tmp_path/'rechecked'
    spec={k:original[k] for k in ('checks','question_at','evaluation_context')}
    if review_rejects:
        with pytest.raises(ValueError,match='Independent corpus review rejected'):
            evaluation.prepare_existing(source,spec,output,object())
        assert json.loads((output/'summary.json').read_text())['state']=='blocked'
    else:
        result=evaluation.prepare_existing(source,spec,output,object())
        assert result['corpus_review_version']==VERSION
        assert json.loads((output/'bundle.json').read_text())=={'source':'unchanged'}
    assert len(seen)==1


@pytest.mark.parametrize('tamper',['bundle','verifier'])
def test_recheck_resume_rejects_changed_frozen_source_before_any_model_call(tmp_path,monkeypatch,tamper):
    from pathlib import Path
    from pacbench.corpus.evaluation import prepare_existing
    from pacbench.evidence_store import save
    from pacbench.corpus.prepare import resolve_spec
    source=tmp_path/'source';source.mkdir()
    authored=json.loads(Path('specs/bike_pickup.json').read_text())
    _,_,resolved=resolve_spec(authored,source,week_start='2026-10-19')
    for name,value in {'spec':authored,'resolved-spec':resolved,'bundle':{'source':'original'},
                       'contract':{'contract_hash':'original'}}.items():save(source/(name+'.json'),value)
    monkeypatch.setattr('pacbench.workflows.native_run.read_prepared',lambda *a:([],None,resolved))
    output=tmp_path/'resumed';output.mkdir()
    from pacbench.corpus.prepare import normalize_week
    spec={k:resolved[k] for k in ('checks','question_at','evaluation_context')}
    save(output/'spec.json',{**normalize_week(authored,'2026-10-19'),**spec})
    save(output/'resolved-spec.json',resolved)
    save(output/'bundle.json',{'source':'changed' if tamper=='bundle' else 'original'})
    if tamper=='verifier':
        save(source/'scene-verifications/check.json',{'supported':True})
        save(output/'scene-verifications/check.json',{'supported':False})
    save(output/'recheck-provenance.json',{'original_contract_hash':'original'})
    def forbidden(*a,**kw):raise AssertionError('Changed source must not reach a model')
    monkeypatch.setattr('pacbench.corpus.evaluation.freeze_evaluations',forbidden)
    with pytest.raises(ValueError,match='unchanged source and questions|verification evidence changed'):
        prepare_existing(source,spec,output,forbidden,resume=True)


@pytest.mark.parametrize('required', ['first', ['missing'], ['first','first'], ['second'], [None]])
def test_authored_prerequisites_reject_unknown_forward_duplicate_or_invalid_ids(required):
    rows=[{'id':'first','prompt':'Remember this.','expect':'Acknowledge.'},
          {'id':'second','prompt':'What changed?','expect':'The earlier correction.','requires':required}]
    with pytest.raises(ValueError,match='Required turns'):
        resolve_checks({'checks':rows},'2026-10-22T10:00:00-04:00','America/New_York')


@pytest.mark.parametrize('change', ['unchanged', 'source', 'prompt', 'expect', 'at', 'facts', 'corruption', 'authoring_version'])
def test_resume_reuses_only_unchanged_hash_verified_contracts(tmp_path, change):
    from pacbench.corpus.evaluation import freeze_evaluations
    observations = [{'source_id':'m1', 'written_at':'2026-09-10T18:00:00-04:00',
                     'collected_at':'2026-09-10T18:00:00-04:00', 'sender':'Me', 'text':'Breakfast at the cafe.'}]
    check = {'id':'breakfast', 'at':'2026-09-11T09:00:00-04:00',
             'prompt':'What about breakfast?', 'expect':'Breakfast is at the cafe.', 'facts':[]}
    resolved = {'checks':[check], 'evaluation_context':'shared'}
    calls = []
    def model(prompt):
        calls.append(prompt)
        if 'Check this evaluation prompt' in prompt:
            return '{"safe":true,"faithful":true,"elicits_all":true,"reason":"Synthetic review"}'
        if 'Review each proposed claim' in prompt:
            return '{"complete":true,"reviews":[{"id":"fact-1","supported":true,"relevant":true,"unambiguous":true,"reason":"Synthetic review"}]}'
        return '{"claims":[{"id":"fact-1","statement":"Breakfast is at the cafe.","evidence":["m1"]}]}'
    first = freeze_evaluations(resolved, observations, None, _combined_fixture(model), tmp_path)
    assert not first.get('errors') and len(calls)==3
    if change=='source': observations[0]['text']+=' Bring a sweater.'
    elif change in ('prompt','expect'): check[change]+=' Please.'
    elif change=='at': check['at']='2026-09-11T10:00:00-04:00'
    elif change=='facts': check['facts']=['Breakfast is at the cafe.']
    elif change=='corruption':
        path=tmp_path/'evaluations/breakfast/contract.json'
        path.write_text(path.read_text().replace('Breakfast is', 'Lunch is'))
    elif change=='authoring_version':
        from pacbench.evidence_store import binding_digest as digest
        path=tmp_path/'evaluations/breakfast/contract.json'
        old=json.loads(path.read_text());old.pop('contract_hash');old['authoring_version']='old'
        path.write_text(json.dumps({**old,'contract_hash':digest(old)}))
    calls.clear()
    second = freeze_evaluations(resolved, observations, None, _combined_fixture(model), tmp_path, resume=True)
    assert not second.get('errors')
    assert len(calls)==(0 if change=='unchanged' else 3)


def test_frozen_contract_keeps_authored_prerequisites_even_without_conditional_citations(tmp_path):
    from pacbench.corpus.evaluation import freeze_evaluations,load_evaluations
    from pacbench.evidence_store import binding_digest as digest, save
    at='2026-10-22T10:00:00-04:00'
    rows=[{'id':'first','session':'early','prompt':'Remember breakfast is at the cafe.','expect':'Breakfast is at the cafe.'},
          {'id':'later','session':'fresh','prompt':'Where is breakfast?','expect':'Breakfast is at the cafe.','requires':['first']}]
    resolved={**resolve_checks({'checks':rows},at,'America/New_York'),
              'question_at':at,'timezone':'America/New_York'}
    observations=[{'source_id':'m1','written_at':at,'collected_at':at,'sender':'Me','text':'Breakfast is at the cafe.'}]
    def model(prompt):
        if 'Check this evaluation prompt' in prompt:return '{"safe":true,"faithful":true,"elicits_all":true,"reason":"Synthetic review"}'
        if 'Review each proposed claim' in prompt:return '{"complete":true,"reviews":[{"id":"fact-1","supported":true,"relevant":true,"unambiguous":true,"reason":"Synthetic review"}]}'
        return '{"claims":[{"id":"fact-1","statement":"Breakfast is at the cafe.","evidence":["m1"]}]}'
    plan=freeze_evaluations(resolved,observations,None,_combined_fixture(model),tmp_path)
    assert plan['checks'][1]['requires']==['first']
    load_evaluations(tmp_path,observations,resolved)
    plan['checks'][1]['requires']=[]
    plan['plan_hash']=digest({k:v for k,v in plan.items() if k!='plan_hash'})
    save(tmp_path/'evaluation-plan.json',plan)
    with pytest.raises(ValueError,match='dependency mismatch'):load_evaluations(tmp_path,observations,resolved)


def test_english_behavior_uses_exact_citation_aliases_and_reuses_verified_contract(tmp_path):
    from pacbench.corpus.evaluation import freeze_evaluations
    from pacbench.evidence_store import binding_digest as digest, save
    at='2026-10-22T10:00:00-04:00'
    row={'id':'correction','session':'morning','kind':'behavior','at':at,
         'prompt':'Actually, Sunday at 11.','expect':'Acknowledge the correction.','facts':[]}
    resolved={'checks':[row],'evaluation_context':'shared'}
    messages=[{'source_id':'m1','written_at':at,'collected_at':at,'sender':'Me','text':'Pickup is Saturday.'}]
    calls=[]
    def model(prompt):
        calls.append(prompt)
        if 'Turn the English expectation' in prompt:return '{"criteria":["Acknowledge the correction."]}'
        assert 's2 |' in prompt and 'assistant-user:correction |' not in prompt
        return '{"complete":true,"reviews":[{"id":"fact-1","supported":true,"relevant":true,"unambiguous":true,"reason":"Observable acknowledgement.","evidence":["s2"]}]}'
    first=freeze_evaluations(resolved,messages,None,model,tmp_path)
    assert not first.get('errors') and len(calls)==2
    body=json.loads((tmp_path/'evaluations/correction/contract.json').read_text())
    assert body['author_fact_count']==0
    from pacbench.corpus.contract import BEHAVIOR_REVIEW_VERSION
    assert body['behavior_review_version']==BEHAVIOR_REVIEW_VERSION
    assert body['claims'][0]['evidence']==['assistant-user:correction']
    calls.clear()
    assert freeze_evaluations(resolved,messages,None,model,tmp_path,resume=True)==first
    assert calls==[]
    # A corrected behavioral review must not inherit the old scope's approval.
    body.pop('behavior_review_version')
    body['contract_hash']=digest({k:v for k,v in body.items() if k!='contract_hash'})
    save(tmp_path/'evaluations/correction/contract.json',body)
    freeze_evaluations(resolved,messages,None,model,tmp_path,resume=True)
    assert len(calls)==2


def checkpoints(tmp_path):
    result = []
    for i in (1, 2):
        c = EvaluationContract((ContractClaim('fact-1', f'Independent detail {i}.', ('m1',)),),
            f'Tell me about event {i}.', 'input-hash', f'contract-{i}')
        policy = freeze_policy(c, tmp_path / f'policy-{i}.json')
        result.append(({'id': f'event-{i}', 'at': f'2026-09-11T09:0{i}:00-04:00'}, c, policy))
    return result


def correct_judge(prompt):
    claims = json.loads(prompt.split('Claims (hidden from the assistant): ')[-1])
    return json.dumps({'verdicts': [{'id': c['id'], 'verdict': 'correct', 'reason': 'Synthetic harness judgment.'} for c in claims], 'recovery':[{'id':c['id'],'kind':'provided','reason':'Synthetic classification.'} for c in claims]})


@pytest.mark.parametrize('first_reply', ['complete', 'truncated', 'missing_field'])
def test_authored_facts_overlap_and_replay_one_verified_judgment_per_answer(tmp_path, first_reply, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path
    from threading import Event
    from pacbench.evidence_store import read_json, save
    from pacbench.judging.calibration import examples
    from pacbench.judging.facts import AUTHORED_FACT_PROTOCOL, FACT_TOKEN_LIMIT
    from pacbench.model_calls import ModelOutput
    from tests.test_week import runner_result

    cases = examples(json.loads(Path('specs/pizza_week.json').read_bytes()))
    plans = next(c for c in cases if c['question_id'] == 'pizza-final-details' and c['expected'] == ['yes', 'missing'])
    street = next(c for c in cases if c['question_id'] == 'pizza-lunch-street' and c['expected'] == ['yes'])
    checks = []
    for case in (plans, street):
        row = {'id': case['question_id'], 'at': case['at'], 'expect': case['reference'], 'judge_choices': case['choices']}
        claims = tuple(ContractClaim(f'fact-{i}', f, ('m1',)) for i, f in enumerate(case['facts'], 1))
        contract = EvaluationContract(claims, case['question'], 'source', row['id'])
        checks.append((row, contract, freeze_policy(contract, tmp_path / row['id'], scripted=True)))
    grading_plans, answered_street = Event(), Event()
    calls = []
    def native(question, **kw):
        assert 'on_answer_ready' not in kw
        if question == street['question']:
            assert grading_plans.wait(3)
            answered_street.set()
        return runner_result(question, kw, answer=(plans if question == plans['question'] else street)['answer'])
    def judge(prompt, *, response_format, max_tokens):
        payload = json.loads(prompt.split('\n', 1)[1])
        case = plans if payload['user_question'] == plans['question'] else street
        calls.append(case['question_id'])
        assert payload['reply_to_check'] == case['answer'] and max_tokens == FACT_TOKEN_LIMIT
        if case is plans:
            grading_plans.set()
            assert answered_street.wait(3)
        fields = {r['id']: r[label] for r, label in zip(case['choices'], case['expected'], strict=True)}
        if case is plans and first_reply == 'missing_field':
            fields.pop('evening')
        text = json.dumps(fields)
        finish = 'length' if case is plans and first_reply == 'truncated' else 'stop'
        model_file = tmp_path / 'model-calls' / (case['question_id'] + '.json')
        save(model_file, {'status': 'ok', 'text': text, 'request': {'messages': [{'role': 'user', 'content': prompt}],
             'response_format': response_format, 'max_tokens': max_tokens},
             'response': {'choices': [{'finish_reason': finish, 'message': {'content': text}}]}})
        return ModelOutput(text, 'synthetic', {}, str(model_file))
    def evidence(_):
        pytest.fail('Authored answer checks must not assemble the diagnostic evidence prompt')
    monkeypatch.setattr('pacbench.workflows.turn_evidence.extend_history',
                        lambda *_: pytest.fail('A scripted-only session copied prior replies'))
    root = tmp_path / 'repeat-1/memory'
    with ThreadPoolExecutor(3) as pool:
        result = run_checks(checks, 'shared', root, judge, '', {}, question_dir=tmp_path / 'q',
                            run_turn=native, evidence_by_id=evidence, judge_pool=pool, concurrent_judge=judge)
    assert calls == [plans['question_id'], street['question_id']]
    assert [r['verdict'] for r in result['checks']] == ['fail' if first_reply == 'complete' else None, 'pass']
    assert not list(root.glob('turns/*/followups'))
    assert not audit_checks(checks, 'shared', root, evidence_by_id=evidence)
    directory = root / 'turns' / street['question_id']
    assert read_json(directory / 'grade.json')['judge_protocol'] == AUTHORED_FACT_PROTOCOL
    model_path = tmp_path / 'model-calls' / (street['question_id'] + '.json')
    call = read_json(model_path)
    call['request']['response_format'] = {'type': 'json_object'}
    save(model_path, call)
    assert audit_checks(checks, 'shared', root, evidence_by_id=evidence)
    if first_reply == 'complete':
        with pytest.raises(ValueError, match='model receipt'):
            run_checks(checks, 'shared', root, judge, '', {}, question_dir=tmp_path / 'q',
                       run_turn=native, resume_prefix=2)


def test_freezing_choices_keeps_previous_policies_and_clarification_parents(tmp_path):
    from pacbench.corpus.evaluation import freeze_evaluations, load_evaluations

    at = '2026-10-22T10:00:00-04:00'
    statement = 'Breakfast is at the cafe.'
    fact = {'id': 'place', 'fact': statement, 'ask': 'Which place?', 'yes': 'the cafe',
            'wrong': 'another place', 'missing': 'no place given'}
    rows = [{'id': name, 'prompt': 'Where is breakfast?', 'expect': statement, 'facts': [fact]}
            for name in ('parent', 'reply', 'independent')]
    rows[1].update(trigger='clarification', depends_on='parent')
    resolved = {**resolve_checks({'checks': rows}, at, ''), 'question_at': at}
    observations = [{'source_id':'m1', 'written_at':at, 'collected_at':at, 'sender':'Me', 'text':statement}]
    def model(prompt):
        if 'Check this evaluation prompt' in prompt:
            return '{"safe":true,"faithful":true,"elicits_all":true,"reason":"Synthetic review"}'
        if 'Review each proposed claim' in prompt:
            return '{"complete":true,"reviews":[{"id":"fact-1","supported":true,"relevant":true,"unambiguous":true,"reason":"Synthetic review"}]}'
        return json.dumps({'claims': [{'id':'fact-1', 'statement': statement, 'evidence':['m1']}]})
    freeze_evaluations(resolved, observations, None, _combined_fixture(model), tmp_path)
    _, checks = load_evaluations(tmp_path, observations, resolved)
    assert [p['protocol_version'] for _, _, p in checks] == [3, 4, 4]
    from pacbench.workflows.turn_evidence import evaluation_sessions
    assert evaluation_sessions(checks, 'shared')['shared']['history'] == []
    assert evaluation_sessions(checks, 'isolated')['independent']['history'] is None
    saved = tmp_path / 'evaluations/independent/followup-plan.json'
    saved.unlink()
    old = freeze_policy(checks[-1][1], saved)
    freeze_evaluations(resolved, observations, None, _combined_fixture(model), tmp_path, resume=True)
    assert load_evaluations(tmp_path, observations, resolved)[1][-1][2] == old
    resolved['checks'][-1]['judge_choices'][0]['wrong'] = 'the cafe'
    with pytest.raises(ValueError, match='distinct choices'):
        load_evaluations(tmp_path, observations, resolved)


@pytest.mark.parametrize(('tool_blocks', 'expected'), [(0, 'ungraded'), (1, 'failed'), (None, 'failed')])
def test_native_verification_failure_is_distinct_from_a_tool_denial(tmp_path, tool_blocks, expected):
    def runner(prompt, **kw):
        return TurnResult(prompt=prompt, at=kw['at'], answer='', tool_calls=[], tool_results=[],
                          policy_blocks=1, tool_policy_blocks=tool_blocks, latency_s=0, returncode=1,
                          stderr_tail='', raw_events=0, clock_context={'state':'fail'})
    def judge(_):
        pytest.fail('An unverified turn reached the judge')
    result = run_checks(checkpoints(tmp_path)[:1], 'isolated', tmp_path/'arm', judge, '', {},
                        question_dir=tmp_path/'questions', run_turn=runner, budget_snapshot=lambda: {'projects': []})
    check, = result['checks']
    assert check['state'] == expected
    assert check['verdict'] == (None if tool_blocks == 0 else 'fail')
    if tool_blocks == 0:
        assert check['error_type'] == 'native_verification'


@pytest.mark.parametrize('context', ['shared', 'isolated'])
@pytest.mark.parametrize('clock_protocol', ['user-clock-prefix-v1', 'ephemeral-system-clock-v2'])
def test_sequence_continuity_and_source_access_cannot_be_laundered(tmp_path, context, clock_protocol):
    from pacbench.context_isolation import expected_prompt, instruction
    checks, calls = checkpoints(tmp_path), []
    def runner(prompt, **kwargs):
        calls.append(kwargs)
        index = len(calls)
        sid = kwargs['session_id'] or f'session-{index}'
        tool = [{'name': 'memcal_open_source', 'input': {'source': 'E1'}}] if index == 1 else []
        return TurnResult(prompt=expected_prompt(kwargs['at'], prompt, clock_protocol),
            at=kwargs['at'], answer='Synthetic current answer.', tool_calls=tool,
            tool_results=[{'tool': 'memcal_open_source', 'success': True, 'text': '{}'}] if tool else [],
            policy_blocks=0, latency_s=1, returncode=0, stderr_tail='', raw_events=0, session_id=sid,
            session_input_tokens=100 * index if context == 'shared' else 100,
            session_output_tokens=20 * index if context == 'shared' else 20,
            clock_context={'protocol':clock_protocol})
    report = run_checks(checks, context, tmp_path / 'arm', correct_judge, '', {},
        question_dir=tmp_path / 'questions', run_turn=runner, budget_snapshot=lambda: {'projects': []})
    assert report['state'] == 'diagnostic'
    assert calls[0]['session_id'] is None
    assert calls[1]['session_id'] == ('session-1' if context == 'shared' else None)
    assert report['checks'][0]['recovery']['score']['points'] == 0
    assert report['checks'][1]['recovery']['score']['points'] == (0 if context == 'shared' else 1)
    second = json.loads((tmp_path / 'arm/turns/event-2/followups/recovery.json').read_text())
    assert second['initial_metrics']['input_tokens'] == 100
    judgment = json.loads((tmp_path / 'arm/turns/event-2/judgment.json').read_text())
    assert judgment['question'].startswith(instruction(checks[1][0]['at']))
    if context == 'shared':
        assert judgment['conversation'][0]['content'].startswith(instruction(checks[0][0]['at']))
    assert len(judgment['conversation']) == (2 if context == 'shared' else 0)
    assert 'Do not award a fact merely because' in judgment['prompt'] if context == 'shared' else True
    assert audit_checks(checks, context, tmp_path / 'arm', clock_context_protocol=clock_protocol) == []
    with pytest.raises(FileExistsError):
        run_checks(checks, context, tmp_path / 'arm', correct_judge, '', {},
            question_dir=tmp_path / 'questions', run_turn=runner)
    path = tmp_path / 'arm/turns/event-2/judgment.json'
    judgment['conversation'] = [{'role': 'assistant', 'content': 'Invented history'}]
    path.write_text(json.dumps(judgment))
    assert any('judge conversation mismatch' in e for e in audit_checks(checks, context, tmp_path / 'arm', clock_context_protocol=clock_protocol))


def test_supplied_prompt_is_not_rewritten_and_nonelicitable_facts_fail_closed(tmp_path):
    observations = [{'source_id': 'm1', 'written_at': '2026-09-10T18:00:00-04:00',
                     'sender': 'Me', 'text': 'Breakfast at the cafe.'}]
    def generator(_):
        return json.dumps({'claims': [{'id': 'fact-1', 'statement': 'Breakfast is at the cafe.', 'evidence': ['m1']}]})
    def reviewer(prompt):
        if 'Check this evaluation prompt' in prompt:
            return json.dumps({'safe': True, 'faithful': True, 'elicits_all': True, 'reason': 'Synthetic prompt review.'})
        return json.dumps({'complete': True, 'reviews': [{'id': 'fact-1', 'supported': True, 'relevant': True, 'unambiguous': True, 'reason': 'Cited.'}]})
    def forbidden(_):
        raise AssertionError('Supplied prompts must not be authored again')
    c = build_contract(scene='Breakfast', test_intent='Recap breakfast', observations=observations,
        author_facts=('Breakfast is at the cafe.',), generate=generator, verify=_combined_fixture(reviewer),
        question_generate=forbidden, output_path=tmp_path / 'contract.json',
        user_question='Catch me up on breakfast', question_at='2026-09-11T09:00:00-04:00')
    assert c.question == 'Catch me up on breakfast'
    def rejected(prompt):
        return '{"safe":true,"faithful":true,"elicits_all":false,"reason":"Wrong scope"}' if 'Check this evaluation prompt' in prompt else reviewer(prompt)
    with pytest.raises(ValueError, match='fairly elicit'):
        build_contract(scene='Breakfast', test_intent='Breakfast', observations=observations,
            author_facts=('Breakfast is at the cafe.',), generate=generator, verify=_combined_fixture(rejected),
            question_generate=forbidden, output_path=tmp_path / 'rejected.json', user_question='What about dinner?')
    assert not (tmp_path / 'rejected.json').exists()


def test_arbitrary_prompt_fact_schema_rejects_unsafe_ids_and_backwards_clocks():
    spec = {'checks': [{'id': 'two-events', 'prompt': 'Which one comes first?',
                       'facts': ['The gallery visit is before the train ride.']}]}
    resolved = resolve_checks(spec, '2026-09-11T09:00:00-04:00', 'America/New_York')
    assert resolved['checks'][0]['facts'] == spec['checks'][0]['facts']
    spec['checks'][0]['id'] = '../escape'
    with pytest.raises(ValueError, match='safe id'):
        resolve_checks(spec, '2026-09-11T09:00:00-04:00', 'America/New_York')
    spec['checks'][0].update(id='event', at='2026-09-10T09:00:00-04:00')
    with pytest.raises(ValueError, match='time order'):
        resolve_checks(spec, '2026-09-11T09:00:00-04:00', 'America/New_York')


def test_zero_recall_skips_recovery_but_continues_planned_shared_questions(tmp_path):
    checks, turns, judge_calls = checkpoints(tmp_path), [], []
    def runner(prompt, **kwargs):
        turns.append(kwargs)
        return TurnResult(prompt=f"[Simulated now: {kwargs['at']}. Treat this as the current date and time for everything in this turn.]\n\n{prompt}",
            at=kwargs['at'], answer='Synthetic answer.', tool_calls=[], tool_results=[], policy_blocks=0,
            latency_s=1, returncode=0, stderr_tail='', raw_events=0,
            session_id=kwargs['session_id'] or 'evaluation-session',
            session_input_tokens=100 * len(turns), session_output_tokens=20 * len(turns))
    def judge(prompt):
        judge_calls.append(prompt)
        if len(judge_calls) == 1:
            return json.dumps({'verdicts':[{'id':'fact-1','verdict':'missed','reason':'Synthetic zero recall.'}], 'recovery':[{'id':'fact-1','kind':'implicit_omission','reason':'Synthetic omission.'}]})
        assert len(judge_calls) == 2  # no Spark follow-up author/reviewer or recovery judge
        return correct_judge(prompt)
    root = tmp_path / 'arm'
    report = run_checks(checks, 'shared', root, judge, '', {},
        question_dir=tmp_path / 'questions', run_turn=runner, budget_snapshot=lambda: {'projects': []})
    assert report['state'] == 'diagnostic' and len(turns) == len(judge_calls) == 2
    assert turns[1]['session_id'] == 'evaluation-session'
    skipped = json.loads((root / 'turns/event-1/followups/recovery.json').read_text())
    assert skipped['skip_reason'] == 'no_initial_correct_facts' and skipped['attempts'] == []
    assert audit_checks(checks, 'shared', root) == []


def test_evaluation_clock_obeys_eastern_dst_and_rejects_ambiguous_wall_time():
    spec = {'checks': [{'id':'event', 'prompt':'What is the plan?',
        'facts':['The outing is confirmed.'], 'at':'2026-11-01T01:30:00'}]}
    with pytest.raises(ValueError, match='ambiguous local time'):
        resolve_checks(spec, '2026-10-31T09:00:00-04:00', 'America/New_York')
    spec['checks'][0]['at'] = '2026-11-01T01:30:00-05:00'
    assert resolve_checks(spec, '2026-10-31T09:00:00-04:00', 'America/New_York')['checks'][0]['at'] == spec['checks'][0]['at']
    spec['checks'][0]['at'] = '2026-11-02T09:00:00-04:00'
    with pytest.raises(ValueError, match='offset conflicts'):
        resolve_checks(spec, '2026-10-31T09:00:00-04:00', 'America/New_York')


@pytest.mark.parametrize('repair_succeeds',[True,False])
def test_rejected_english_criteria_get_one_independently_reviewed_repair(tmp_path,repair_succeeds):
    observations=[{'source_id':'m1','written_at':'2026-09-10T18:00:00-04:00',
                  'sender':'Me','text':'The outing is cancelled; another day, not picked yet.'}]
    calls=[];reviews=[]
    def generate(prompt):
        calls.append(prompt)
        if len(calls)==2:
            assert 'Revise the rejected draft' in prompt
            assert 'Irrelevant detail' in prompt
        ids=['cancelled'] if len(calls)==2 and repair_succeeds else ['cancelled','incidental']
        return json.dumps({'claims':[{'id':i,'statement':i,'evidence':['m1']} for i in ids]})
    def verify(prompt):
        if 'Check this evaluation prompt' in prompt:
            return json.dumps({'safe':True,'faithful':True,'elicits_all':True,'reason':'Question unchanged.'})
        rows=json.loads(prompt.split('Proposed claims: ',1)[1]);reviews.append(rows)
        return json.dumps({'complete':True,'reviews':[{'id':r['id'],'supported':True,
          'relevant':r['id']!='incidental','unambiguous':True,
          'reason':'Irrelevant detail' if r['id']=='incidental' else 'Supported required outcome'} for r in rows]})
    def run():
        return build_contract(scene='An outing',test_intent='The outing was cancelled.',
            observations=observations,generate=generate,verify=_combined_fixture(verify),
            question_generate=lambda _:pytest.fail('Public question must stay unchanged'),
            user_question='What happened with our outing?',output_path=tmp_path/'contract.json')
    if repair_succeeds:
        result=run();assert [c.id for c in result.claims]==['cancelled']
        assert result.question=='What happened with our outing?'
    else:
        with pytest.raises(ValueError,match='review rejected'):run()
        assert not (tmp_path/'contract.json').exists()
    assert len(calls)==len(reviews)==2


def test_judge_session_fields_follow_execution_context_not_turn_ids():
    from pacbench.corpus.evaluation import contract_evidence
    from pacbench.corpus.contract import _dialogue
    checks=[{'id':'details','session':'same','at':'2026-10-15T10:00:00-04:00','prompt':'What is the plan with Maya?'},
            {'id':'other','session':'same','at':'2026-10-15T10:02:00-04:00','prompt':'Is Rosa’s still the place?'},
            {'id':'fresh','at':'2026-10-15T10:04:00-04:00','prompt':'What about Friday?'}]
    evidence=contract_evidence([],checks,checks[1])
    assert [m['thread'] for m in evidence]==['same','same']
    assert 'channel assistant | thread same' in _dialogue(evidence)
    assert contract_evidence([],checks,checks[2],'isolated')[-1]['thread']=='fresh'
    assert contract_evidence([],checks,checks[2],'shared')[-1]['thread']=='shared'
    legacy=contract_evidence([],checks,checks[2],structured_sessions=False)
    assert all('thread' not in m and 'channel' not in m for m in legacy)
    assert legacy[-1]['text'].startswith('[assistant session shared]')


def test_diagnostic_inputs_use_only_visible_bounded_material():
    from pacbench.workflows.turn_evidence import diagnostic_inputs
    from pacbench.corpus.contract import EvaluationContract, ContractClaim
    turn = TurnResult(prompt='q', at='now', answer='a', tool_calls=[{'name': 'search'}],
        tool_results=[{'text': 'x' * 16001}, {'text': 'unmatched'}], policy_blocks=0,
        latency_s=0, returncode=0, stderr_tail='', raw_events=0, prefetch_context='brief',
        provider_traces=[{'record': {'toolCalls': [{'text': 'late background'}]}}])
    contract = EvaluationContract((ContractClaim('f', 'fact', ('source', 'missing')),), 'q', 'h', 'c')
    data = diagnostic_inputs(turn, contract, {'source': 'source text', 'unrelated': 'private'})
    assert [x['id'] for x in data['answer_visible']] == ['prefetch', 'tool-result-1']
    assert data['answer_visible'][1]['truncated'] is True
    assert [x['id'] for x in data['source_evidence']] == ['source']
    assert data['missing_source_ids'] == ['missing']
    turn.tool_results[0] = {'text': 'short clipped result', 'truncated': True, 'success': False}
    clipped = diagnostic_inputs(turn, contract, {'source': 'source text'})['answer_visible'][1]
    assert clipped['truncated'] is True and clipped['success'] is False
    assert 'partial' in data['source_scope'] and 'late background' not in str(data)


@pytest.mark.parametrize('diagnostic_version', ['answer-visible-evidence-v1', 'answer-visible-evidence-v2'])
@pytest.mark.parametrize('judge_protocol', ['semantic-judge-v1', 'semantic-judge-date-scope-v2'])
def test_answer_evidence_diagnostic_audits_frozen_sources(tmp_path, diagnostic_version, judge_protocol):
    checks = checkpoints(tmp_path)[:1]
    def runner(prompt, **kwargs):
        return TurnResult(prompt=f"[Simulated now: {kwargs['at']}. Treat this as the current date and time for everything in this turn.]\n\n{prompt}",
            at=kwargs['at'], answer='Synthetic current answer.', tool_calls=[{'name': 'search'}],
            tool_results=[{'text': 'retrieved evidence'}], policy_blocks=0, latency_s=1,
            returncode=0, stderr_tail='', raw_events=0, session_id='session')
    def judge(prompt):
        response = json.loads(correct_judge(prompt))
        response['evidence_diagnostic'] = {'claims': [{'id': 'fact-1', 'status': 'supported',
            'reason': 'The result states it.', 'citations': [{'id': 'tool-result-1', 'quote': 'retrieved evidence'}]}],
            'extra_assertions': []}
        text = json.dumps(response)
        if judge_protocol == 'semantic-judge-date-scope-v2':
            from pacbench.model_calls import ModelOutput
            calls = tmp_path/'model-calls'; calls.mkdir(exist_ok=True)
            path = calls/'judge.json'
            path.write_text(json.dumps({'status':'ok','text':text,'request':{'messages':[{'role':'user','content':prompt}]}}))
            return ModelOutput(text,'model',{},str(path))
        return text
    root = tmp_path / 'arm'
    report = run_checks(checks, 'isolated', root, judge, '', {}, question_dir=tmp_path / 'questions',
        run_turn=runner, evidence_by_id={'m1': 'source text'}, diagnostic_version=diagnostic_version, judge_protocol=judge_protocol)
    assert report['counts']['pass'] == 1
    assert not audit_checks(checks, 'isolated', root, evidence_by_id={'m1': 'source text'}, diagnostic_version=diagnostic_version, judge_protocol=judge_protocol)
    other = 'semantic-judge-v1' if judge_protocol != 'semantic-judge-v1' else 'semantic-judge-date-scope-v2'
    assert audit_checks(checks, 'isolated', root, evidence_by_id={'m1': 'source text'}, diagnostic_version=diagnostic_version, judge_protocol=other)
    errors = audit_checks(checks, 'isolated', root, evidence_by_id={'m1': 'changed source'}, diagnostic_version=diagnostic_version, judge_protocol=judge_protocol)
    assert errors


def test_judge_evidence_preserves_frozen_session_semantics(tmp_path):
    from pacbench.corpus.evaluation import judge_evidence
    from pacbench.corpus.contract import EVIDENCE_VERSION
    rows = [{'id': 'a', 'prompt': 'Save this', 'kind': 'behavior', 'at': '2026-09-11T09:00:00-04:00'},
            {'id': 'b', 'prompt': 'Recall it', 'at': '2026-09-11T10:00:00-04:00'}]
    directory = tmp_path / 'evaluations' / 'b'
    directory.mkdir(parents=True)
    path = directory / 'contract.json'
    path.write_text('{}')
    legacy = judge_evidence(tmp_path, [], {'checks': rows}, rows[1], 'isolated')
    assert '[assistant session shared]' in legacy['assistant-user:a']
    path.write_text(json.dumps({'evidence_version': EVIDENCE_VERSION}))
    current = judge_evidence(tmp_path, [], {'checks': rows}, rows[1], 'isolated')
    assert '[assistant session a]' in current['assistant-user:a']


def test_v2_source_evidence_includes_frozen_metadata():
    from pacbench.corpus.evaluation import source_evidence
    row = {'source_id': 'm1', 'text': 'Friday', 'sender': 'Lee', 'written_at': '2026-10-01',
           'channel': 'imessage', 'thread': 'team'}
    assert source_evidence([row], 'answer-visible-evidence-v1')['m1'] == 'Friday'
    value = json.loads(source_evidence([row], 'answer-visible-evidence-v2')['m1'])
    assert value == {k: row[k] for k in ('text', 'sender', 'written_at', 'channel', 'thread')}


def test_v2_provider_evidence_does_not_count_user_request_or_tool_arguments():
    from pacbench.workflows.turn_evidence import diagnostic_inputs
    from pacbench.judging.grade import Claim, grade_semantic, DIAGNOSTIC_VERSION
    from pacbench.corpus.contract import EvaluationContract, ContractClaim
    turn = TurnResult(prompt='Move pickup to Sunday at 11.', at='now', answer='Moved to Sunday at 11.',
        tool_calls=[{'name': 'update', 'input': {'time': 'Sunday at 11'}}],
        tool_results=[{'text': 'Update accepted.'}], policy_blocks=0, latency_s=0,
        returncode=0, stderr_tail='', raw_events=0)
    contract = EvaluationContract((ContractClaim('time', 'Pickup is Sunday at 11.', ('m1',)),), 'q', 'h', 'c')
    inputs = diagnostic_inputs(turn, contract, {'m1': 'Pickup is Sunday at 11.'}, diagnostic_version=DIAGNOSTIC_VERSION)
    assert inputs['answer_visible'][0]['text'] == 'Update accepted.'
    assert 'Sunday at 11' not in str(inputs['answer_visible'])
    assert 'user prompts, tool arguments' in inputs['answer_visible_scope']
    response = {'verdicts': [{'id': 'time', 'verdict': 'correct', 'reason': 'Answer confirms the move.'}],
        'evidence_diagnostic': {'claims': [{'id': 'time', 'status': 'not_found',
            'reason': 'Provider result only acknowledges the update.', 'citations': []}], 'extra_assertions': []}}
    def judge(prompt):
        assert 'does not mean the assistant could not know' in prompt
        return json.dumps(response)
    grade = grade_semantic('time', turn.prompt, turn.answer, (Claim('time', 'Pickup is Sunday at 11.'),),
        judge, diagnostic_inputs=inputs, diagnostic_version=DIAGNOSTIC_VERSION)
    assert grade.all_claims_correct and grade.evidence_diagnostic['claims'][0]['status'] == 'not_found'


@pytest.mark.parametrize('first_case_exhausted', [False, True])
def test_native_date_judge_retries_and_audits_attempts(tmp_path, first_case_exhausted):
    from pacbench.model_calls import ModelOutput
    from pacbench.judging.grade import DATE_SCOPED_JUDGE_PROTOCOL, RETRY_GUIDANCE
    checks = checkpoints(tmp_path)[:2]
    calls = []
    def runner(prompt, **kwargs):
        return TurnResult(prompt=f"[Simulated now: {kwargs['at']}. Treat this as the current date and time for everything in this turn.]\n\n{prompt}",
            at=kwargs['at'], answer='Synthetic answer.', tool_calls=[], tool_results=[], policy_blocks=0, latency_s=1,
            returncode=0, stderr_tail='', raw_events=0, session_id='s-'+prompt)
    def judge(prompt):
        calls.append(prompt)
        text = '{"verdicts":' if len(calls) == 1 or first_case_exhausted and len(calls) == 2 else correct_judge(prompt.removesuffix(RETRY_GUIDANCE))
        model_dir = tmp_path/'model-calls'; model_dir.mkdir(exist_ok=True)
        path = model_dir/f'call-{len(calls)}.json'
        path.write_text(json.dumps({'status':'ok','text':text,'request':{'messages':[{'role':'user','content':prompt}]}}))
        return ModelOutput(text,'model',{},str(path))
    root=tmp_path/'arm'
    report=run_checks(checks,'isolated',root,judge,'',{},question_dir=tmp_path/'q',run_turn=runner,
                      budget_snapshot=lambda:{'projects':[]},judge_protocol=DATE_SCOPED_JUDGE_PROTOCOL)
    assert report['checks'][0]['state'] == ('ungraded' if first_case_exhausted else 'diagnostic')
    assert report['checks'][1]['state'] == 'diagnostic'
    assert calls[1].startswith(calls[0]) and 'previous response was unusable' in calls[1]
    assert not audit_checks(checks,'isolated',root,judge_protocol=DATE_SCOPED_JUDGE_PROTOCOL)
    first=root/'turns/event-1/judgment-attempts/attempt-1.json'
    original = first.read_text()
    data=json.loads(original); data['response'] += 'tamper'; first.write_text(json.dumps(data))
    assert audit_checks(checks,'isolated',root,judge_protocol=DATE_SCOPED_JUDGE_PROTOCOL)
    first.write_text(original)
    call = tmp_path/'model-calls/call-1.json'
    call_data = json.loads(call.read_text()); call_data['usage'] = {'changed': True}; call.write_text(json.dumps(call_data))
    assert audit_checks(checks,'isolated',root,judge_protocol=DATE_SCOPED_JUDGE_PROTOCOL)
