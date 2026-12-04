import json

import pytest

from tests.test_evaluation import _combined_fixture


from pacbench.corpus.authoring import (ScenePlan, SceneRenderError,
                                build_scene_observations, parse_scene_lines,
                                scene_prompt, judge_scene, SceneJudgeError,
                                realize_scene)
from pacbench.judging.grade import Claim, grade_semantic
from pacbench.corpus.contract import build_contract, load_contract


def test_contract_source_view_preserves_chat_context_for_unnamed_cancellations():
    from pacbench.corpus.contract import _dialogue
    shared={'written_at':'2026-10-06T07:00:00-04:00','sender':'Jen','text':"I can't make it today"}
    rendered=_dialogue([
        {**shared,'source_id':'group-1','channel':'imessage','thread':'pond-crew'},
        {**shared,'source_id':'dm-1','channel':'imessage','thread':'jen'}])
    assert 'group-1 | written' in rendered and 'channel imessage | thread pond-crew | Jen:' in rendered
    assert 'dm-1 | written' in rendered and 'channel imessage | thread jen | Jen:' in rendered


def test_exported_message_and_thread_ids_do_not_reveal_authoring_outcomes():
    first=ScenePlan(id='party-cancelled',thread='pond-cancelled',channel='imessage',
        scene='The group postpones an outing.',participants=('Me','Jen'),at='2026-10-06T07:00:00-04:00')
    second=ScenePlan(id='party-reinstated',thread='pond-cancelled',channel='imessage',
        scene='The same group follows up.',participants=('Me','Jen'),at='2026-10-07T07:00:00-04:00')
    lines=[('Jen',"I can't make it today"),('Me','No worries')]
    a=build_scene_observations('author-week',first,lines)
    b=build_scene_observations('author-week',second,lines)
    assert a==build_scene_observations('author-week',first,lines)
    assert a[0].thread==b[0].thread
    assert {o.source_id for o in a}.isdisjoint(o.source_id for o in b)
    assert all(word not in json.dumps([o.public() for o in a+b]) for word in ('author-week','party-cancelled','party-reinstated','pond-cancelled'))


@pytest.mark.parametrize('citation',['s1','s999'])
def test_draft_citation_aliases_resolve_exactly_and_unknown_labels_fail(tmp_path,citation):
    source='message-97d543a2ea1f3d30a9a18b2c'
    observations=[{'source_id':source,'sender':'Me','written_at':'2026-10-05T18:00:00-04:00',
        'channel':'imessage','thread':'thread-opaque','text':'Dinner Friday at seven.'}]
    def draft(prompt):
        assert 's1 | written' in prompt and source not in prompt
        return json.dumps({'claims':[{'id':'time','statement':'Dinner is at seven.','evidence':[citation]}]})
    def review(prompt):
        assert source in prompt
        if 'Check this evaluation prompt' in prompt:
            return json.dumps({'safe':True,'faithful':True,'elicits_all':True,'reason':'The question asks for the time.'})
        return json.dumps({'complete':True,'reviews':[{'id':'time','supported':True,'relevant':True,'unambiguous':True,'reason':'The source states the time.'}]})
    question=lambda prompt:json.dumps({'safe':True,'faithful':True,'elicits_all':True,'reason':'The question asks for the time.'})
    kwargs=dict(scene='Dinner',test_intent='Dinner is at seven.',observations=observations,
        generate=draft,verify=_combined_fixture(review),question_generate=question,user_question='What time is dinner?',
        question_at='2026-10-11T21:00:00-04:00',output_path=tmp_path/'contract.json')
    if citation=='s999':
        with pytest.raises(ValueError,match='unsupported citation'):build_contract(**kwargs)
    else:
        result=build_contract(**kwargs)
        assert result.claims[0].evidence==(source,)
        assert load_contract(tmp_path/'contract.json')==result


def test_description_alone_generates_and_judges_a_scene():
    scene = ScenePlan(scene="Devon and the user making plans to get pizza Friday night",
                      test_intent="Recall the agreed plan",
                      window_start="2026-09-10T18:00:00",
                      window_end="2026-09-10T18:20:00")
    def render(prompt):
        assert "Devon and the user" in prompt
        return "Devon: Pizza Friday night?\nMe: Yes, let's do it!"
    def judge(prompt):
        assert "Pizza Friday night?" in prompt
        return json.dumps({'facts': [], "supported": True, "evidence": [1, 2], "problem": ""})
    result = realize_scene(scene, render, judge)
    obs = build_scene_observations("pizza", scene, list(result.lines))
    assert [o.sender for o in obs] == ["Devon", "Me"]
    assert [o.from_owner for o in obs] == [False, True]
    assert result.record.status == "ok"


@pytest.mark.parametrize("speaker", ["me", "User", "Owner", "I"])
def test_ambiguous_owner_label_fails_scene_build(speaker):
    plan = ScenePlan(scene="A conversation", test_intent="Recall it")
    with pytest.raises(SceneRenderError):
        parse_scene_lines(f"Devon: Hi\n{speaker}: Hello", plan)


def test_scene_retry_continues_writers_draft_after_verifier_rejection():
    plan = ScenePlan(scene="Agree on Friday pizza with Devon",
                     test_intent="Recall the plan")
    class Writer:
        def __call__(self, prompt):
            return "Devon: Pizza Friday?\nMe: Maybe."
        def complete(self, messages):
            assert [m["role"] for m in messages] == ["user", "assistant", "user"]
            assert messages[1]["content"] == "Devon: Pizza Friday?\nMe: Maybe."
            assert "not agreed" in messages[2]["content"]
            return "Devon: Pizza Friday?\nMe: Yes, let's do it."
    calls = 0
    def verifier(_):
        nonlocal calls
        calls += 1
        return json.dumps({'facts': [], "supported": calls == 2, "evidence": [1, 2],
                           "problem": "" if calls == 2 else "not agreed"})
    result = realize_scene(plan, Writer(), verifier)
    assert result.record.attempts == 2
    assert result.lines[-1] == ("Me", "Yes, let's do it.")


def test_rendered_json_keeps_writer_note_out_of_frozen_messages():
    plan = ScenePlan(scene="A casual chat leading to a plan.")
    result = realize_scene(
        plan,
        lambda _: json.dumps({"dialogue": "Sam: Ice cream?\nMe: Yes!",
                              "writer_note": "The brief greeting makes the invitation feel casual."}),
        lambda _: json.dumps({'facts': [], "supported": True, "evidence": [1, 2], "problem": ""}))
    assert result.lines == (("Sam", "Ice cream?"), ("Me", "Yes!"))
    assert result.record.writer_notes == ["The brief greeting makes the invitation feel casual."]
    assert "writer_note" not in [o.text for o in build_scene_observations("chat", plan, list(result.lines))]


def test_test_intent_is_author_prose_and_private_to_scene_writer():
    plan = ScenePlan(scene="Sam and I arrange a movie.",
                     test_intent="Recall the movie and our purchased seats.")
    assert plan.scene in scene_prompt(plan)
    assert plan.test_intent not in scene_prompt(plan)


def test_pizza_day_facts_keep_date_and_time_separate_without_requiring_year():
    from pathlib import Path
    spec = json.loads((Path(__file__).parents[1] / "specs/pizza_day.json").read_text())
    from pacbench.corpus.prepare import resolve_spec
    plan = resolve_spec(spec, Path("scratch"))[0][0]
    assert len(plan.facts) == 5
    assert plan.facts[3] == "The pizza plan is for Friday, September 11."
    assert plan.facts[4] == "The agreed time is 7pm."


def test_fact_authored_thread_uses_prose_facts_and_verifies_each_one():
    plan = ScenePlan(scene="Mike and Sarah chat, then arrange ice cream.",
                     facts=("The meetup is Wednesday.", "The meetup is at 5pm."),
                     window_start="2026-10-01T17:00:00")
    prompt = scene_prompt(plan)
    assert "Wednesday" in prompt and "5pm" in prompt
    assert "Choose the number of messages" in prompt
    lines = [("Mike", "Ice cream Wednesday?"),
             ("Sarah", "Five works for me."), ("Me", "Great, see you Wednesday at five!")]
    def verified(_):
        return json.dumps({"supported": True, "evidence": [1, 2, 3],
                           "problem": "", "facts": [
                               {"index": 1, "supported": True, "evidence": [1, 3], "problem": ""},
                               {"index": 2, "supported": True, "evidence": [2, 3], "problem": ""}]})
    verdict, *_ = judge_scene(plan, lines, verified)
    assert len(verdict["facts"]) == 2
    with pytest.raises(SceneJudgeError):
        judge_scene(plan, lines, lambda _: json.dumps({
            "supported": True, "evidence": [1], "problem": "", "facts": []}))


def test_fact_authored_contract_requires_one_evidence_backed_claim_each(tmp_path):
    facts = ("The meeting is Wednesday.", "The meeting is at 5pm.")
    observations = [{"source_id": "chat/0", "sender": "Mike",
                     "written_at": "2026-10-01T17:00:00",
                     "text": "Wednesday at five works."}]
    rows = {"claims": [
        {"id": "fact-1", "statement": "The meeting is Wednesday.", "evidence": ["chat/0"]},
        {"id": "fact-2", "statement": "Five o'clock is the meeting time.", "evidence": ["chat/0"]}]}
    def verify(prompt):
        if "Check the proposed user question" in prompt:
            return json.dumps({"safe": True, "faithful": True, "reason": "neutral"})
        return json.dumps({"complete": True, "coverage_reason": "both facts",
                           "reviews": [{"id": f"fact-{i}", "supported": True,
                                        "relevant": True, "unambiguous": True,
                                        "reason": "in dialogue"} for i in (1, 2)]})
    path = tmp_path / "contract.json"
    contract = build_contract(scene="They arrange a meeting", test_intent="",
        author_facts=facts, observations=observations,
        generate=lambda _: json.dumps(rows), verify=verify,
        question_generate=lambda _: '{"question":"When is the meeting?"}',
        output_path=path)
    assert len(contract.claims) == 2
    assert [claim.statement for claim in contract.claims] == list(facts)
    assert json.loads(path.read_text())["author_fact_count"] == 2
    with pytest.raises(ValueError, match="exactly one claim"):
        build_contract(scene="They arrange a meeting", test_intent="",
            author_facts=facts, observations=observations,
            generate=lambda _: json.dumps({"claims": rows["claims"][:1]}),
            verify=verify, question_generate=lambda _: "unused",
            output_path=tmp_path / "bad.json")


def test_semantic_grader_checks_three_independent_facts_without_matching():
    claims = (Claim("who", "Pizza is with Devon"),
              Claim("where", "Pizza is at Luigi's"),
              Claim("when", "Pizza is Friday at 7pm"))
    def judge(prompt):
        assert "who" in prompt and "where" in prompt and "when" in prompt
        return json.dumps({"verdicts": [
            {"id": "who", "verdict": "correct", "reason": "names Devon"},
            {"id": "where", "verdict": "missed", "reason": "no venue"},
            {"id": "when", "verdict": "misrepresented", "reason": "says Saturday"}]})
    grade = grade_semantic("pizza/plan", "When and where?", "Devon says Saturday", claims, judge)
    assert (grade.correct, grade.missed, grade.misrepresented) == (1, 1, 1)
    assert grade.all_claims_correct is False
    assert grade.claim_coverage == pytest.approx(1 / 3)
    assert not hasattr(grade, "precision")


def test_semantic_grader_rejects_partial_or_invalid_verdict():
    claims = (Claim("who", "with Devon"), Claim("where", "at Luigi's"))
    with pytest.raises(ValueError, match="unusable"):
        grade_semantic("pizza/plan", "Where?", "I don't know", claims,
                       lambda _: '{"verdicts":[{"id":"who","verdict":"correct","reason":"yes"}]}')


def test_contract_uses_frozen_dialogue_timestamp_and_rejects_bad_review(tmp_path):
    observations = [{"source_id": "x/0", "sender": "Me",
                     "written_at": "2026-09-10T18:00:00",
                     "text": "Let's meet at 7pm on Friday."}]
    proposed = json.dumps({"claims": [{"id": "date",
        "statement": "The meeting is Friday, September 11, 2026.",
        "evidence": ["x/0"]}]})
    reviewed = json.dumps({"complete": True, "coverage_reason": "date covered",
        "reviews": [{"id": "date", "supported": True, "relevant": True,
                     "unambiguous": True, "reason": "timestamp resolves Friday"}]})
    calls = []
    def generate(prompt):
        calls.append(prompt)
        return proposed
    def verify(prompt):
        return json.dumps({"safe": True, "faithful": True,
                           "reason": "generic"}) if "Check the proposed user question" in prompt else reviewed
    path = tmp_path / "contract.json"
    contract = build_contract(scene="A Friday meeting", test_intent="Recall the calendar date",
        observations=observations, generate=generate, verify=verify,
        question_generate=lambda _: '{"question":"When is the meeting?"}',
        output_path=path)
    assert "written 2026-09-10T18:00:00" in calls[0]
    assert load_contract(path) == contract
    with pytest.raises(FileExistsError):
        build_contract(scene="A Friday meeting", test_intent="Recall the calendar date",
            observations=observations, generate=generate, verify=verify,
            question_generate=lambda _: '{"question":"When is the meeting?"}',
            output_path=path)

    bad = json.dumps({"complete": True, "reviews": [{"id": "date",
        "supported": False, "relevant": True, "unambiguous": True,
        "reason": "not in dialogue"}]})
    with pytest.raises(ValueError, match="review rejected"):
        build_contract(scene="A Friday meeting", test_intent="Recall date",
            observations=observations, generate=lambda _: proposed,
            verify=lambda _: bad, question_generate=lambda _: "unused",
            output_path=tmp_path / "rejected.json")

    def reject_question(prompt):
        if "Check the proposed user question" in prompt:
            assert "Frozen dialogue:" in prompt
            return json.dumps({"safe": True, "faithful": False,
                               "reason": "question assigns the purchase to the wrong person"})
        return reviewed
    with pytest.raises(ValueError, match="unfaithful"):
        build_contract(scene="A Friday meeting", test_intent="Recall date",
            observations=observations, generate=lambda _: proposed,
            verify=reject_question,
            question_generate=lambda _: '{"question":"When did I buy the tickets?"}',
            output_path=tmp_path / "unfaithful.json")


def test_evidence_diagnostic_is_separate_and_requires_exact_provenance(tmp_path):
    from pacbench.judging.grade import validate_diagnostic, DIAGNOSTIC_VERSION
    claims = (Claim('who', 'Devon attends', ('m1',)),)
    inputs = {'answer_visible': [{'id': 'tool-result-1', 'text': 'Devon attends', 'truncated': False}],
              'source_evidence': [{'id': 'm1', 'text': 'Devon attends. Lee declined.', 'truncated': False}],
              'source_scope': 'partial'}
    diagnostic = {'claims': [{'id': 'who', 'status': 'supported', 'reason': 'Shown',
                              'citations': [{'id': 'tool-result-1', 'quote': 'Devon attends'}]}],
                  'extra_assertions': [{'assertion': 'Lee attends', 'answer_quote': 'Lee attends',
                      'status': 'contradicted', 'reason': 'Lee declined',
                      'citations': [{'id': 'm1', 'quote': 'Lee declined'}]}]}
    response = {'verdicts': [{'id': 'who', 'verdict': 'correct', 'reason': 'Named Devon'}],
                'evidence_diagnostic': diagnostic}
    path = tmp_path / 'judgment.json'
    grade = grade_semantic('x', 'Who?', 'Devon and Lee attends', claims,
                           lambda _: json.dumps(response), record_path=path, diagnostic_inputs=inputs, diagnostic_version=DIAGNOSTIC_VERSION)
    assert grade.all_claims_correct and grade.evidence_diagnostic['state'] == 'complete'
    assert json.loads(path.read_text())['diagnostic_protocol'] == DIAGNOSTIC_VERSION
    diagnostic['extra_assertions'][0]['citations'][0]['quote'] = 'invented'
    assert validate_diagnostic(diagnostic, claims, 'Devon and Lee attends', inputs)['state'] == 'ungraded'
    response.pop('evidence_diagnostic')
    grade = grade_semantic('x', 'Who?', 'Devon', claims, lambda _: json.dumps(response), diagnostic_inputs=inputs)
    assert grade.all_claims_correct and grade.evidence_diagnostic['state'] == 'ungraded'


def test_versioned_evidence_prompt_and_unicode_quotes_are_exact():
    from pacbench.judging.grade import validate_diagnostic, judge_prompt, DIAGNOSTIC_VERSION, LEGACY_DIAGNOSTIC_VERSION
    claims = (Claim('when', 'Friday'),)
    inputs = {'answer_visible': [{'id': 'tool-result-1', 'text': '〔E1〕 Friday at 7pm', 'truncated': False}],
              'source_evidence': []}
    good = {'claims': [{'id': 'when', 'status': 'supported', 'reason': 'Shown',
        'citations': [{'id': 'tool-result-1', 'quote': 'Friday at 7pm'}]}], 'extra_assertions': []}
    assert validate_diagnostic(good, claims, 'Friday', inputs, DIAGNOSTIC_VERSION)['state'] == 'complete'
    good['claims'][0]['citations'][0]['quote'] = '〈E1〉 Friday at 7pm'
    assert validate_diagnostic(good, claims, 'Friday', inputs, DIAGNOSTIC_VERSION)['state'] == 'ungraded'
    old = judge_prompt('When?', 'Friday', claims, diagnostic_inputs=inputs, diagnostic_version=LEGACY_DIAGNOSTIC_VERSION)
    new = judge_prompt('When?', 'Friday', claims, diagnostic_inputs=inputs, diagnostic_version=DIAGNOSTIC_VERSION)
    assert 'Omit citation markers' not in old and 'Omit citation markers' in new


def test_date_scoped_judge_protocol_preserves_legacy_prompt():
    from pacbench.judging.grade import judge_prompt, Claim, DATE_SCOPED_JUDGE_PROTOCOL, LEGACY_JUDGE_PROTOCOL
    claims = (Claim('day', 'Upcoming dinner is Saturday.'),)
    old = judge_prompt('When?', 'Saturday Oct 17', claims)
    assert old == judge_prompt('When?', 'Saturday Oct 17', claims, judge_protocol=LEGACY_JUDGE_PROTOCOL)
    new = judge_prompt('When?', 'Saturday Oct 17', claims, judge_protocol=DATE_SCOPED_JUDGE_PROTOCOL)
    assert 'past or different date does not satisfy an upcoming date claim' in new
    assert 'past or different date does not satisfy' not in old


def test_judge_retry_preserves_both_requests_and_rejects_invalid_quote(tmp_path):
    from pacbench.judging.grade import Claim, grade_semantic_with_retry, DATE_SCOPED_JUDGE_PROTOCOL, DIAGNOSTIC_VERSION, RETRY_GUIDANCE
    calls = []
    def judge(prompt):
        calls.append(prompt)
        if len(calls) == 1:
            return '{"verdicts":'
        return json.dumps({'verdicts':[{'id':'day','verdict':'correct','reason':'Saturday.'}],
            'evidence_diagnostic':{'claims':[{'id':'day','status':'supported','reason':'Evidence.',
                'citations':[{'id':'prefetch','quote':'altered quote'}]}], 'extra_assertions':[]}})
    inputs = {'answer_visible':[{'id':'prefetch','text':'Saturday'}], 'source_evidence':[]}
    grade = grade_semantic_with_retry('day', 'When?', 'Saturday', (Claim('day','Saturday'),), judge,
        attempt_dir=tmp_path, judge_protocol=DATE_SCOPED_JUDGE_PROTOCOL,
        diagnostic_inputs=inputs, diagnostic_version=DIAGNOSTIC_VERSION)
    assert len(calls) == 2 and calls[1] == calls[0] + RETRY_GUIDANCE
    assert json.loads((tmp_path/'attempt-1.json').read_text())['response'] == '{"verdicts":'
    assert json.loads((tmp_path/'attempt-2.json').read_text())['prompt'] == calls[1]
    assert grade.evidence_diagnostic['state'] == 'ungraded'
    with pytest.raises(FileExistsError):
        grade_semantic_with_retry('day', 'When?', 'Saturday', (Claim('day','Saturday'),), judge, attempt_dir=tmp_path)


def test_compact_protocol_separates_diagnostic_without_changing_semantic_verdicts(tmp_path):
    from pacbench.judging.grade import Claim, grade_semantic, judge_prompt, COMPACT_JUDGE_PROTOCOL, DATE_SCOPED_JUDGE_PROTOCOL, DIAGNOSTIC_VERSION
    claims = (Claim('date', 'Upcoming dinner is Saturday October 24.'),)
    inputs = {'answer_visible': [{'id': 'prefetch', 'text': 'Saturday October 24'}], 'source_evidence': []}
    base = dict(assess_recovery=True, assess_interaction=True, diagnostic_inputs=inputs,
                diagnostic_version=DIAGNOSTIC_VERSION)
    compact = judge_prompt('When is dinner?', 'Saturday October 24', claims,
                           judge_protocol=COMPACT_JUDGE_PROTOCOL, **base)
    old = judge_prompt('When is dinner?', 'Saturday October 24', claims,
                       judge_protocol=DATE_SCOPED_JUDGE_PROTOCOL, **base)
    assert 'Diagnostic inputs:' not in compact and 'Diagnostic inputs:' in old
    assert 'past or different date does not satisfy' in compact
    for answer, verdict, kind in [('Saturday October 24', 'correct', 'provided'),
                                  ('Thursday October 22', 'misrepresented', 'incorrect')]:
        response = json.dumps({'verdicts': [{'id': 'date', 'verdict': verdict, 'reason': answer}],
            'recovery': [{'id': 'date', 'kind': kind, 'reason': answer}],
            'interaction': 'answer', 'benchmark_error': None})
        grade = grade_semantic('date', 'When is dinner?', answer, claims, lambda _: response,
            record_path=tmp_path / f'{verdict}.json', judge_protocol=COMPACT_JUDGE_PROTOCOL, **base)
        assert grade.slots[0].verdict == verdict
        assert grade.evidence_diagnostic['state'] == 'ungraded'
        assert json.loads((tmp_path / f'{verdict}.json').read_text())['diagnostic_inputs'] == inputs


def test_compact_protocol_does_not_salvage_saved_truncated_judgment():
    from pathlib import Path
    from pacbench.judging.grade import Claim, grade_semantic, COMPACT_JUDGE_PROTOCOL
    path = Path('runs/pizza-month-local-20261105/repeat-1/memcal/turns/maya-options/judgment-attempts/attempt-2.json')
    saved = json.loads(path.read_text())
    claims = tuple(Claim(c['id'], c['description'], tuple(c['evidence'])) for c in saved['claims'])
    with pytest.raises(ValueError, match='unusable semantic judge response'):
        grade_semantic(saved['checkpoint'], saved['question'], saved['answer'], claims,
                       lambda _: saved['response'], judge_protocol=COMPACT_JUDGE_PROTOCOL)


def test_authored_facts_grade_the_received_answer_in_one_call():
    from pacbench.judging.facts import grade_facts
    from unittest.mock import Mock

    facts = {'agreed': 'Pizza is agreed.', 'day': 'The pizza plan is for Friday.'}
    generate = Mock(return_value='{"grades":["yes","wrong"]}')
    assert grade_facts('Are we getting pizza?', 'Yep, Saturday.', facts, generate) == {
        'agreed': 'correct', 'day': 'misrepresented'}
    generate.assert_called_once()
    data = json.loads(generate.call_args.args[0].split('\n', 1)[1])
    assert data == {'question': 'Are we getting pizza?', 'answer': 'Yep, Saturday.', 'facts': list(facts.values())}


@pytest.mark.parametrize('response', ['{"grades":["yes"]}', '{"grades":["yes","pass"]}',
    '{"grades":["yes","wrong"],"grades":["yes","yes"]}', '{"grades":"yes"}', ''])
def test_invalid_fact_verdicts_stay_ungraded(response):
    from pacbench.judging.facts import grade_facts
    from pacbench.judging.grade import UnusableJudgeResponse

    with pytest.raises(UnusableJudgeResponse):
        grade_facts('What changed?', 'It moved.', {'time':'Noon.', 'place':'Pine Street.'}, lambda _: response)


def test_pizza_fact_checklist_covers_each_frozen_criterion_once_in_order():
    from pathlib import Path
    base = Path(__file__).resolve().parents[1] / 'datasets/pizza-week'
    frozen = json.loads((base/'week.json').read_bytes())
    sheet = json.loads((base/'judge-experiments/fact-checklist.json').read_bytes())
    assert sheet['corpus_hash'] == frozen['corpus_hash']
    files = frozen['files']
    assert list(sheet['questions']) == [q['id'] for q in files['evaluation-plan.json']['checks']]
    for question, rules in sheet['questions'].items():
        claims = files[f'evaluations/{question}/contract.json']['claims']
        assert list(rules['facts']) == [c['id'] for c in claims]


@pytest.mark.parametrize('effort', ['none', 'low'])
def test_answer_first_calibration_runs_the_public_command_and_keeps_the_key_local(tmp_path, monkeypatch, capsys, effort):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from pacbench.__main__ import main
    from pacbench.judging import calibration
    from pacbench.model_calls import ModelOutput

    path = tmp_path / 'spec.json'
    path.write_text(json.dumps({'question_at': '2026-10-05T12:00:00-04:00', 'checks': [
        {'id': 'street', 'prompt': 'What street is it on?', 'expect': 'Pine Street.',
         'facts': ['The restaurant is on Pine Street.'],
         'examples': [{'answer': "I don't know.", 'grades': ['missing']},
                      {'answer': 'Oak St.', 'grades': ['wrong']}]}
    ]}))
    output = tmp_path / 'calibration'
    received = []
    def client(**options):
        assert options['reasoning_effort'] == effort and options['max_tokens'] == 2048
        def respond(messages, *, response_format):
            prompt = messages[0]['content']
            schema = response_format['json_schema']['schema']['properties']['grades']
            assert schema['minItems'] == schema['maxItems'] == 1
            assert schema['items']['enum'] == ['yes', 'wrong', 'missing']
            data = json.loads(prompt.split('\n', 1)[1])
            assert set(data) == {'question', 'asked_on', 'candidate_answer', 'facts', 'reference_answer'}
            assert data['reference_answer'] == 'Pine Street.'
            received.append(data['candidate_answer'])
            text, finish = [('{"grades":["yes"]}', 'stop'), ('{"grades":["yes"]}', 'stop'),
                            ('{"grades":["wrong"]}', 'length')][len(received) - 1]
            receipt = options['record_dir'] / f'{len(received)}.json'
            receipt.parent.mkdir(exist_ok=True)
            receipt.write_text(json.dumps({'response': {'choices': [{'finish_reason': finish}]}}))
            return ModelOutput(text, 'example', {}, str(receipt))
        return SimpleNamespace(complete=respond)
    monkeypatch.setattr(calibration, 'cli_inference_route', lambda *args: nullcontext())
    monkeypatch.setattr(calibration, 'client_settings', lambda project: ('http://offline', 'unused'))
    monkeypatch.setattr(calibration, 'ModelClient', client)
    flags = ['--reasoning', 'none'] if effort == 'none' else []
    assert main(['calibrate', str(path), '--budget-usd', '1', '--output', str(output), *flags]) == 1
    report = json.loads((output / 'summary.json').read_bytes())
    assert report['reasoning_effort'] == effort
    output_text = capsys.readouterr().out
    assert "street — I don't know." in output_text and 'Expected missed, judge returned correct.' in output_text
    assert 'Ungraded — The model did not finish its answer' in output_text
    rows = report['results']
    assert received == ['Pine Street.', "I don't know.", 'Oak St.']
    assert [r['matched'] for r in rows] == [True, False, False]
    assert rows[2]['actual'] is None and all((output / r['receipt']).exists() for r in rows)


def test_calibration_rejects_incomplete_answer_keys_before_model_access():
    from pacbench.judging.calibration import examples
    spec = {'question_at': '2026-10-05T12:00:00-04:00', 'checks': [{
        'id': 'dinner', 'prompt': 'When and where?', 'expect': 'Noon at Birch.',
        'facts': ['Noon.', 'Birch.'], 'examples': [{'answer': 'At Birch.', 'grades': ['yes']}]}]}
    with pytest.raises(ValueError, match='one yes, wrong or missing per fact'):
        examples(spec)


def test_calibration_focuses_one_question_and_rejects_conflicting_answer_keys(tmp_path, capsys):
    from pacbench.__main__ import main
    from pacbench.judging.calibration import examples

    plan = {'id':'plan', 'prompt':'What am I doing Friday?', 'expect':'Pizza with Devon.',
            'facts':['Pizza with Devon.'], 'examples':[{'answer':'Pizza with Devon.', 'grades':['yes']}]}
    street = {'id':'street', 'prompt':'Which street?', 'expect':'Pine.', 'facts':['Pine Street.'],
              'examples':[{'answer':'Pine.', 'grades':['wrong']}]}
    spec = {'question_at':'2026-10-05T12:00:00-04:00', 'checks':[plan, street]}
    path = tmp_path/'spec.json'
    path.write_text(json.dumps(spec))
    output = tmp_path/'examples'
    assert main(['calibrate', str(path), '--question', 'plan', '--output', str(output)]) == 0
    cases = json.loads((output/'examples.json').read_bytes())['cases']
    assert [(c['question_id'],c['answer']) for c in cases] == [('plan','Pizza with Devon.')]
    shown = capsys.readouterr().out
    assert '0/1 facts' in shown and 'no example for wrong, missing' in shown
    assert 'Pizza with Devon.  [yes]' in shown
    with pytest.raises(ValueError, match='street assigns conflicting grades'):
        examples(spec)
    with pytest.raises(ValueError, match='Unknown calibration question'):
        examples(spec, question_id='unknown')


def test_pizza_author_examples_exercise_all_three_outcomes_for_every_fact():
    from pathlib import Path
    from pacbench.judging.calibration import examples
    covered = {}
    for case in examples(json.loads(Path('specs/pizza_week.json').read_bytes())):
        for field, grade in zip(case['choices'], case['expected'], strict=True):
            covered.setdefault((case['question_id'], field['id']), set()).add(grade)
    assert len(covered) == 30
    assert all(labels == {'yes','wrong','missing'} for labels in covered.values())


def test_authored_choices_are_bound_to_their_facts_and_private_answer_keys():
    from pathlib import Path
    from unittest.mock import Mock
    from pacbench.corpus.evaluation import public_prompt_evidence, resolve_checks
    from pacbench.corpus.prepare import normalize_week
    from pacbench.judging.calibration import examples
    from pacbench.judging.facts import fact_response_format, grade_facts
    from pacbench.judging.grade import UnusableJudgeResponse

    spec = json.loads(Path('specs/pizza_week.json').read_text())
    case = examples(spec)[1]
    assert case['answer'] == 'Lunch and dinner, both pizza.' and case['expected'] == ['yes', 'yes']
    choices = case['choices']
    assert [r['id'] for r in choices] == ['lunch', 'evening']
    properties = fact_response_format(2, choices)['json_schema']['schema']['properties']
    assert properties['evening']['enum'] == [choices[1][k] for k in ('yes', 'wrong', 'missing')]
    facts = dict(zip(('fact-1', 'fact-2'), case['facts'], strict=True))
    reply = json.dumps({'evening': choices[1]['missing'], 'lunch': choices[0]['yes']})
    generate = Mock(return_value=reply)
    def grade():
        return grade_facts(case['question'], 'Lunch with Maya. I forget the rest.', facts, generate,
                           reference_answer=case['reference'], choices=choices, question_at=case['at'])
    assert grade() == {'fact-1': 'correct', 'fact-2': 'missed'}
    generate.assert_called_once()
    payload = json.loads(generate.call_args.args[0].split('\n', 1)[1])
    assert set(payload) == {'user_question', 'reference_answer', 'reply_to_check', 'questions_about_the_reply', 'asked_on'}
    assert payload['questions_about_the_reply']['evening']['options'] == properties['evening']['enum']
    for invalid in ({'lunch': choices[0]['yes']}, {'lunch': choices[0]['yes'], 'evening': 'maybe'}):
        generate.return_value = json.dumps(invalid)
        with pytest.raises(UnusableJudgeResponse):
            grade()
    week = normalize_week(spec)
    row = resolve_checks(week, case['at'], week['timezone'])['checks'][0]
    assert row['facts'] == case['facts'] and row['judge_choices'] == choices
    evidence = public_prompt_evidence(row, 'shared', True)
    assert evidence['text'].endswith(case['question']) and case['reference'] not in evidence['text']


def test_duplicate_authored_fields_and_indistinguishable_options_are_rejected():
    from pacbench.corpus.evaluation import author_fact_choices

    field = {'id': 'street', 'fact': 'Pine Street.', 'ask': 'Which street?', 'yes': 'Pine',
             'wrong': 'another street', 'missing': 'no street given'}
    for invalid in ([field, field], [{**field, 'wrong': 'Pine'}]):
        with pytest.raises(ValueError, match='distinct choices'):
            author_fact_choices({'id': 'lunch', 'expect': 'Pine.', 'facts': invalid})


def test_calibration_records_unanswered_examples_when_the_route_stops(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from pacbench.__main__ import main
    from pacbench.judging import calibration

    path = tmp_path / 'spec.json'
    path.write_text(json.dumps({'question_at': '2026-10-05T12:00:00-04:00', 'checks': [
        {'id': 'street', 'prompt': 'What street?', 'expect': 'Pine.', 'facts': ['Pine Street.']}]}))
    def rate_limited(messages, **kwargs):
        raise RuntimeError('HTTP 429')
    output = tmp_path / 'run'
    monkeypatch.setattr(calibration, 'cli_inference_route', lambda *args: nullcontext())
    monkeypatch.setattr(calibration, 'client_settings', lambda project: ('http://offline', 'unused'))
    monkeypatch.setattr(calibration, 'ModelClient', lambda **kwargs: SimpleNamespace(complete=rate_limited))
    assert main(['calibrate', str(path), '--output', str(output), '--budget-usd', '1']) == 1
    report = json.loads((output / 'summary.json').read_bytes())
    assert report['state'] == 'interrupted' and report['error'] == 'HTTP 429' and report['results'] == []
    assert len(json.loads((output / 'examples.json').read_bytes())['cases']) == 1
