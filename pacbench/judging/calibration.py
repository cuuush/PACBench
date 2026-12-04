"""Try an author's example answers against the judge before running a provider."""
import argparse
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from pacbench.corpus.evaluation import resolve_checks
from pacbench.corpus.prepare import local_clock, normalize_week
from pacbench.corpus.sources import read_spec
from pacbench.evidence_store import binding_digest, read_json, save
from pacbench.gateway_client import cli_inference_route, client_settings
from pacbench.judging.facts import FACT_TOKEN_LIMIT, VERDICTS, fact_response_format, grade_facts
from pacbench.judging.grade import UnusableJudgeResponse
from pacbench.model_calls import ModelClient
from pacbench.openrouter_route import ENDPOINT, MODEL


def examples(spec, week_start=None, *, question_id=None):
    week = normalize_week(spec, week_start)
    timezone = week.get('timezone', 'America/New_York')
    first = local_clock(week['question_at'], ZoneInfo(timezone) if timezone else None)
    checks = resolve_checks(week, first.isoformat(), timezone)['checks']
    cases = []
    for row, authored in zip(checks, week['checks'], strict=True):
        if question_id is not None and row['id'] != question_id:
            continue
        facts = row['facts']
        if not facts or not isinstance(row.get('expect'), str) or not row['expect'].strip():
            raise ValueError(f"{row['id']} needs an example answer in expect and its required facts")
        variants = authored.get('examples', [])
        if not isinstance(variants, list):
            raise ValueError(f"{row['id']} examples must be a list")
        answers = {}
        for example in [{'answer': row['expect'], 'grades': ['yes'] * len(facts)}, *variants]:
            if (not isinstance(example, dict) or set(example) != {'answer', 'grades'} or
                    not isinstance(example['answer'], str) or not example['answer'].strip() or
                    not isinstance(example['grades'], list) or len(example['grades']) != len(facts) or
                    any(not isinstance(label, str) or label not in VERDICTS for label in example['grades'])):
                raise ValueError(f"{row['id']} needs an answer and one yes, wrong or missing per fact")
            answer, grades = example['answer'], example['grades']
            if answers.setdefault(answer, grades) != grades:
                raise ValueError(f"{row['id']} assigns conflicting grades to the reply {answer!r}")
        for answer, grades in answers.items():
            cases.append({'question_id': row['id'], 'question': row['prompt'], 'at': row['at'],
                          'reference': row['expect'], 'facts': facts, 'answer': answer,
                          **({'choices': row['judge_choices']} if 'judge_choices' in row else {}),
                          'expected': grades})
    if not cases:
        if question_id is not None:
            raise ValueError(f'Unknown calibration question {question_id!r}')
        raise ValueError('The spec has no questions to calibrate')
    return cases


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('spec', type=Path)
    parser.add_argument('--week-start')
    parser.add_argument('--question', metavar='ID', help='show and test the examples for one question')
    parser.add_argument('--output', type=Path, help='new directory for examples and results')
    parser.add_argument('--budget-usd', help='test the examples using a bounded OpenRouter session')
    parser.add_argument('--reasoning', choices=('none', 'low'), default='low', help='reasoning effort for the calibration judge (default: low)')
    args = parser.parse_args(argv)
    try:
        cases = examples(read_spec(args.spec), args.week_start, question_id=args.question)
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.error(str(error))
    output = args.output or Path('artifacts/calibrations') / f'{args.spec.stem}-{uuid4().hex}'
    plan = {'spec': str(args.spec), 'cases': cases, 'cases_hash': binding_digest(cases)}
    covered = {}
    for case in cases:
        for index, grade in enumerate(case['expected']):
            covered.setdefault((case['question_id'], index), set()).add(grade)
    complete = sum(len(labels) == len(VERDICTS) for labels in covered.values())
    print(f'{complete}/{len(covered)} facts have examples for yes, wrong and missing.')
    if args.question:
        first = cases[0]
        print(first['question'])
        print(f"Reference answer — {first['reference']}  [{', '.join(first['expected'])}]")
        for index, fact in enumerate(first['facts']):
            missing = [v for v in VERDICTS if v not in covered[args.question, index]]
            gap = f" (no example for {', '.join(missing)})" if missing else ''
            print(f'  {index + 1}. {fact}{gap}')
            if 'choices' in first:
                field = first['choices'][index]
                print(f"     {field['ask']}")
                print('     ' + ' | '.join(f'{label} = {field[label]}' for label in VERDICTS))
        for case in cases[1:]:
            print(f"  {case['answer']}  [{', '.join(case['expected'])}]")
    if args.budget_usd is None:
        output.mkdir(parents=True, exist_ok=False)
        save(output / 'examples.json', plan)
        print(f"{len(cases)} example answers in {output / 'examples.json'}")
        return 0
    with cli_inference_route(parser, output, args.budget_usd):
        output.mkdir(parents=True, exist_ok=False)
        save(output / 'examples.json', plan)
        base, token = client_settings('pacbench-judge')
        judge = ModelClient(key=token, model=MODEL, record_dir=output / 'model-calls',
                            url=base + '/chat/completions', max_tokens=FACT_TOKEN_LIMIT,
                            reasoning_effort=args.reasoning, max_attempts=1)
        rows = []
        report = {'state': 'running', 'cases_hash': plan['cases_hash'], 'model': MODEL,
                  'endpoint': ENDPOINT, 'reasoning_effort': args.reasoning, 'results': rows}
        try:
            for case in cases:
                result = {'question_id': case['question_id'], 'actual': None}
                def generate(prompt):
                    response = judge.complete([{'role': 'user', 'content': prompt}],
                                              response_format=fact_response_format(len(case['facts']), case.get('choices')))
                    path = Path(response.record_path)
                    result['receipt'] = str(path.relative_to(output))
                    if read_json(path)['response']['choices'][0]['finish_reason'] != 'stop':
                        raise UnusableJudgeResponse('The model did not finish its answer')
                    return response
                facts = {str(index): fact for index, fact in enumerate(case['facts'])}
                try:
                    grades = grade_facts(case['question'], case['answer'], facts, generate, question_at=case['at'],
                                        reference_answer=case['reference'], choices=case.get('choices'))
                    result['actual'] = list(grades.values())
                except UnusableJudgeResponse as error:
                    result['error'] = str(error)
                expected = [VERDICTS[label] for label in case['expected']]
                result['matched'] = result['actual'] == expected
                if not result['matched']:
                    print(f"{case['question_id']} — {case['answer']}")
                    if result['actual'] is None:
                        print(f"  Ungraded — {result['error']}")
                    else:
                        for fact, want, got in zip(case['facts'], expected, result['actual'], strict=True):
                            if want != got:
                                print(f'  {fact} Expected {want}, judge returned {got}.')
                rows.append(result)
        except (OSError, RuntimeError) as error:
            report['error'] = str(error)
        finally:
            report['state'] = ('interrupted' if len(rows) != len(cases) else
                               'pass' if all(r['matched'] for r in rows) else 'fail')
            save(output / 'summary.json', report)
    print(f"{len(rows)}/{len(cases)} examples graded, {sum(r['matched'] for r in rows)} matched. "
          f"{output / 'summary.json'}")
    return int(report['state'] != 'pass')
