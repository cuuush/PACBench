"""Check one answer against the ordered facts an author froze for its question."""
import json
from datetime import datetime

from pacbench.judging.grade import UnusableJudgeResponse
from pacbench.model_calls import ModelOutput, strict_json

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


def grade_facts(question, answer, facts, generate, *, scope='', question_at=None, reference_answer=None, choices=None):
    """Call the judge once and return the semantic verdict keyed by the original fact ID."""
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
    response = generate(instruction + '\n' + json.dumps(data, ensure_ascii=False))
    try:
        result = strict_json(response.text if isinstance(response, ModelOutput) else response)
        if choices is not None:
            if not isinstance(result, dict) or set(result) != {rule['id'] for rule in choices}:
                raise ValueError('Expected one selection per authored field')
            return {ident: {rule[v]: VERDICTS[v] for v in VERDICTS}[result[rule['id']]]
                    for ident, rule in zip(facts, choices, strict=True)}
        rows = result['grades']
        if set(result) != {'grades'} or not isinstance(rows, list) or len(rows) != len(facts):
            raise ValueError('Expected one grade for each fact')
        return {ident: VERDICTS[label] for ident, label in zip(facts, rows)}
    except (KeyError, TypeError, ValueError) as error:
        raise UnusableJudgeResponse('Invalid fact-check reply') from error
