"""Offline paired shadow judging from a read-only, SHA-pinned Week answer export."""
import argparse
import hashlib
import json
import sys
from dataclasses import asdict
from importlib import import_module
from importlib.util import find_spec
from itertools import zip_longest
from pathlib import Path

if __package__:
    from pacbench.evidence_store import file_sha, new_private_file
else:
    # The direct-script export can run against a historical reader on PYTHONPATH.
    # Use this script's artifact writer regardless of the reader's package layout.
    from runpy import run_path
    artifacts = run_path(str(Path(__file__).resolve().parents[1] / 'evidence_store.py'))
    file_sha, new_private_file = artifacts['file_sha'], artifacts['new_private_file']

REVIEWED_READER_PAIRS = (
    (
        '8b4b19155fffe6c1fe5014484bd256b9b69ee1de4e3ac3cef766033ef591d80e',
        '50fff4fc4ccc3ed937697df3237026f314eaef6d6e7159ef04a3a7474d32a8b9',
    ),
    (
        '590b75770aac728f51e8608a541dc7508433d5de1c68615d2b7f044a2df8ab66',
        'e252c6b764e5d3a12237909c6a82e0e29755155652d90e699375454e88eef72e',
    ),
    (
        '0ecb847f980af9ad3791de9c074a44eff729dfc014b095a62d9c6cb7ce8e15a7',
        '08e5a117d64c0eb574b2a46aef94d69c887f90e065021583cee926ba59d51376',
    ),
    (
        '435722ca81a3c93f477926a2425246c00677b2a6039e994353e41a93f4bd851f',
        '29cfd33cc5aca2d035d1cc0b235098252bc5fd2aa15884b92ff9df1cf454258d',
    ),
)


# The split reader reproduces the original sealed Week export byte for byte.
# Keep its dependencies pinned independently of the historical two-file readers.
REFACTORED_READER = {
    'pacbench.judging.overlays': ('314b8f5709524ca366b58c13f83b2135158cc8ccf0754b051b92161139f73fbf',),
    'pacbench.judging.retained_week': ('7c1818ccd5b36b314ccdd4918267c19591c57d7acbfd3483e1e9b516bbb0a237',),
    'pacbench.judging.retained_scope': ('22185f8e846a6f6920c4d84b34cc00b56321f570990a7d2b7f108a88d1ae3dd0',),
    'pacbench.workflows.turn_evidence': (
        '7bc1dd77e4042026d5f5eb4e8f9aea5d8004444b5c6ac229406b5f68c189eeed',
        '0d6efb8533ecabf55ac9630a8cbded2fdc625774a24f8f345b6233efe08a8385',
        'fc74bd606f19349dd629e68d3c5ac9563b65c1e9927f957eed69c76745a43cb9',
    ),
    'pacbench.workflows.runner': ('e55f165b2ddfb0afa550c271e943eba522098cecd66bf391d331b1e8d16faa79',),
    'pacbench.workflows.progress': ('d8485d3cd2f089b9d6332c82d6b19fea32694b5e35d81966ef2383cf078cde96',),
    'pacbench.workflows.source_plan': ('6d57f056819f56b04e65ca393250bef1dd71b1c9e77bf97db9b5b288485fdcd9',),
    'pacbench.providers.honcho_evidence': ('2deb5dfba7a161c5846936bf05a78f5cee17ba8112ca8741ba9c36ebfbaf5f00',),
    'pacbench.corpus.r2': ('549c23b3bb37948bb0759d7d105863d1d8bdfeb6a50c03ccb9c4be40996a8a2c',),
    'pacbench.evidence_store': ('e55ad42bf7dcdc6b73a81088fe759886b87288c75563d7411904bcaff3ae379b',),
    'pacbench.providers.memcal.source': (
        '8bd25f58e7b23773b3edbc7c98784bb5aaed55c70edd0344a612571fa4a3f365',
        '8e3d81ca7764976a5858862c0901673f26e8ec532702e02d82361be12e7f0751',
        'dc179e8e90f8228352ea976ec229ef2c66428a2e11ace368afa037a93c3a42cd',
    ),
}


def reviewed_reader():
    if not __package__ and find_spec('pacbench.cohort_regrade') is not None:
        reader = import_module('pacbench.cohort_regrade')
        hashes = (file_sha(Path(reader.__file__)), file_sha(Path(reader.retained.__file__)))
        reviewed = hashes in REVIEWED_READER_PAIRS
    else:
        from pacbench.judging import overlays as reader
        reviewed = all(file_sha(Path(import_module(name).__file__)) in digests
                       for name, digests in REFACTORED_READER.items())
    if not reviewed:
        raise ValueError('retained reader differs from reviewed implementation')
    return reader


def export_retained(args):
    """Export through an exact reviewed retained reader without a transport."""
    reader = reviewed_reader()
    entries, sha = reader.discover(args.manifest)
    if sha != args.sha256:
        raise ValueError('cohort manifest digest differs')
    selected = [entry for entry in entries if entry.arm == args.arm]
    if len(selected) != 1:
        raise ValueError('select one declared retained arm')
    entry = selected[0]
    directory, data = reader._arm(entry)
    _, coverage = reader._make_items(entry, data, 'luna-context-v4-v1')
    if (coverage['completed_turns'], coverage['completed_criteria'], coverage['execution_sealed'],
        coverage['verified_pending_completion']) != (49, 192, True, []):
        raise ValueError('retained arm is incomplete')
    if coverage['source_provenance'].get('missing_evidence'):
        raise ValueError('retained arm lacks original native ingestion evidence')
    if args.output.resolve().is_relative_to(directory.parent if directory.name == 'workflow' else directory):
        raise ValueError('choose an export destination outside the retained run')
    layout = 'single' if data.binding.get('single_native_session') else 'logical'
    if any(not d.bodies or len(d.source_ids) != len(d.bodies) for d in data.documents):
        raise ValueError('retained reader lacks exact record body bindings')
    docs = [dict(filename=d.filename, sha256=d.sha256, cutoff=d.cutoff, source_ids=list(d.source_ids), bodies=list(d.bodies))
            for d in data.documents]
    origin = dict(projected_sources_sha256=reader.digest(docs), arm=entry.arm, provider=entry.provider,
                  cohort_manifest_sha256=sha, entry_manifest_sha256=entry.sha256,
                  session_layout=layout, condition=data.condition, binding=data.binding,
                  source_provenance_sha256=reader.digest(data.source_provenance))

    def lines():
        for index, turn in enumerate(data.turns):
            surface, _ = data.answers[turn.id]
            row = dict(turn=asdict(turn), answer=surface['answer'], native_session=surface['session_id'],
                       conversation=[dict(role=r['role'], content=r['content']) for r in surface['history']
                                     if r['role'] in ('user','assistant') and r.get('content')],
                       conversation_times=surface['conversation_times'],
                       retained_origin=origin)
            if index == 0:
                row['retained_documents'] = docs
            yield (json.dumps(row, ensure_ascii=False) + '\n').encode()

    new_private_file(args.output, lines())
    return dict(arm=args.arm, session_layout=layout, export_sha256=file_sha(args.output), turns=49)


def prepare(export, expected_sha, layout, *, candidate=None):
    from types import SimpleNamespace

    from pacbench.judging.paired import Week
    from pacbench.workflows.progress import workflow_fingerprint as schedule_fingerprint

    from .format_review import DECODER
    from .paired import canonical, fingerprint, nonblank

    week = Week() if candidate is None else Week(candidate=candidate)
    sessions, logical_bindings, corrections, pairs = {}, {}, {}, []
    provenance = None
    projection = {'state': 'offline-unverified-export'}
    # Hash and parse the very same bytes; do not trust a later reopening of the export.
    digest = hashlib.sha256()
    missing = object()
    with export.open('rb') as stream:
        for turn, raw in zip_longest(week.turns, stream, fillvalue=missing):
            if turn is missing or raw is missing:
                raise ValueError('expected the complete 49-turn exported schedule')
            digest.update(raw)
            if not raw.endswith(b'\n'):
                raise ValueError('torn answer export')
            row = DECODER.decode(raw.decode('utf-8').strip())
            if canonical(row['turn']) != canonical(asdict(turn)):
                raise ValueError('export order or frozen turn differs')
            origin = row.get('retained_origin')
            if turn == week.turns[0]:
                provenance = origin
                if origin is not None:
                    docs = row['retained_documents']
                    if (not isinstance(docs, list) or not docs
                            or fingerprint(docs) != origin['projected_sources_sha256']):
                        raise ValueError('retained source projection digest differs')
                    for key in ('cohort_manifest_sha256', 'entry_manifest_sha256'):
                        value = origin[key]
                        if (not isinstance(value, str) or len(value) != 64
                                or any(c not in '0123456789abcdef' for c in value)):
                            raise ValueError('missing retained manifest digest')
                    schedule = [{k: d[k] for k in ('filename', 'cutoff', 'sha256', 'source_ids')} for d in docs]
                    if schedule_fingerprint(schedule) != origin['binding']['document_schedule_sha256']:
                        raise ValueError('projected release clock or document differs from retained schedule')
                    if any(not d['bodies'] or len(d['bodies']) != len(d['source_ids']) for d in docs):
                        raise ValueError('retained reader lacks exact record body bindings')
                    projection = dict(state='verified', **week.audit_projection([SimpleNamespace(
                        cutoff=d['cutoff'], source_ids=d['source_ids'], bodies=d['bodies']) for d in docs]))
            elif 'retained_documents' in row:
                raise ValueError('duplicate retained projection')
            if origin is None and 'retained_documents' in row:
                raise ValueError('source projection without retained origin')
            if origin != provenance or origin is not None and origin['session_layout'] != layout:
                raise ValueError('retained origin or session layout changed')
            sid = row['native_session']
            chat = 'single' if layout == 'single' else turn.session
            if not nonblank(sid) or logical_bindings.setdefault(chat, sid) != sid:
                raise ValueError('native session changed during a chat')
            bound, earlier, prefix = sessions.setdefault(sid, (chat, [], []))
            if bound != chat:
                raise ValueError('native session shared across logical chats')
            history, answer = row['conversation'], row['answer']
            if not isinstance(history, list) or history[:len(prefix)] != prefix:
                raise ValueError('native history diverged from its previous turn')
            delta = history[len(prefix):]
            if (len(delta) < 2 or delta[0].get('role') != 'user' or delta[0].get('content') != turn.prompt
                    or any(r.get('role') not in ('assistant', 'tool') for r in delta[1:])
                    or delta[-1].get('role') != 'assistant' or delta[-1].get('content') != answer
                    or not nonblank(answer) or row['conversation_times'] != [t.at for t in earlier] + [turn.at]):
                raise ValueError('native question, final answer or timestamp differs')
            if turn.measure == 'user-correction':
                corrections['turn/' + turn.id] = dict(at=turn.at, session=turn.session, content=delta[0]['content'])
            if turn.claims:
                keys = {key for claim in turn.claims for key in claim.evidence if key.startswith('turn/')}
                delivery = {key: corrections[key] for key in keys}
                surface = dict(history=history, answer=answer, question_at=turn.at,
                               conversation_times=row['conversation_times'])
                pairs.append(week.from_surface(turn.id, surface, delivery, previous_turns=earlier))
            sessions[sid] = (chat, [*earlier, turn], history)
    if digest.hexdigest() != expected_sha:
        raise ValueError('answer export digest differs')
    if (len(week.turns), len(pairs), sum(len(p.rules) for p in pairs), len(corrections)) != (49,47,192,2):
        raise ValueError('incomplete frozen Week coverage')
    manifest = dict(protocol='question-scoped-week-paired-offline-v1', export_sha256=expected_sha,
                    session_layout=layout, native_sessions=len(sessions), retained_origin=provenance,
                    projection_audit=projection,
                    dataset_sha256=week.dataset_sha256, contract_sha256=week.contract_sha256,
                    turns=49, questions=47, criteria_per_arm=192, requests=94,
                    corrections_sha256=fingerprint(corrections), pairs=[pair.manifest() for pair in pairs])
    return manifest, pairs


def batch(args):
    from pacbench.judging.paired import SPAN_PROTOCOL as span_protocol

    from .format_review import DECODER
    from .paired import BASELINE, PROTOCOL, fields, fingerprint, interpret
    candidate = getattr(args, 'candidate', None) or PROTOCOL
    if candidate not in (PROTOCOL, span_protocol):
        raise ValueError('Unknown versioned candidate')
    manifest, pairs = prepare(args.export, args.sha256, args.session_layout, candidate=candidate)
    ordered = [(pair, arm) for i, pair in enumerate(pairs)
               for arm in ((BASELINE, candidate) if i % 2 == 0 else (candidate, BASELINE))]
    manifest['cell_order'] = [dict(turn=p.turn.id, arm=arm, request_sha256=fingerprint(p.requests[arm]))
                              for p, arm in ordered]
    plan_sha = fingerprint(manifest)
    if args.command == 'plan':
        result = dict(manifest=manifest, plan_sha256=plan_sha,
                      cells=[dict(turn=pair.turn.id, arm=arm, request=pair.requests[arm])
                             for pair, arm in ordered])
    else:
        replies = DECODER.decode(args.replies.read_text(encoding='utf-8').strip())
        fields(replies, ('plan_sha256', 'responses'))
        by_turn = replies['responses']
        if (replies['plan_sha256'] != plan_sha or not isinstance(by_turn, dict)
                or by_turn.keys() - {p.turn.id for p in pairs}):
            raise ValueError('reply collection outside the pinned plan')
        summaries = {arm: dict(planned=192, graded=0, credited=0) for arm in (BASELINE, candidate)}
        judgments = []
        for pair in pairs:
            cells = by_turn.get(pair.turn.id, {})
            if not isinstance(cells, dict) or cells.keys() - summaries.keys():
                raise ValueError('unexpected response arm')
            for arm in summaries:
                result = interpret(pair, arm, cells.get(arm))
                for key in ('graded', 'credited'):
                    summaries[arm][key] += result[key]
                judgments.append(result)
        result = dict(plan_sha256=plan_sha, source=manifest, arms=summaries, judgments=judgments,
                      response_set_sha256=fingerprint(replies), receipt_status='offline-unverified')
    new_private_file(args.output, [(json.dumps(result, ensure_ascii=False) + '\n').encode()])
    return dict(plan_sha256=plan_sha, turns=49, questions=47, planned_requests=94,
                **({'arms': summaries} if args.command == 'interpret' else {}))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    native = commands.add_parser('export-retained', help='use the reviewed native reader on a sealed arm')
    native.add_argument('manifest', type=Path)
    native.add_argument('--arm', required=True)
    for cmd in ('plan', 'interpret'):
        sub = commands.add_parser(cmd)
        sub.add_argument('--candidate', help='versioned question-scoped judge protocol')
        sub.add_argument('export', type=Path)
        sub.add_argument('--session-layout', required=True, choices=('single','logical'))
        sub.add_argument('--sha256', required=True, help='expected private JSONL export digest')
        sub.add_argument('--output', required=True, type=Path)
        if cmd == 'interpret':
            sub.add_argument('--replies', required=True, type=Path)
    native.add_argument('--sha256', required=True, help='expected cohort manifest digest')
    native.add_argument('--output', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        summary = export_retained(args) if args.command == 'export-retained' else batch(args)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ImportError) as exc:
        print(f'Batch refused: {exc}', file=sys.stderr)
        return 2
    print(json.dumps(summary))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
