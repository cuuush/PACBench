"""Generic prompt/fact sequences, without event slots."""
from __future__ import annotations

import json
import re
from datetime import datetime
from functools import cache
from pathlib import Path
from threading import Lock
from zoneinfo import ZoneInfo

from pacbench.corpus.contract import (
    AUTHORING_VERSION,
    BEHAVIOR_REVIEW_VERSION,
    EVIDENCE_VERSION,
    build_contract,
    load_contract_document,
)
from pacbench.evidence_store import binding_digest as digest
from pacbench.evidence_store import read_json, save
from pacbench.gateway_client import ModelAccessBlocked, SpendingBlocked
from pacbench.judging.facts import uses_authored_facts
from pacbench.judging.recovery import freeze_policy, load_questions


def author_fact_choices(row):
    """Keep each private reading question attached to its source-backed factual claim."""
    facts = row.get('facts')
    if 'judge_choices' in row:
        choices = row['judge_choices']
        if (not isinstance(choices, list) or not isinstance(facts, list) or not facts or len(choices) != len(facts)
                or any(not isinstance(c, dict) or 'fact' in c for c in choices)):
            raise ValueError(f"{row.get('id')} needs one set of choices for each fact")
        facts = [{**choice, 'fact': fact} for choice, fact in zip(choices, facts)]
    elif not isinstance(facts, list) or not any(isinstance(f, dict) for f in facts):
        return row
    if not isinstance(row.get('expect'), str) or not row['expect'].strip():
        raise ValueError(f"{row.get('id')} needs a reference answer for its judge choices")
    choices = []
    ids = set()
    for fact in facts:
        if (not isinstance(fact, dict) or set(fact) != {'id', 'fact', 'ask', 'yes', 'wrong', 'missing'} or
                not all(isinstance(v, str) and v.strip() for v in fact.values()) or
                not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', fact['id']) or fact['id'] in ids or
                len({' '.join(fact[k].split()).casefold() for k in ('yes', 'wrong', 'missing')}) != 3):
            raise ValueError(f"{row.get('id')} needs a unique field and three distinct choices for each fact")
        ids.add(fact['id'])
        choices.append({k: fact[k] for k in ('id', 'ask', 'yes', 'wrong', 'missing')})
    return {**row, 'facts': [f['fact'] for f in facts], 'judge_choices': choices}


def resolve_checks(spec, question_at, timezone):
    checks = spec.get('checks')
    modes = {'evaluation_context': spec.get('evaluation_context', 'shared')}
    if modes['evaluation_context'] not in ('shared', 'isolated'):
        raise ValueError('context must be shared or isolated')
    if checks is None or checks == []:
        return {**modes, 'checks': []}
    if not isinstance(checks, list) or not 1 <= len(checks) <= 10000:
        raise ValueError('checks must contain 1–10000 evaluation turns')
    result, ids = [], set()
    previous = datetime.fromisoformat(question_at)
    for row in checks:
        if not isinstance(row, dict):
            raise ValueError('each check must be an object')
        row = author_fact_choices(row)
        cid, prompt, facts = row.get('id'), row.get('prompt'), row.get('facts',[])
        expect=row.get('expect')
        if (not isinstance(cid, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', cid) or cid in ids or
                not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 4000 or
                not isinstance(facts, list) or not (1 <= len(facts) <= 50 or facts==[] and isinstance(expect,str) and expect.strip()) or
                any(not isinstance(f, str) or not f.strip() for f in facts)):
            raise ValueError('check needs a unique safe id, prompt, and expected fact list')
        from pacbench.corpus.prepare import local_clock
        at = local_clock(row.get('at') or question_at, ZoneInfo(timezone) if timezone else None)
        if at.utcoffset() is None:
            raise ValueError('Evaluation clocks require a timezone')
        if at < previous:
            raise ValueError('evaluation turns must follow the first question in time order')
        previous = at
        extra={k:row[k] for k in ('session','kind','trigger','depends_on','requires','expect','judge_choices') if k in row}
        if extra.get('kind','recall') not in ('recall','behavior'):raise ValueError('Unknown assistant turn kind')
        if 'session' in extra and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}',extra['session']):raise ValueError('Unsafe session id')
        if extra.get('trigger','always') not in ('always','clarification'):raise ValueError('Unknown turn trigger')
        if 'depends_on' in extra and extra['depends_on'] not in ids:raise ValueError('Turn dependency must precede it')
        if 'requires' in extra:
            required=extra['requires']
            if (not isinstance(required,list) or any(not isinstance(r,str) or r not in ids for r in required)
                    or len(set(required))!=len(required)):
                raise ValueError('Required turns must be unique preceding turn ids')
        if extra.get('trigger')=='clarification' and 'depends_on' not in extra:raise ValueError('Conditional reply needs depends_on')
        ids.add(cid)
        result.append({'id': cid, 'prompt': prompt.strip(), 'facts': facts,
                       'at': at.isoformat(timespec='seconds'),**extra})
    return {**modes, 'checks': result}


def visible_messages(messages, at):
    clock = datetime.fromisoformat(at)
    return [m for m in messages if datetime.fromisoformat(m['collected_at']) <= clock]


def public_prompt_evidence(row, context, structured_sessions):
    session = (row.get('session') or ('shared' if context == 'shared' else row['id'])
               ) if structured_sessions else row.get('session', 'shared')
    return {'source_id': 'assistant-user:' + row['id'], 'written_at': row['at'],
            **({'channel': 'assistant', 'thread': session} if structured_sessions else {}),
            'sender': 'Me', 'text': f"[assistant session {session}] {row['prompt']}"}


def contract_evidence(messages, checks, current, context='shared', *, structured_sessions=True):
    available=visible_messages(messages,current['at'])
    if not any('session' in c or c.get('kind')=='behavior' for c in checks):return available
    # Planned public user instructions establish intended state, never an
    # invented successful assistant reply. This evidence is judge-only.
    for row in checks:
        available.append(public_prompt_evidence(row, context, structured_sessions))
        if row['id']==current['id']:break
    return available



def judge_evidence(root, messages, resolved, row, context, *, diagnostic_version='answer-visible-evidence-v1'):
    """Reconstruct the exact frozen evidence semantics for this check's judge."""
    document = read_json(root / 'evaluations' / row['id'] / 'contract.json')
    available = contract_evidence(messages, resolved['checks'], row, context,
        structured_sessions=document.get('evidence_version') == EVIDENCE_VERSION)
    return source_evidence(available, diagnostic_version)


def indexed_judge_evidence(root, messages, resolved, evaluations, context, version):
    """Resolve only the frozen citations used by the judge, once across providers."""
    sources = {m['source_id']: m for m in messages}
    checks = resolved['checks']
    prompts = {}
    if any('session' in c or c.get('kind') == 'behavior' for c in checks):
        prompts = {r['id']: (i, r) for i, r in enumerate(checks)}
    by_check = {}
    for number, (row, contract, _) in enumerate(evaluations):
        now = datetime.fromisoformat(row['at'])
        cited = dict.fromkeys(e for c in contract.claims for e in c.evidence)
        available = []
        structured = None
        for identifier in cited:
            message = sources.get(identifier)
            if message and datetime.fromisoformat(message['collected_at']) <= now:
                available.append(message)
            if identifier.startswith('assistant-user:') and identifier.removeprefix('assistant-user:') in prompts:
                i, prior = prompts[identifier.removeprefix('assistant-user:')]
                if i > number:
                    continue
                if structured is None:
                    document = read_json(root / 'evaluations' / row['id'] / 'contract.json')
                    structured = document.get('evidence_version') == EVIDENCE_VERSION
                available.append(public_prompt_evidence(prior, context, structured))
        by_check[row['id']] = source_evidence(available, version)
    return by_check


def evidence_for_checks(root, messages, resolved, evaluations, context, version):
    """Build the shared citation index when the first grade actually needs it."""
    if version is None:
        return None
    lock = Lock()
    @cache
    def index():
        return indexed_judge_evidence(root, messages, resolved, evaluations, context, version)
    def lookup(row):
        with lock:
            return index()[row['id']]
    return lookup


def source_evidence(messages, diagnostic_version):
    if diagnostic_version == 'answer-visible-evidence-v1':
        return {m['source_id']: m['text'] for m in messages}
    if diagnostic_version != 'answer-visible-evidence-v2':
        raise ValueError('Unsupported evidence diagnostic protocol')
    return {m['source_id']: json.dumps({k: m[k] for k in ('sender', 'written_at', 'channel', 'thread', 'text') if k in m}, ensure_ascii=False, sort_keys=True) for m in messages}


def scripted_fact_checks(checks):
    # A conditional reply needs its parent's interaction classification.
    parents = {r['depends_on'] for r in checks if r.get('trigger') == 'clarification'}
    return {r['id'] for r in checks if r.get('judge_choices') and r.get('kind') != 'behavior'} - parents


def freeze_evaluations(resolved, messages, target, model, root, *, resume=False, generate=None):
    rows,errors = [],[]
    scripted = scripted_fact_checks(resolved['checks'])
    conditional = {r['id'] for r in resolved['checks'] if r.get('trigger') == 'clarification'}
    for check in resolved['checks']:
        path = root / 'evaluations' / check['id']
        available = contract_evidence(messages,resolved['checks'],check,resolved.get('evaluation_context','shared'))
        if not available:raise ValueError('Evaluation has no available source messages')
        try:
            contract = None
            contract_path = path / 'contract.json'
            if resume and contract_path.exists():
                try:
                    cached, document = load_contract_document(contract_path)
                    if (document.get('authoring_version') == AUTHORING_VERSION and
                            (check.get('kind')!='behavior' or document.get('behavior_review_version')==BEHAVIOR_REVIEW_VERSION) and
                            document.get('evidence_version') == EVIDENCE_VERSION and
                            cached.evidence_hash == digest(available) and
                            cached.question == check['prompt'] and
                            document.get('question_at') == check['at'] and
                            document.get('test_intent') == (check.get('expect') or check['prompt']) and
                            document.get('kind', 'recall') == check.get('kind', 'recall') and
                            document.get('author_fact_count') == len(check['facts']) and
                            (not check['facts'] or [c.statement for c in cached.claims] == check['facts']) and
                            all(document.get('question_review', {}).get(k) is True
                                for k in ('safe', 'faithful', 'elicits_all'))):
                        contract = cached
                except (ValueError, KeyError, TypeError):
                    pass  # Invalid cached contracts are reviewed again, never accepted.
            if contract is None:
                contract_path.unlink(missing_ok=True)
                (path / 'followup-plan.json').unlink(missing_ok=True)
                contract = build_contract(scene='Available source dialogue', test_intent=check.get('expect') or check['prompt'],
                    observations=available, author_facts=tuple(check['facts']), generate=generate or model,
                    verify=model, question_generate=model, output_path=contract_path,
                    user_question=check['prompt'], question_at=check['at'],behavior=check.get('kind')=='behavior')
        except (SpendingBlocked,ModelAccessBlocked) as exc:
            errors.append({'id':check['id'],'reason':str(exc),'remaining_checks':'not attempted after terminal inference refusal'})
            save(root/'evaluation-errors.json',errors)
            break
        except Exception as exc:
            errors.append({'id':check['id'],'reason':f'{type(exc).__name__}: {exc}'})
            save(root/'evaluation-errors.json',errors)
            continue
        policy = freeze_policy(contract, path / 'followup-plan.json', scripted=check['id'] in scripted)
        requires=sorted(set(check.get('requires',[])) | {e.split(':',1)[1] for c in contract.claims for e in c.evidence
                         if e.startswith('assistant-user:') and e.split(':',1)[1] in conditional and e!='assistant-user:'+check['id']})
        rows.append({'id': check['id'], 'at': check['at'], 'contract_hash': contract.contract_hash,
                     'policy_hash': policy['plan_hash'],**({'requires':requires} if requires else {}),
                     **{k:check[k] for k in ('session','kind','trigger','depends_on','expect','judge_choices') if k in check}})
    body = {'version': 1, 'context': resolved['evaluation_context'], 'checks': rows}
    if errors:body['errors']=errors
    plan = {**body, 'plan_hash': digest(body)}
    save(root / 'evaluation-plan.json', plan)
    return plan


def load_evaluations(root, messages, resolved, *, audit_review=None):
    validated = resolve_checks(resolved, resolved['question_at'], resolved.get('timezone', ''))
    if validated['checks'] != resolved['checks']:
        raise ValueError('evaluation spec not normalized')
    plan = json.loads((root / 'evaluation-plan.json').read_text())
    if plan.get('version') != 1 or plan.get('plan_hash') != digest({k:v for k,v in plan.items() if k != 'plan_hash'}):
        raise ValueError('evaluation plan hash/version mismatch')
    if (plan['context'] != resolved['evaluation_context'] or
            [r['id'] for r in plan['checks']] != [r['id'] for r in resolved['checks']]):
        raise ValueError('evaluation plan differs from frozen spec')
    loaded = []
    scripted = scripted_fact_checks(resolved['checks'])
    conditional = {r['id'] for r in resolved['checks'] if r.get('trigger') == 'clarification'}
    for row, spec in zip(plan['checks'], resolved['checks']):
        directory = root / 'evaluations' / row['id']
        c, document = load_contract_document(directory / 'contract.json')
        policy = load_questions(directory / 'followup-plan.json', c)
        if uses_authored_facts(policy) and row['id'] not in scripted:
            raise ValueError('Scripted fact grading requires authored choices and an independent factual question')
        evidence=contract_evidence(messages,resolved['checks'],spec,resolved.get('evaluation_context','shared'),
            structured_sessions=document.get('evidence_version')==EVIDENCE_VERSION)
        from pacbench.corpus.contract import review_observations
        reviewed_evidence=review_observations(root,document,evidence,spec)
        if (any(row.get(k)!=spec.get(k) for k in ('session','kind','trigger','depends_on','expect','judge_choices')) or
                c.contract_hash != row['contract_hash'] or c.evidence_hash != digest(reviewed_evidence) or
                policy['plan_hash'] != row['policy_hash'] or row['at'] != spec['at'] or
                c.question != spec['prompt'] or spec['facts'] and [x.statement for x in c.claims] != spec['facts'] or
                spec.get('expect') and document.get('test_intent')!=spec['expect'] or
                document.get('question_at') != row['at'] or document.get('question_review', {}).get('elicits_all') is not True):
            raise ValueError('evaluation contract, prompt, facts, clock or review mismatch')
        visible = {m['source_id'] for m in evidence}
        if any(not c.evidence or any(e not in visible for e in c.evidence) for c in c.claims):
            raise ValueError('evaluation cites unavailable evidence')
        requires=sorted(set(spec.get('requires',[])) | {e.split(':',1)[1] for claim in c.claims for e in claim.evidence
                         if e.startswith('assistant-user:') and e.split(':',1)[1] in conditional and e!='assistant-user:'+spec['id']})
        if row.get('requires',[])!=requires:raise ValueError('Conditional evidence dependency mismatch')
        if audit_review is not None:
            audit_review(document, evidence, spec)
        loaded.append((row, c, policy))
    return plan, loaded



def prepare_existing(source, spec, output, model, *, max_messages=3000, resume=False):
    """Freeze new questions against unchanged, previously verified dialogue."""
    import shutil

    from pacbench.corpus.audit import audit_prepared
    from pacbench.corpus.prepare import resolve_spec
    from pacbench.workflows.native_run import read_prepared
    messages, _, _ = read_prepared(source, max_messages)
    if set(spec) - {'checks', 'question_at', 'evaluation_context'}:
        raise ValueError('recheck spec may change only questions, clocks and context modes')
    original = json.loads((source / 'spec.json').read_text())
    if 'days' in original or 'weeks' in original:
        from pacbench.corpus.prepare import normalize_week
        original=normalize_week(original,json.loads((source/'resolved-spec.json').read_text())['week_start'])
    authored = {**original, **spec}
    for old in ('providers', 'prepare_only', 'exposure_context', 'exposure_delivery', 'maintenance_at'):
        authored.pop(old, None)
    _, target, resolved = resolve_spec(authored, output)
    if not resolved['checks']:
        raise ValueError('recheck requires checks')
    if resume:
        if (read_json(output/'spec.json') != authored or read_json(output/'resolved-spec.json') != resolved or
                (source/'bundle.json').read_bytes() != (output/'bundle.json').read_bytes() or
                read_json(output/'recheck-provenance.json')['original_contract_hash'] !=
                read_json(source/'contract.json')['contract_hash']):
            raise ValueError('Recheck resume requires unchanged source and questions')
        paths=[source/name for name in ('scenes.json','bundle-provenance.json') if (source/name).exists()]
        for folder in ('scene-verifications','model-calls'):paths.extend((source/folder).glob('*.json'))
        for path in paths:
            if read_json(path) != read_json(output/path.relative_to(source)):
                raise ValueError('Recheck resume source verification evidence changed')
        from pacbench.corpus.audit import audit_combined_contract_review
        for row in resolved['checks']:
            path=output/'evaluations'/row['id']/'contract.json'
            if not path.exists():continue
            _, document=load_contract_document(path)
            evidence=contract_evidence(messages,resolved['checks'],row,resolved['evaluation_context'],
                structured_sessions=document.get('evidence_version')==EVIDENCE_VERSION)
            if audit_combined_contract_review(output,document,evidence,row):
                raise ValueError('Recheck resume contract review evidence changed')
    else:
        output.mkdir(parents=True, exist_ok=False)
        for name in ('bundle.json', 'bundle-provenance.json', 'scenes.json', 'shared-text.json'):
            if (source / name).exists():
                shutil.copyfile(source / name, output / name)
        for name in ('scene-verifications', 'model-calls'):
            if (source / name).exists():
                shutil.copytree(source / name, output / name)
    save(output / 'spec.json', authored)
    save(output / 'resolved-spec.json', resolved)
    save(output / 'recheck-provenance.json', {'source': str(source.resolve()),
         'bundle_hash': json.loads((source / 'summary.json').read_text())['bundle_hash'],
         'original_contract_hash': read_json(source / 'contract.json')['contract_hash']})
    save(output/'summary.json',{'state':'rechecking','results':[]})
    plan = freeze_evaluations(resolved, messages, target, model, output,resume=resume)
    if plan.get('errors'):
        save(output/'summary.json',{'state':'blocked','results':[],'errors':plan['errors']})
        raise ValueError('New evaluation contracts are incomplete; inspect evaluation-errors.json')
    first = output / 'evaluations' / plan['checks'][-1]['id']
    for name in ('contract.json', 'followup-plan.json'):
        shutil.copyfile(first / name, output / name)
    from pacbench.corpus.review import VERSION as REVIEW_VERSION
    from pacbench.corpus.review import review_corpus
    if (output/'realism-review.json').exists():
        previous=read_json(output/'realism-review.json')
        save(output/'review-attempts'/(digest(previous)+'.json'),previous)
    try:review_corpus(messages,resolved,model,output)
    except Exception as exc:
        save(output/'summary.json',{'state':'blocked','results':[],'reason':type(exc).__name__})
        raise
    summary = {'state': 'prepared', 'results': [], 'evaluation_plan_hash': plan['plan_hash'],
        'corpus_review_version':REVIEW_VERSION,
        'bundle_hash': json.loads((source / 'summary.json').read_text())['bundle_hash'],
        'contract_hash': plan['checks'][-1]['contract_hash']}
    save(output / 'summary.json', summary)
    report = audit_prepared(output)
    save(output / 'run-audit.json', report)
    if report['state'] != 'pass':
        raise ValueError('new evaluation failed audit: ' + str(report['errors']))
    return summary


def main():
    import argparse

    from pacbench.gateway_client import (
        client_settings,
        load_driver,
        require_live_cost_boundary,
    )
    from pacbench.model_calls import ModelClient
    parser = argparse.ArgumentParser(description='Freeze new prompt/fact checks against existing verified dialogue.')
    parser.add_argument('--prepared', type=Path, required=True)
    parser.add_argument('--spec', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--max-messages',type=int,default=3000)
    parser.add_argument('--resume',action='store_true')
    args = parser.parse_args()
    require_live_cost_boundary()
    driver = load_driver()
    base, key = client_settings('pacbench-judge')
    judge = ModelClient(key=key, model=driver.model_id, url=base + '/chat/completions',
                        record_dir=args.output / 'model-calls')
    prepare_existing(args.prepared, json.loads(args.spec.read_text()), args.output, judge,
                     max_messages=args.max_messages,resume=args.resume)
    print(args.output)


if __name__ == '__main__':
    main()
