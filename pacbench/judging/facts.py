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


def fact_response_format(count):
    """Constrain the model to one allowed label per authored fact."""
    grades = {'type': 'array', 'minItems': count, 'maxItems': count,
              'items': {'type': 'string', 'enum': list(VERDICTS)}}
    schema = {'type': 'object', 'additionalProperties': False, 'required': ['grades'],
              'properties': {'grades': grades}}
    return {'type': 'json_schema', 'json_schema': {'name': 'fact_verdicts', 'strict': True, 'schema': schema}}


def grade_facts(question, answer, facts, generate, *, scope='', question_at=None, reference_answer=None):
    """Call the judge once and return the semantic verdict keyed by the original fact ID."""
    if not facts or not all(isinstance(s, str) and s.strip() for s in (question, answer, *facts, *facts.values())):
        raise ValueError('A question, a received answer and named facts are required')
    data = {'question': question}
    if reference_answer is None:
        data['answer'] = answer
    elif isinstance(reference_answer, str) and reference_answer.strip():
        data['reference_answer'] = reference_answer
    else:
        raise ValueError('The reference answer must be nonempty text')
    if question_at is not None:
        local = datetime.fromisoformat(question_at)
        if local.utcoffset() is None:
            raise ValueError('The question time requires its local UTC offset')
        data['asked_on'] = local.strftime('%A %Y-%m-%d')
    if scope:
        data['context'] = scope
    data['facts'] = list(facts.values())
    if reference_answer is not None:
        data['candidate_answer'] = answer
    instruction = REFERENCE_INSTRUCTION if reference_answer is not None else INSTRUCTION
    response = generate(instruction + '\n' + json.dumps(data, ensure_ascii=False))
    try:
        result = strict_json(response.text if isinstance(response, ModelOutput) else response)
        rows = result['grades']
        if set(result) != {'grades'} or not isinstance(rows, list) or len(rows) != len(facts):
            raise ValueError('Expected one grade for each fact')
        return {ident: VERDICTS[label] for ident, label in zip(facts, rows)}
    except (KeyError, TypeError, ValueError) as error:
        raise UnusableJudgeResponse('Invalid fact-check reply') from error
