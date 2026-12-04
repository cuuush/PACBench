"""Check one answer against the ordered facts an author froze for its question."""
import json
from datetime import datetime

from pacbench.judging.grade import UnusableJudgeResponse
from pacbench.judging.paired import strict_json
from pacbench.model_calls import ModelOutput

INSTRUCTION = (
    'Grade only the latest answer in the question’s context. For each listed fact return yes if the answer conveys it, '
    'wrong if the answer contradicts it, or missing if it is omitted or unknown. Accept paraphrases and direct yes/no answers. '
    'Match each detail to the right event and date. Return only {"grades":[...]} in fact order.'
)
VERDICTS = {'yes': 'correct', 'wrong': 'misrepresented', 'missing': 'missed'}


def grade_facts(question, answer, facts, generate, *, scope='', question_at=None):
    """Call the judge once and return the semantic verdict keyed by the original fact ID."""
    if not facts or not all(isinstance(s, str) and s.strip() for s in (question, answer, *facts, *facts.values())):
        raise ValueError('A question, a received answer and named facts are required')
    data = {'question': question, 'answer': answer}
    if question_at is not None:
        local = datetime.fromisoformat(question_at)
        if local.utcoffset() is None:
            raise ValueError('The question time requires its local UTC offset')
        data['asked_on'] = local.strftime('%A %Y-%m-%d')
    if scope:
        data['context'] = scope
    data['facts'] = list(facts.values())
    response = generate(INSTRUCTION + '\n' + json.dumps(data, ensure_ascii=False))
    try:
        result = strict_json(response.text if isinstance(response, ModelOutput) else response)
        rows = result['grades']
        if set(result) != {'grades'} or not isinstance(rows, list) or len(rows) != len(facts):
            raise ValueError('Expected one grade for each fact')
        return {ident: VERDICTS[label] for ident, label in zip(facts, rows)}
    except (KeyError, TypeError, ValueError) as error:
        raise UnusableJudgeResponse('Invalid fact-check reply') from error
