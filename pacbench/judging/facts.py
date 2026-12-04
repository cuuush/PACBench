"""Check one answer against the ordered facts an author froze for its question."""
import json
from datetime import datetime
from pathlib import Path

from pacbench.evidence_store import binding_digest, read_json, save
from pacbench.judging.grade import GradedClaim, UnusableJudgeResponse
from pacbench.model_calls import ModelOutput, strict_json

AUTHORED_FACT_PROTOCOL = 'authored-fact-choices-v1'
FACT_TOKEN_LIMIT = 2048


def uses_authored_facts(policy):
    return (policy or {}).get('judge_protocol') == AUTHORED_FACT_PROTOCOL

INSTRUCTION = (
    'Grade only the latest answer in the question’s context. For each listed fact return yes if the answer conveys it, '
    'wrong if the answer contradicts it, or missing if it is omitted or unknown. Accept paraphrases and direct yes/no answers. '
    'Match each detail to the right event and date. Return only {"grades":[...]} in fact order.'
)
VERDICTS = {'yes': 'correct', 'wrong': 'misrepresented', 'missing': 'missed'}
REFERENCE_INSTRUCTION = (
    'Compare the candidate answer with the reference answer. For each required fact choose one label. '
    '"yes" means the candidate gives the same information, even in different words. '
    '"wrong" means the candidate gives a conflicting value for that detail of that event. '
    '"missing" means the candidate leaves it out or says it is unknown. '
    'A short yes or no answers the question as phrased. Only the candidate earns credit. '
    'Example: for a day and time of Thursday at noon, "Thursday" gets ["yes","missing"] '
    'and "Thursday at one" gets ["yes","wrong"]. Return only {"grades":[...]} in fact order.'
)
CHOICE_INSTRUCTION = (
    'Read the reply to check. For each field select the option describing what the reply actually says. '
    'A short direct answer can be enough. If the reply gives no value for a field or says it doesn\'t know, '
    'select the no-answer option for that field. Never copy an unstated value from the reference. Return the fields as JSON.'
)


def fact_response_format(count, choices=None):
    """Constrain the model to one allowed label per authored fact."""
    if choices is not None:
        fields = {rule['id']: {'type': 'string', 'enum': [rule[v] for v in VERDICTS]} for rule in choices}
        if len(choices) != count or len(fields) != count:
            raise ValueError('Each fact needs its own field')
        schema = {'type': 'object', 'additionalProperties': False, 'required': list(fields), 'properties': fields}
        return {'type': 'json_schema', 'json_schema': {'name': 'answer_fields', 'strict': True, 'schema': schema}}
    grades = {'type': 'array', 'minItems': count, 'maxItems': count,
              'items': {'type': 'string', 'enum': list(VERDICTS)}}
    schema = {'type': 'object', 'additionalProperties': False, 'required': ['grades'],
              'properties': {'grades': grades}}
    return {'type': 'json_schema', 'json_schema': {'name': 'fact_verdicts', 'strict': True, 'schema': schema}}


def fact_prompt(question, answer, facts, *, scope='', question_at=None, reference_answer=None, choices=None):
    if not facts or not all(isinstance(s, str) and s.strip() for s in (question, answer, *facts, *facts.values())):
        raise ValueError('A question, a received answer and named facts are required')
    if reference_answer is not None and not (isinstance(reference_answer, str) and reference_answer.strip()):
        raise ValueError('The reference answer must be nonempty text')
    context = {}
    if question_at is not None:
        local = datetime.fromisoformat(question_at)
        if local.utcoffset() is None:
            raise ValueError('The question time requires its local UTC offset')
        context['asked_on'] = local.strftime('%A %Y-%m-%d')
    if scope:
        context['context'] = scope
    if choices is not None:
        if reference_answer is None or len(choices) != len(facts) or len({r['id'] for r in choices}) != len(facts):
            raise ValueError('Authored choices need a reference answer and a field for each fact')
        data = {'user_question': question, 'reference_answer': reference_answer, 'reply_to_check': answer,
                'questions_about_the_reply': {rule['id']: {'question': rule['ask'], 'options': [rule[v] for v in VERDICTS]}
                                              for rule in choices}, **context}
        instruction = CHOICE_INSTRUCTION
    elif reference_answer is not None:
        data = {'question': question, 'reference_answer': reference_answer, **context,
                'facts': list(facts.values()), 'candidate_answer': answer}
        instruction = REFERENCE_INSTRUCTION
    else:
        data = {'question': question, 'answer': answer, **context, 'facts': list(facts.values())}
        instruction = INSTRUCTION
    return instruction + '\n' + json.dumps(data, ensure_ascii=False)


def fact_selections(response, facts, choices):
    try:
        result = strict_json(response.text if isinstance(response, ModelOutput) else response)
        if choices is not None:
            if not isinstance(result, dict) or set(result) != {rule['id'] for rule in choices}:
                raise ValueError('Expected one selection per authored field')
            selected = []
            for ident, rule in zip(facts, choices, strict=True):
                option = result[rule['id']]
                verdict = {rule[label]: value for label, value in VERDICTS.items()}[option]
                selected.append(GradedClaim(ident, verdict, option))
            return selected
        rows = result['grades']
        if set(result) != {'grades'} or not isinstance(rows, list) or len(rows) != len(facts):
            raise ValueError('Expected one grade for each fact')
        return [GradedClaim(ident, VERDICTS[label], label) for ident, label in zip(facts, rows)]
    except (KeyError, TypeError, ValueError) as error:
        raise UnusableJudgeResponse('Invalid fact-check reply') from error


def grade_facts(question, answer, facts, generate, *, choices=None, **context):
    """Call the calibration judge once and keep the original fact IDs."""
    prompt = fact_prompt(question, answer, facts, choices=choices, **context)
    return {c.id: c.verdict for c in fact_selections(generate(prompt), facts, choices)}


def authored_grade(row, contract, answer, judgment_path, model_dir, *, generate=None):
    """Record a native fact judgment, or replay it from this run's model receipt."""
    facts = {c.id: c.statement for c in contract.claims}
    choices = row['judge_choices']
    prompt = fact_prompt(contract.question, answer, facts, question_at=row['at'],
                         reference_answer=row['expect'], choices=choices)
    schema = fact_response_format(len(facts), choices)
    if generate is not None:
        if judgment_path.exists():
            raise FileExistsError(f'Judgment already exists: {judgment_path}')
        output = generate(prompt, response_format=schema, max_tokens=FACT_TOKEN_LIMIT)
        if not isinstance(output, ModelOutput) or Path(output.record_path).parent.resolve() != model_dir.resolve():
            raise ValueError('Authored judgment needs a model receipt from this run')
        name = Path(output.record_path).name
    else:
        judgment = read_json(judgment_path)
        name = judgment.get('model_call')
    if not isinstance(name, str) or Path(name).name != name or not name.endswith('.json'):
        raise ValueError('Invalid authored judgment receipt name')
    path = model_dir / name
    if path.is_symlink():
        raise ValueError('Authored judgment receipt must be a run file')
    call = read_json(path)
    expected = {'checkpoint': row['id'], 'judge_protocol': AUTHORED_FACT_PROTOCOL,
                'question': contract.question, 'answer': answer, 'response': call['text'],
                'model_call': name, 'model_call_hash': binding_digest(call)}
    if generate is None:
        if judgment != expected:
            raise ValueError('Authored judgment differs from the answer or model receipt')
    else:
        if output.text != call['text']:
            raise ValueError('Returned answer differs from the model receipt')
        save(judgment_path, expected)
    request = call['request']
    if (call['status'] != 'ok' or request.get('messages') != [{'role': 'user', 'content': prompt}]
            or request.get('response_format') != schema or request.get('max_tokens') != FACT_TOKEN_LIMIT):
        raise ValueError('Model request differs from the frozen fact questions or output format')
    completion, = call['response']['choices']
    if completion['message']['content'] != call['text']:
        raise ValueError('Model response and receipt text differ')
    if completion.get('finish_reason') != 'stop' or completion['message'].get('refusal'):
        raise UnusableJudgeResponse('The judge did not finish the fact check')
    slots = fact_selections(call['text'], facts, choices)
    return {'judge_protocol': AUTHORED_FACT_PROTOCOL,
            **{v: sum(c.verdict == v for c in slots) for v in VERDICTS.values()}, 'claims': [vars(c) for c in slots]}


def audit_authored_grade(row, contract, answer, item, directory, model_dir):
    """Verify a scored reply or preserve a genuinely unusable judgment as ungraded."""
    if (item.get('contract_hash') != contract.contract_hash or item.get('at') != row['at']
            or any(k in item for k in ('recovery', 'interaction'))
            or any((directory / name).exists() for name in ('followups', 'behavior.json', 'judgment-attempts'))):
        raise ValueError('Unexpected contract, recovery or interaction for a scripted fact check')
    judgment = directory / 'judgment.json'
    grade = None
    if judgment.exists():
        try:
            grade = authored_grade(row, contract, answer, judgment, model_dir)
        except UnusableJudgeResponse:
            if item['state'] != 'ungraded':
                raise
    grade_path = directory / 'grade.json'
    if (grade is not None) != (item['state'] == 'diagnostic') or grade_path.exists() != (grade is not None):
        raise ValueError('Authored grade coverage differs from its model receipt')
    if grade is not None and (item.get('judge_protocol') != AUTHORED_FACT_PROTOCOL or read_json(grade_path) != grade
            or item['verdict'] != ('pass' if grade['correct'] == len(contract.claims) else 'fail')):
        raise ValueError('Authored fact score differs from the selected options')
