"""Prepare verified source messages and question contracts without provider execution."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pacbench.corpus.audit import audit_prepared
from pacbench.corpus.authoring import (
    SceneJudgeError,
    ScenePlan,
    SceneRealization,
    SceneRecord,
    build_scene_observations,
    judge_prompt,
    judge_scene,
    norm_thread,
    realize_scene,
    scene_spec,
    validate_participants,
)
from pacbench.corpus.contract import build_contract, load_contract
from pacbench.corpus.sources import CHANNELS, bundle_hash, read_spec, write_bundle
from pacbench.evidence_store import save
from pacbench.gateway_client import (
    GatewayConfigurationError,
    ModelAccessBlocked,
    SpendingBlocked,
    cli_inference_route,
    client_settings,
    load_driver,
)
from pacbench.judging.recovery import freeze_policy
from pacbench.model_calls import (
    GenerationError,
    ModelClient,
    ResponsesWriter,
    public_record,
)


def local_clock(value: str, zone: ZoneInfo | None) -> datetime:
    """Interpret an offset-free authored clock as local wall time for its day."""
    clock = datetime.fromisoformat(value)
    if zone is None:
        return clock
    if clock.tzinfo is not None:
        wall = clock.replace(tzinfo=None)
        valid_offsets = {wall.replace(tzinfo=zone, fold=fold).utcoffset()
                         for fold in (0, 1)}
        if clock.utcoffset() not in valid_offsets:
            raise ValueError(f"offset conflicts with local time zone: {value}")
        converted = clock.astimezone(zone)
        if converted.replace(tzinfo=None) != wall:
            raise ValueError(f"nonexistent local time: {value}")
        return converted
    clock = clock.replace(tzinfo=zone)
    # ZoneInfo silently permits nonexistent spring-forward wall times.
    if clock.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) != clock.replace(tzinfo=None):
        raise ValueError(f"nonexistent local time: {value}")
    if clock.replace(fold=0).utcoffset() != clock.replace(fold=1).utcoffset():
        raise ValueError(f"ambiguous local time: {value}")
    return clock

def resolve_spec(spec: dict, root: Path, *, week_start=None) -> tuple[list[ScenePlan], ScenePlan, dict]:
    """Fill operational clocks and identifiers without changing author prose."""
    spec = normalize_week(spec,week_start)
    rows = spec.get("scenes")
    if not isinstance(rows, list) or not rows:
        raise ValueError("experiment needs at least one scene")
    # New author specs derive chatter from scenes. Persist the resolved policy so
    # frozen manifests remain self-contained and old explicit modes stay stable.
    noise = spec.get('noise','authored')
    if noise not in ('low','medium','high','authored'):
        raise ValueError('noise must be low, medium, high or authored')
    if "facts" in spec and (not isinstance(spec["facts"], list) or
                            not spec["facts"] or
                            any(not isinstance(f, str) or not f.strip()
                                for f in spec["facts"])):
        raise ValueError("top-level facts must be nonempty prose assertions")
    timezone_name = spec.get("timezone", "America/New_York")
    if timezone_name and not isinstance(timezone_name, str):
        raise ValueError("timezone must be an IANA time zone name")
    try:
        zone = ZoneInfo(timezone_name) if timezone_name else None
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"unknown time zone: {timezone_name}") from exc
    seed = (local_clock(spec["question_at"], zone) - timedelta(days=1)
            if spec.get("question_at") else datetime.now(zone or timezone.utc))
    scenes = []
    counts = {}
    for row in rows:
        if row.get('messages') is not None:
            continue  # Exact source never shares a generated chat-volume target.
        key=(row.get('channel','text'),row.get('thread',row.get('id','')),str(row.get('at',row.get('window_start','')))[:10])
        counts[key]=counts.get(key,0)+1
    for index, authored in enumerate(rows, 1):
        row = dict(authored)
        # Omitted facts selects the new author-owned source protocol. Explicit
        # legacy facts (even []) retain the historical independent scene review.
        if row.get('messages') is not None and 'facts' not in row:
            row.setdefault('source_review', 'author-source-v1')
        if 'messages' in row and row['messages'] is None:
            raise ValueError('messages must be a nonempty list, not null')
        row['noise']=noise
        if 'message_range' not in row and noise != 'authored' and 'messages' not in row:
            if row.get('channel')=='email':row['message_range']=[2,6]
            elif noise=='low':row['message_range']=[2,12]
            else:
                if not row.get('participants'):raise ValueError('Chatty weeks require explicit chat participants')
                key=(row.get('channel','text'),row.get('thread',row.get('id','')),str(row.get('at',row.get('window_start','')))[:10])
                minimum,maximum=(20,40) if noise=='medium' else (600,800)
                row['messages_per_person']=[max(1,minimum//counts[key]),max(1,maximum//counts[key])]
                row['message_range']=[max(2,row['messages_per_person'][0]*len(row['participants'])),
                                      row['messages_per_person'][1]*len(row['participants'])]
                if noise=='high' and not row.get('window_end'):
                    # A noise level describes the whole day's conversation,
                    # not thousands of texts crammed into a 20 minute scene.
                    date=str(row.get('at',row.get('window_start','')))[:10]
                    if not date:raise ValueError('High noise needs an explicit source day')
                    row['window_end']=f'{date}T23:59:00'
                    # Respect authored clocks and the next scene in this chat.
                    start=str(row.get('at',row.get('window_start','')))
                    later=[r.get('at',r.get('window_start','')) for r in rows if
                        r.get('channel','text')==key[0] and r.get('thread',r.get('id',''))==key[1] and
                        str(r.get('at',r.get('window_start','')))[:10]==date and str(r.get('at',r.get('window_start','')))>start]
                    if later:row['window_end']=min(later)
        row.setdefault("id", f"scene-{index:02d}")
        if not row.get("at") and not row.get("window_start"):
            row["at"] = (seed.replace(hour=18, minute=0, second=0,
                                       microsecond=0) +
                         timedelta(minutes=21 * (index - 1))).isoformat(timespec="seconds")
        if zone:
            for field in ("at", "window_start", "window_end"):
                if row.get(field):
                    row[field] = local_clock(row[field], zone).isoformat(timespec="seconds")
            row["timezone"] = timezone_name
        scenes.append(ScenePlan(**row))
    if len({s.id for s in scenes}) != len(scenes):
        raise ValueError("scene IDs must be unique")
    for previous, current in zip(scenes, scenes[1:]):
        if datetime.fromisoformat(current.window_start) < datetime.fromisoformat(previous.window_start):
            raise ValueError("scenes must be authored in fictional time order")
    last_thread_end: dict[tuple[str, str], datetime] = {}
    for scene in scenes:
        key = (scene.channel, scene.thread)
        start = datetime.fromisoformat(scene.window_start)
        if key in last_thread_end and start < last_thread_end[key]:
            raise ValueError(f"overlapping windows in thread {scene.thread}")
        last_thread_end[key] = datetime.fromisoformat(scene.window_end)
    if spec.get("test_scene_id"):
        target = next((s for s in scenes if s.id == spec["test_scene_id"]), None)
        if target is None:
            raise ValueError("test_scene_id does not identify a scene")
    else:
        eligible = [s for s in scenes if s.facts or s.test_intent.strip()]
        if len(eligible) == 1:
            target = eligible[0]
        elif spec.get('checks'):
            # Independent checks supply their own evaluation expectations.
            target = scenes[-1]
        else:
            raise ValueError("choose one test scene when multiple scenes have facts or intent")
    if not target.facts and not target.test_intent.strip() and not spec.get('checks'):
        raise ValueError("test scene needs required facts or test intent")
    life_id = spec.get("id") or root.name
    latest = max(datetime.fromisoformat(s.window_end) for s in scenes)
    next_day = latest.date() + timedelta(days=1)
    default_question = (datetime.combine(next_day, time(hour=9), zone)
                        if zone else (latest + timedelta(days=1)).replace(
                            hour=9, minute=0, second=0, microsecond=0))
    question_at = local_clock(spec["question_at"], zone) if spec.get("question_at") else default_question
    question_at = question_at.isoformat(timespec="seconds")
    if not spec.get("checks") and datetime.fromisoformat(question_at) <= latest:
        raise ValueError("evaluation must follow the source scenes")
    if any(key in spec for key in ('providers', 'prepare_only', 'exposure_context', 'exposure_delivery', 'week_of', 'days')):
        raise ValueError("authoring specs contain scenes and evaluation checks; select providers in native_pilot")
    from pacbench.corpus.evaluation import resolve_checks
    checks = resolve_checks(spec, question_at, timezone_name)
    if checks['checks'] and datetime.fromisoformat(checks['checks'][-1]['at']) <= latest:
        raise ValueError('Final evaluation must follow all source scenes')
    ingestion_days = spec.get('ingestion_days')
    if ingestion_days is not None:
        days = sorted({datetime.fromisoformat(s.at).date() for s in scenes})
        if (type(ingestion_days) is not int or ingestion_days < 1 or
                len(days) != ingestion_days or (days[-1] - days[0]).days + 1 != ingestion_days):
            raise ValueError('ingestion_days must match contiguous source days')
        if any(datetime.fromisoformat(c['at']) <= latest for c in checks['checks']):
            raise ValueError('Daily-ingestion trials ask questions only after all sources')
    return scenes, target, {
        "id": life_id, "test_scene_id": target.id,
        "timezone": timezone_name,
        "question_at": question_at, "scenes": [scene_spec(s) for s in scenes],
        "noise": noise, "week": bool(spec.get('week')),
        **({'ingestion_days': ingestion_days} if ingestion_days is not None else {}),
        **({"week_start":spec["week_start"]} if "week_start" in spec else {}), **checks}


WEEKDAYS=('monday','tuesday','wednesday','thursday','friday','saturday','sunday')


def clock_on_day(day, value):
    """Human wall clocks belong to their containing weekday."""
    import re
    if not isinstance(value,str):raise ValueError('Time must be human-readable, such as 7:30 am or 8 pm')
    clock=re.sub(r'\s+','',value.lower())
    clock={'noon':'12pm','midnight':'12am'}.get(clock,clock)
    for fmt in ('%I:%M:%S%p','%I:%M%p','%I%p'):
        try:return datetime.combine(day,datetime.strptime(clock,fmt).time()).isoformat(timespec='seconds')
        except ValueError:pass
    raise ValueError(f'Invalid human time: {value!r}; use 7:30 am or 8 pm')


def normalize_week(spec, week_start=None):
    """Expand readable weekdays and reusable channels only at preparation time."""
    if 'days' not in spec and 'weeks' not in spec:return spec
    from pacbench.corpus.evaluation import author_fact_choices
    if 'days' in spec and 'weeks' in spec:raise ValueError('Use days or weeks, not both')
    if any(k in spec for k in ('scenes','checks','facts')):
        raise ValueError('Weeks use inline scene facts and turn expectations, without a top-level fact catalog')
    weeks=spec.get('weeks',[spec.get('days')]);channels=spec.get('channels', {})
    if not isinstance(weeks,list) or not weeks:raise ValueError('weeks must be a nonempty list of weekday maps')
    if any(not isinstance(days,dict) or set(days)!=set(WEEKDAYS) for days in weeks):
        raise ValueError('Week days must be monday through sunday')
    if not isinstance(channels,dict):raise ValueError('channels must be a map when supplied')
    allowed={'type','participants','name','subject'}
    for key,value in channels.items():
        if not isinstance(value,dict) or set(value)-allowed or not value.get('type') or not value.get('participants'):
            raise ValueError(f'Channel {key!r} needs type and participants, with an optional group name')
        if not isinstance(key,str) or not key or key != norm_thread(key):
            raise ValueError('Channel keys must be nonempty, stripped and lowercase')
        if value['type'] not in CHANNELS:
            raise ValueError(f'Unknown channel type: {value["type"]!r}')
        validate_participants(value['participants'])
        if value.get('name') and (not isinstance(value['name'],str) or len(value['participants'])<3):
            raise ValueError('Channel name requires an explicit group roster')
        if value.get('subject') and (value['type']!='email' or not isinstance(value['subject'],str)):
            raise ValueError('Channel subject requires an email channel')
    cast = spec.get('cast', {})
    if (not isinstance(cast, dict) or any(
            not isinstance(name, str) or not name.strip() or
            not isinstance(description, str) or not description.strip()
            for name, description in cast.items())):
        raise ValueError('Cast needs channel participant names and nonempty descriptions')
    from datetime import date
    week_start=week_start if week_start is not None else spec.get('week_start')
    monday=date.fromisoformat(week_start) if week_start else datetime.now(ZoneInfo(spec.get('timezone','America/New_York'))).date()
    if week_start and monday.weekday()!=0:raise ValueError('week-start must be a Monday')
    monday-=timedelta(days=monday.weekday())
    scenes,checks=[],[]
    threads={}
    for offset in range(7*len(weeks)):
        week_index,weekday_index=divmod(offset,7)
        weekday=WEEKDAYS[weekday_index]
        day=weeks[week_index][weekday];date=monday+timedelta(days=offset)
        if not isinstance(day,dict) or set(day)-{'scenes','conversations'}:raise ValueError(f'Invalid {weekday} section')
        for scene in day.get('scenes',[]):
            row=dict(scene);channel_id=row.pop('channel',None)
            if 'weeks' in spec:row['id']=f"w{week_index+1}-{row['id']}"
            if 'thread' not in row:
                if channel_id not in channels:raise ValueError(f'Unknown channel {channel_id!r}; supply a stable thread key')
                definition=channels[channel_id]
                if 'joins' in row:raise ValueError('joins requires a scene-local thread, not a fixed legacy channel')
                if 'participants' in row:raise ValueError('Legacy channels have fixed membership; use scene-local thread metadata for changing groups')
                row.update(channel=definition['type'],thread=channel_id,participants=list(definition['participants']),
                    chat_name=definition.get('name',''))
                if definition.get('subject'):row['email_subject']=definition['subject']
            else:
                tid=row['thread']
                if tid in channels:raise ValueError('Do not mix legacy channel and scene-local thread membership for the same key')
                if not isinstance(tid,str) or not tid or tid!=norm_thread(tid):raise ValueError('thread must be a stripped lowercase stable key')
                prior=threads.get(tid)
                kind=row.pop('type', channel_id or (prior['type'] if prior else 'imessage'))
                subject=row.pop('subject',prior['subject'] if prior else '')
                name=row.pop('name',prior['name'] if prior else '')
                if kind not in CHANNELS:raise ValueError('Unknown scene source type')
                if prior and (kind,subject,name)!=(prior['type'],prior['subject'],prior['name']):
                    raise ValueError('A thread cannot change source type, name or email subject; use a separate thread key')
                local=row.pop('participants',None)
                if local is not None:validate_participants(local)
                roster=list(prior['participants']) if prior else ['Me']
                joins=row.pop('joins',[])
                if (not isinstance(joins,list) or any(not isinstance(p,str) or not p.strip() or p!=p.strip() for p in joins) or
                        len(set(joins))!=len(joins) or any(p in roster for p in joins)):
                    raise ValueError('joins must list distinct new contact names, excluding existing members and Me')
                for member in [*(local or []),*joins]:
                    if member not in roster:roster.append(member)
                if 'messages' in row and row['messages'] is not None:
                    row['initial_participants']=list(roster)
                    for message in row['messages']:
                        if not isinstance(message,dict) or not isinstance(message.get('sender'),str):raise ValueError('Exact messages require named speakers')
                        if message['sender'] not in roster:roster.append(message['sender'])
                validate_participants(roster)
                row.update(channel=kind,participants=roster,chat_name=name,email_subject=subject)
                threads[tid]={'type':kind,'subject':subject,'name':name,'participants':list(roster)}
            row['at']=clock_on_day(date,row.pop('time'))
            relevant_cast = {name: cast[name] for name in row['participants'] if name in cast}
            if relevant_cast: row['cast'] = relevant_cast
            if 'until' in row:row['window_end']=clock_on_day(date,row.pop('until'))
            if ('facts' in row and (not isinstance(row['facts'],list) or any(not isinstance(f,str) or not f.strip() for f in row['facts'])) or
                    'messages' not in row and 'facts' not in row):
                raise ValueError('Scene facts are inline English statements')
            scenes.append(row)
        for conversation in day.get('conversations',[]):
            session=conversation['id'];clock=clock_on_day(date,conversation['time'])
            for index,turn in enumerate(conversation['turns']):
                row=author_fact_choices(dict(turn))
                if 'criteria' in row or not ('expect' in row or 'facts' in row):
                    raise ValueError('Assistant turn needs either English expect or inline facts')
                if 'expect' in row:
                    if not isinstance(row['expect'],str) or not row['expect'].strip():
                        raise ValueError('Assistant turn needs an English expect description')
                if 'facts' in row and (row.get('kind', 'recall') != 'recall' or not isinstance(row['facts'],list) or
                      not 1 <= len(row['facts']) <= 50 or
                      any(not isinstance(f,str) or not f.strip() for f in row['facts'])):
                    raise ValueError('Recall facts must be a nonempty list of inline English statements')
                row['at']=clock_on_day(date,row.pop('time')) if 'time' in row else (datetime.fromisoformat(clock)+timedelta(minutes=2*index)).isoformat()
                row['session']=session
                checks.append(row)
    if not scenes or not checks:raise ValueError('Week requires sources and assistant turns')
    if set(cast)-({p for row in scenes for p in row['participants']} |
                  {p for channel in channels.values() for p in channel['participants']}):
        raise ValueError('Cast names must refer to source participants; cast is not membership authority')
    target = spec.get('test_scene_id') or next(
        (scene['id'] for scene in reversed(scenes) if scene.get('facts')), scenes[-1]['id'])
    return {**{k:v for k,v in spec.items() if k not in ('days','weeks','channels','cast')},'week':True,
        'week_start':monday.isoformat(),'scenes':scenes,'checks':checks,'question_at':checks[0]['at'],
        'test_scene_id':target}


def generation_spec(plan):
    """A checker revision can reverify text without paying to rewrite it."""
    return {k:v for k,v in scene_spec(plan).items() if k!='judge_prompt_version'}


def realization_binding(plan, lines, verification_lines):
    from pacbench.corpus.authoring import JUDGE_PROMPT_VERSION
    from pacbench.evidence_store import binding_digest as digest
    if plan.source_review == 'author-source-v1':
        return digest({'version':'unjudged-author-source-v1', 'spec':scene_spec(plan),
                       'lines':[list(line) for line in lines]})
    return digest({'version':JUDGE_PROMPT_VERSION,
        'prompt':judge_prompt(plan,list(lines),verification_lines)})


def reuse_realization(plan, previous, judge, *, model, record_dir, verification_lines):
    """Recheck cached text when its actual evidence context or checker changes."""
    lines=tuple(tuple(line) for line in previous['lines'])
    if plan.messages is not None:
        build_scene_observations('cached-supplied-validation', plan, list(lines))
    if plan.source_review == 'author-source-v1':
        expected=realize_scene(plan,None,None)
        if (previous['record']!=vars(expected.record) or previous['verdict']!=expected.verdict or
                previous.get('verification_binding')!=realization_binding(plan,lines,())):
            raise ValueError('Unjudged author source cannot carry a fabricated checker receipt')
        return expected
    record=SceneRecord(**previous['record'])
    if previous.get('verification_binding')==realization_binding(plan,lines,verification_lines):
        return SceneRealization(plan.id,lines,record,previous['verdict'])
    verdict,pc,rc,path=judge_scene(plan,list(lines),judge,model=model,record_dir=record_dir,
        attempt=record.judge_calls+1,prior_lines=verification_lines)
    record.judge_calls+=1;record.prompt_chars+=pc;record.response_chars+=rc
    if path:record.judgment_paths.append(path)
    return SceneRealization(plan.id,lines,record,verdict)


def load_scene_cache(root):
    path=root/'model-cache/scene-realizations.json'
    if path.exists():return json.loads(path.read_text())
    if not (root/'scenes.json').exists():return {}
    plans={p['id']:p for p in json.loads((root/'resolved-spec.json').read_text())['scenes']}
    return {r['scene_id']:{'spec':plans[r['scene_id']],'realization':r}
        for r in json.loads((root/'scenes.json').read_text())['scenes'] if r['scene_id'] in plans}


class AuthorSpecError(ValueError):
    """The authored scenario cannot be compiled."""


def _prepare_body(spec: dict, root: Path, progress: dict) -> dict:
    try:
        scenes, target, resolved = resolve_spec(spec, root, week_start=progress.get('week_start'))
    except (ValueError, TypeError, KeyError) as exc:
        raise AuthorSpecError(str(exc)) from exc
    if progress.get('imported_scenes') is not None and set(progress['imported_scenes']['scenes']) != {s.id for s in scenes}:
        raise ValueError('Imported scene IDs differ from the compiled source spec')
    cache=load_scene_cache(root) if progress.get('resume') else {}
    reusable={sid:entry['realization'] for sid,entry in cache.items()
        if entry['realization']['record']['status']=='ok' and (entry['realization']['verdict'].get('supported') is True or
            entry['realization']['verdict']=={'state':'unjudged','protocol':'author-source-v1','integrity':'pass'}) and
        any(s.id==sid and generation_spec(s)=={k:v for k,v in entry['spec'].items()
            if k!='judge_prompt_version'} for s in scenes)}
    if progress.get('resume'):
        # Preserve *all* completed renders before publishing partial progress or
        # a revised spec. Interrupting a recheck must not erase later scenes.
        save(root/'model-cache/scene-realizations.json',cache)
        for name in ('evaluation-plan.json','evaluation-errors.json','contract.json','followup-plan.json','week.json','scene-errors.json'):
            (root/name).unlink(missing_ok=True)
    save(root / "resolved-spec.json", resolved)
    life_id = resolved["id"]
    progress["stage"] = "scene generation and verification"
    save(root / "experiment-status.json", progress)
    call_dir = root / "model-calls"
    needs_writer = any(scene.messages is None for scene in scenes)
    if progress.get('inference_route', 'muse-gateway') == 'codex-subscription':
        from types import SimpleNamespace

        from pacbench.codex_model_calls import CodexModelClient
        driver = SimpleNamespace(model_id='gpt-6-luna')
        options = {'model': driver.model_id, 'record_dir': call_dir,
                   'cache_dir': root / 'model-cache'}
        writer = CodexModelClient(**options) if needs_writer else None
        judge = CodexModelClient(**options)
        draft = CodexModelClient(**options, reasoning_effort='low')
    else:
        driver = load_driver()
        key = os.environ["META_API_KEY"]
        routed = progress.get('inference_route') == 'openrouter'
        writer_type = ModelClient if routed else ResponsesWriter
        writer = (writer_type(key=key, model=driver.model_id, record_dir=call_dir,
                                 url=client_settings("pacbench-authoring")[0] + ('/chat/completions' if routed else '/responses'),
                                 cache_dir=root / "model-cache",
                                 **({'reasoning_effort':'low'} if routed else {})) if needs_writer else None)
        judge = ModelClient(key=key, model=driver.model_id, record_dir=call_dir,
                            url=client_settings("pacbench-judge")[0] + "/chat/completions",
                            cache_dir=root / "model-cache",reasoning_effort=progress.get('judge_reasoning_effort'),
                            json_mode=routed)
        # Spark's native low reasoning avoids malformed criterion drafts.
        draft = ModelClient(key=key, model=driver.model_id, record_dir=call_dir,
                            url=client_settings("pacbench-judge")[0] + "/chat/completions",
                            cache_dir=root / "model-cache", reasoning_effort="low",json_mode=routed)
    observations = []
    scene_records = []
    thread_history: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
    failures, blocked_threads = [], set()
    for plan in scenes:
        key = (plan.channel, plan.thread)
        verification_lines=tuple((m['written_at'],m['channel']+':'+m['thread'],m['sender'],m['text'])
            for m in observations if datetime.fromisoformat(m['written_at'])<datetime.fromisoformat(plan.at))
        if key in blocked_threads:
            failures.append({'scene_id':plan.id,'state':'skipped','reason':'Earlier scene in this thread failed'})
            continue
        try:
            realized=None
            imported = progress.get('imported_scenes')
            if imported is not None:
                lines = imported['scenes'][plan.id]
                if (not isinstance(lines, list) or not lines or
                        any(not isinstance(line, (list, tuple)) or len(line) != 2 or
                            not all(isinstance(x, str) and x.strip() for x in line)
                            for line in lines)):
                    raise ValueError('Invalid imported dialogue')
                if plan.participants and any(line[0] not in plan.participants for line in lines):
                    raise ValueError('Imported sender is absent from the current roster')
                build_scene_observations(life_id, plan, lines)
                if plan.source_review == 'author-source-v1':
                    realized=realize_scene(plan,None,None)
                else:
                    verdict, pc, rc, path = judge_scene(plan, lines, judge, model=driver.model_id,
                        record_dir=root/'scene-verifications', prior_lines=verification_lines)
                    record = SceneRecord(scene_id=plan.id, status='ok', judge_calls=1,
                        prompt_chars=pc, response_chars=rc, judgment_paths=[path] if path else [],
                        writer_notes=['Imported original dialogue; current IDs and timing are newly compiled. Source bundle: '+imported['source_bundle_hash']])
                    realized = SceneRealization(plan.id, tuple(tuple(x) for x in lines), record, verdict)
            if plan.id in reusable:
                previous=reusable[plan.id]
                try:
                    realized=reuse_realization(plan,previous,judge,model=driver.model_id,
                        record_dir=root/'scene-verifications',verification_lines=verification_lines)
                except SceneJudgeError:
                    if plan.messages is not None:
                        raise  # Preserve a rejected supplied-source review; never reroll it.
                    pass  # Preserve the rejected review; redraw only this inconsistent scene.
            if realized is None:
                realized = realize_scene(plan, writer, judge, model=driver.model_id,
                                     record_dir=root / "scene-verifications",
                                     prior_lines=tuple(thread_history.get(key, ())),
                                     verification_lines=verification_lines)
        except (SpendingBlocked,ModelAccessBlocked) as exc:
            failures.append({'scene_id':plan.id,'state':'ungraded','reason':str(exc)})
            save(root/'scene-errors.json',failures)
            break
        except Exception as exc:
            failures.append({'scene_id':plan.id,'state':'ungraded','reason':f'{type(exc).__name__}: {exc}'})
            blocked_threads.add(key)
            save(root/'scene-errors.json',failures)
            continue
        new_messages = build_scene_observations(life_id, plan, list(realized.lines))
        thread_history.setdefault(key, []).extend(
            (o.written_at, o.sender, o.text) for o in new_messages)
        observations.extend(o.public() for o in new_messages)
        row={"scene_id": plan.id, "lines": realized.lines,
                              "source_ids": [o.source_id for o in new_messages],
                              "record": vars(realized.record),
                              "verdict": realized.verdict,
                              'verification_binding':realization_binding(plan,realized.lines,verification_lines)}
        scene_records.append(row)
        cache[plan.id]={'spec':scene_spec(plan),'realization':row}
        save(root/'model-cache/scene-realizations.json',cache)
        save(root / "scenes.json", {"scenes": scene_records})
    bundle = {"bundle_version": "0.3.0", "lives": {life_id: {
        "lineage": life_id, "messages": observations}}}
    write_bundle(bundle, root / "bundle.json")
    save(root / "bundle-provenance.json", {"hash": bundle_hash(bundle),
        "source": ("author-source-integrity-and-reviewed-generated-scenes" if
                   any(s.source_review=='author-source-v1' for s in scenes) else "verified-scenes")})
    if failures:
        save(root/'scene-errors.json',failures)
        summary={'state':'incomplete','results':[],'message_count':len(observations),
                 'bundle_hash':bundle_hash(bundle),'errors':failures}
        save(root/'summary.json',summary)
        return summary
    progress["stage"] = "contract generation and review"
    save(root / "experiment-status.json", progress)
    evaluation_plan = None
    if resolved['checks']:
        from pacbench.corpus.evaluation import freeze_evaluations
        evaluation_plan = freeze_evaluations(resolved, observations, target, judge, root,
                                            resume=bool(progress.get('resume')),generate=draft)
        if evaluation_plan.get('errors'):
            summary={'state':'incomplete','results':[],'bundle_hash':bundle_hash(bundle),
                'message_count':len(observations),'errors':evaluation_plan['errors']}
            save(root/'summary.json',summary)
            return summary
        first = evaluation_plan['checks'][-1]['id']
        (root / 'contract.json').write_bytes((root / 'evaluations' / first / 'contract.json').read_bytes())
        contract = load_contract(root / 'contract.json')
    else:
        contract = build_contract(
            scene=target.scene, test_intent=target.test_intent,
            author_facts=tuple(spec.get("facts", target.facts)),
            observations=observations, generate=draft, verify=judge,
            question_generate=judge, output_path=root / "contract.json")
    progress["contract_frozen_at"] = datetime.now(timezone.utc).isoformat()
    progress['stage'] = 'corpus realism review'
    save(root / 'experiment-status.json', progress)
    from pacbench.corpus.review import VERSION as REVIEW_VERSION
    from pacbench.corpus.review import review_corpus
    if any(s.source_review=='author-source-v1' for s in scenes):REVIEW_VERSION='source-realism-v11'
    review_corpus(observations, resolved, judge, root, version=REVIEW_VERSION)
    freeze_policy(contract, root / "followup-plan.json")
    summary = {"state": "prepared", "results": [], "message_count":len(observations),
               "noise":resolved['noise'],
               "corpus_review_version": REVIEW_VERSION,
               "contract_hash": contract.contract_hash, "bundle_hash": bundle_hash(bundle)}
    if evaluation_plan:
        summary['evaluation_plan_hash'] = evaluation_plan['plan_hash']
    save(root / "summary.json", summary)
    return summary


def export_week(root, destination):
    """Index existing JSON evidence once; copy the directory to reuse the corpus."""
    root, destination = Path(root), Path(destination)
    if destination.parent.resolve() != root.resolve():
        raise ValueError('Keep the frozen week manifest beside its prepared files')
    if audit_prepared(root)['state']!='pass':raise ValueError('Cannot freeze incomplete preparation')
    _export_verified_week(root, destination)


def _export_verified_week(root, destination):
    from pacbench.evidence_store import binding_digest as digest
    names=['spec.json','resolved-spec.json','bundle.json','bundle-provenance.json','scenes.json','shared-text.json',
           'contract.json','followup-plan.json','summary.json','evaluation-plan.json','realism-review.json',
           'corpus-review-recovery.json','corrective-derivation.json']
    paths=[root/name for name in names if (root/name).exists()]
    for folder in ('evaluations','scene-verifications','model-calls','review-attempts','carry-forward','checkpoint-source-reviews','citation-bindings'):
        paths.extend((root/folder).glob('*.json') if folder == 'model-calls'
                     else (root/folder).rglob('*.json'))
    files={}
    for path in sorted(paths):
        raw=path.read_bytes()
        value=json.loads(raw)
        if public_record(value) != value:
            raise ValueError('Private replay content cannot enter a frozen week manifest')
        files[str(path.relative_to(root))]=hashlib.sha256(raw).hexdigest()
    body={'version':2,'files':files}
    save(destination,{**body,'corpus_hash':digest(body)})


def import_week(source, root, *, retain_manifest=False):
    from pacbench.corpus.audit import open_prepared

    with open_prepared(source, destination=root, retain_manifest=retain_manifest) as corpus:
        return corpus.root

def prepare(spec: dict, root: Path, *, resume=False, week_start=None,
            inference_route='muse-gateway', imported_scenes=None, judge_reasoning_effort=None) -> dict:
    """Run once and leave a diagnosis even when authoring fails early."""
    if inference_route not in ('muse-gateway', 'codex-subscription', 'openrouter'):
        raise ValueError('Unknown preparation inference route')
    if judge_reasoning_effort is not None and (inference_route!='openrouter' or
            judge_reasoning_effort not in {'none','low','medium','high'}):
        raise ValueError('Explicit judge reasoning requires the direct OpenRouter condition')
    if inference_route == 'openrouter' and os.environ.get('PACBENCH_TRANSPORT') != 'openrouter':
        raise ValueError('OpenRouter preparation requires its authorized task transport')
    if resume and not (root/'resolved-spec.json').exists():raise ValueError('Resume requires an existing authoring directory')
    if resume:
        old_path = root/'experiment-status.json'
        old = json.loads(old_path.read_text()) if old_path.exists() else {}
        if old.get('inference_route', 'muse-gateway') != inference_route:
            raise ValueError('Cannot resume preparation under a different inference route')
        if old.get('judge_reasoning_effort') != judge_reasoning_effort:
            raise ValueError('Cannot resume preparation under a different judge reasoning condition')
    if resume and 'noise' not in spec:
        previous = json.loads((root/'resolved-spec.json').read_text())
        if previous.get('noise', 'low') != 'authored':
            raise ValueError("Legacy preparation requires explicit noise on resume: retain its old "
                             "mode, or set noise='authored' to deliberately regenerate changed scenes")
    if resume:
        previous=json.loads((root/'resolved-spec.json').read_text())
        prior_modes={s['id']:s.get('source_review','model') for s in previous.get('scenes',[])
                     if s.get('messages') is not None and s.get('source_review','model')=='model'}
        proposed=resolve_spec(spec,root,week_start=week_start)[0] if prior_modes else []
        if any(s.source_review=='author-source-v1' and s.id in prior_modes for s in proposed):
            raise ValueError('Cannot drop a legacy scene review contract on resume; use a fresh preparation for unjudged author source')
    root.mkdir(parents=True, exist_ok=resume)
    save(root / "spec.json", spec)
    progress = {"state": "running", "stage": "spec validation",
                "started_at": datetime.now(timezone.utc).isoformat(), 'resume':resume,'week_start':week_start,
                'inference_route':inference_route}
    if judge_reasoning_effort is not None:progress['judge_reasoning_effort']=judge_reasoning_effort
    if imported_scenes is not None:
        save(root/'imported-scenes.json', imported_scenes)
        progress['imported_scenes'] = imported_scenes
    save(root / "experiment-status.json", progress)
    try:
        summary = _prepare_body(spec, root, progress)
        if inference_route == 'openrouter':
            summary['inference_route'] = inference_route
            if imported_scenes is None:
                summary['author_generation_conditions'] = {'reasoning_effort': 'low',
                    'scope': 'Synthetic source writer only; independent native memory processing unchanged'}
            save(root/'summary.json',summary)
        if judge_reasoning_effort is not None:
            summary['judge_generation_conditions']={'reasoning_effort':judge_reasoning_effort,
                'scope':'Independent preparation reviews only; source writer configuration unchanged'}
            save(root/'summary.json',summary)
        if inference_route == 'codex-subscription':
            summary['inference_route'] = inference_route
            summary['author_model'] = 'gpt-6-luna'
            summary['verification_model'] = 'gpt-6-luna'
            summary['usage_cost_status'] = 'subscription-unpriced'
            save(root / 'summary.json', summary)
        audit = audit_prepared(root) if summary['state']=='prepared' else {'state':'fail','errors':summary.get('errors',[])}
        save(root / "run-audit.json", audit)
        if audit["state"] != "pass":
            summary["state"] = "incomplete"
            summary["audit_errors"] = audit["errors"]
            save(root / "summary.json", summary)
    except Exception as exc:
        progress.update({"state": "incomplete", "error": f"{type(exc).__name__}: {exc}",
                         "finished_at": datetime.now(timezone.utc).isoformat()})
        save(root / "experiment-status.json", progress)
        save(root / "summary.json", {"state": "incomplete", "failed_stage": progress["stage"],
                                      "error": progress["error"], "results": []})
        raise
    progress.update(state=summary["state"], stage="finished",
                    finished_at=datetime.now(timezone.utc).isoformat())
    save(root / "experiment-status.json", progress)
    if summary['state']=='prepared':_export_verified_week(root,root/'week.json')
    return summary

def add_arguments(parser):
    parser.add_argument("spec", type=Path, help="JSON scene and fact specification")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--week-start",help="Override the spec's first Monday (YYYY-MM-DD); legacy unpinned specs default to this week")
    parser.add_argument('--resume',action='store_true',help='Reuse unchanged verified scenes while fixing preparation; no writer calls for those scenes')
    route = parser.add_mutually_exclusive_group()
    route.add_argument('--inference-route', choices=('muse-gateway', 'codex-subscription'),
                       help='Override the default author and verifier model route')
    route.add_argument('--budget-usd', metavar='AMOUNT',
                       help='start fresh OpenRouter preparation with this maximum spend in USD')


def generate_from_args(args, parser):
    if not args.resume and os.path.lexists(args.output):
        parser.error(f'output already exists: {args.output}')
    try:
        spec = read_spec(args.spec)
    except (OSError, ValueError) as exc:
        parser.error(f'cannot read author spec {args.spec}: {exc}')
    if 'corpus_hash' in spec and 'files' in spec:
        parser.error('generate expects an author spec. Use `python -m pacbench run CORPUS --output RUN` for a frozen corpus.')
    if args.resume and args.budget_usd is not None:
        parser.error('--budget-usd requires a fresh output directory. Resume with the original authorized route and ledger.')
    with cli_inference_route(parser, args.output, args.budget_usd, requested=args.inference_route) as inference_route:
        try:
            result = prepare(spec, args.output.resolve(), resume=args.resume, week_start=args.week_start,
                             inference_route=inference_route)
        except AuthorSpecError as exc:
            parser.error(str(exc))
        except (GatewayConfigurationError, GenerationError, ModelAccessBlocked, SpendingBlocked) as exc:
            print(f'Preparation stopped. {exc}', file=sys.stderr)
            print(args.output / 'summary.json')
            return 1
    print(args.output)
    return 0 if result['state'] == 'prepared' else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Generate, verify and freeze source messages.")
    add_arguments(parser)
    return generate_from_args(parser.parse_args(argv), parser)


def render_sources(spec,root,writer,verifier,*,model):
    from pacbench.corpus.authoring import build_scene_observations, realize_scene
    from pacbench.evidence_store import save
    plans,_,resolved=resolve_spec(spec,root)
    root.mkdir(exist_ok=False,parents=True);save(root/'resolved-spec.json',resolved)
    messages=[];records=[];hist={};failures=[]
    for p in plans:
        try:
            previous=tuple((m['written_at'],m['channel']+':'+m['thread'],m['sender'],m['text'])
                for m in messages if datetime.fromisoformat(m['written_at'])<datetime.fromisoformat(p.at))
            result=realize_scene(p,writer,verifier,model=model,record_dir=root/'scene-verifications',
                prior_lines=tuple(hist.get((p.channel,p.thread),())),verification_lines=previous)
            rows=[o.public() for o in build_scene_observations(resolved['id'],p,list(result.lines))]
            if p.messages is not None:
                assert [(m['sender'],m['text'],m['written_at']) for m in rows]==[(m['sender'],m['text'],m['at']) for m in p.messages]
                assert result.record.judge_calls==result.record.attempts==0
            else:assert result.verdict['supported'] is True
            messages.extend(rows);hist.setdefault((p.channel,p.thread),[]).extend((m['written_at'],m['sender'],m['text']) for m in rows)
            records.append({'scene_id':p.id,'lines':result.lines,'record':vars(result.record),'verdict':result.verdict,
                'source_ids':[m['source_id'] for m in rows],'verification_binding':realization_binding(p,result.lines,previous)})
        except Exception as exc:
            failures.append({'scene_id':p.id,'error_type':type(exc).__name__,'reason':str(exc)[:500]})
            break  # No blind retries, no dependent continuation after a failed check.
        save(root/'scenes.json',{'scenes':records});save(root/'logical-messages.json',messages)
        transcript='\n\n'.join(f"{m['written_at']} — {m['sender']}\n{m['text']}" for m in sorted(messages,key=lambda m:m['written_at']))+'\n'
        (root/'transcript.txt').write_text(transcript)
    save(root/'render-status.json',{'state':'rendered-scene-checked' if not failures else 'partial',
        'scope':'Logical source only; no global corpus/question review, native fixture, provider ingest or benchmark. Not a native-ready bundle.',
        'exact_scenes':sum(p.messages is not None for p in plans),'writer_scenes':sum(p.messages is None for p in plans),
        'completed_scenes':len(records),'messages':len(messages),'failures':failures,'reviewed_spec_revision':'4e0a248d181e92f5dc4aebfe1f3fe5cacd0de287'})
    return failures


def inspect_spec(path, *, week_start=None):
    spec = read_spec(path)
    version = spec.get('version')
    if version in ('pizza-week-conversation-v2', 'pizza-week-seven-daily-documents-v2'):
        if version == 'pizza-week-conversation-v2':
            from pacbench.corpus.r2 import compile_week

            _, documents, turns, _ = compile_week('continuing-account', path)
            compile_week('isolated-control', path)
        else:
            from pacbench.corpus.r2 import DAILY_SPEC, compile_daily_week

            if spec != read_spec(DAILY_SPEC):
                raise ValueError('Daily document layout differs from the frozen spec')
            _, documents, turns, _, _ = compile_daily_week()
        start = documents[0].cutoff[:10]
        if week_start and week_start != start:
            raise ValueError(f'Workflow dates are frozen to the week starting {start}')
        return {
            'id': spec['version'],
            'source_days': len({d.cutoff for d in documents}),
            'scenes': 'frozen',
            'questions': sum(t.measure != 'user-correction' for t in turns),
            'noise': 'frozen',
            'start': start,
        }
    if ('days' in spec or 'weeks' in spec) and not (week_start or spec.get('week_start')):
        raise ValueError('Pin week_start in the spec or supply --week-start; validation never uses today')
    scenes, _, resolved = resolve_spec(spec, Path(path).with_suffix(''), week_start=week_start)
    return {
        'id': resolved['id'],
        'source_days': len({s.at[:10] for s in scenes}),
        'scenes': len(scenes),
        'questions': len(resolved['checks']) or 1,
        'noise': resolved['noise'],
        'start': resolved.get('week_start', min(s.at[:10] for s in scenes)),
    }


def specs_main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('paths', nargs='*', type=Path, default=[Path('specs')],
                        help='Spec JSON files or directories; defaults to specs/')
    parser.add_argument('--week-start', help='Explicit first Monday for unpinned specs (YYYY-MM-DD)')
    args = parser.parse_args(argv)
    paths = set()
    errors = []
    for path in args.paths:
        if path.is_dir():
            found = list(path.glob('*.json'))
            if not found:
                errors.append(f'{path}: no JSON specs found')
            paths.update(found)
        else:
            paths.add(path)
    print('Spec | Source days | Scenes | Questions | Noise | Start')
    seen = {}
    for path in sorted(paths):
        try:
            item = inspect_spec(path, week_start=args.week_start)
            if item['id'] in seen:
                raise ValueError(f'Duplicate spec id {item["id"]!r}, also in {seen[item["id"]]}')
            seen[item['id']] = path
            print(f'{path} | {item["source_days"]} | {item["scenes"]} | '
                  f'{item["questions"]} | {item["noise"]} | {item["start"]}')
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:
            errors.append(f'{path}: {type(exc).__name__}: {exc}')
    for error in errors:
        print(f'ERROR {error}')
    print(f'{len(seen)} valid specs; {len(errors)} errors. No model calls or generated files.')
    return int(bool(errors))

if __name__ == "__main__":
    raise SystemExit(main())
