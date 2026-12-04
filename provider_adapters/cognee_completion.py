"""Read native local pipeline records without changing provider state."""
import sqlite3
from contextlib import closing
from pathlib import Path
from .cognee_local import QualificationError


def pipeline_rows(root):
    db = (Path(root) / 'cognee-system/databases/cognee_db').resolve()
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(r) for r in connection.execute(
            'select id,pipeline_run_id,operation_name,status,outcome,ended_at,background from pipeline_runs order by created_at')]


def terminals(rows):
    """Map every submitted run to its most recent terminal record, or None while pending."""
    runs = {}
    for row in rows:
        run = row['pipeline_run_id']
        if row.get('ended_at') and row.get('outcome'):
            runs[run] = row
        else:
            runs.setdefault(run, None)
    return runs.values()


def completed(rows, prior_ids):
    current = terminals(row for row in rows if row['id'] not in prior_ids)
    for row in current:
        if row and row['outcome'] != 'succeeded':
            raise QualificationError('Native operation failed: ' + str(row['operation_name']))
    return all(current) and any(row['operation_name'] == 'improve' for row in current)


def require_idle(rows):
    if not all(terminals(rows)):
        raise QualificationError('Previous native operation has no terminal witness; do not add another document')
