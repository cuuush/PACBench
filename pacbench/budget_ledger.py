"""Transactional OpenRouter accounting with a portable JSON export."""
from contextlib import closing, contextmanager
from decimal import Decimal
import fcntl
import json
import os
from pathlib import Path
import sqlite3


# Completed, settled successes never change and cannot trip provider health.
ACTIVE_OR_FAILED = ("json_extract(data, '$.finished') IS NULL OR "
                    "json_extract(data, '$.state') IS NOT 'settled' OR "
                    "json_extract(data, '$.http_status') IN (400,422,429)")


class Ledger:
    def __init__(self, path, config, *, new_run):
        self.path = Path(path)
        self.config = config
        self.json_path = None if self.path.suffix == '.sqlite3' else self.path
        self.database = self.path if self.json_path is None else self.path.with_name(self.path.name + '.sqlite3')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Serialize creation and the one-time import of earlier JSON ledgers.
        try:
            descriptor = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
        except FileExistsError:
            if new_run:
                raise
            descriptor = os.open(self.path, os.O_RDWR)
            created = False
        with os.fdopen(descriptor, 'r+b') as owned:
            fcntl.flock(owned, fcntl.LOCK_EX)
            if self.json_path is not None and not self.database.exists():
                if not created and not os.fstat(owned.fileno()).st_size:
                    raise ValueError('empty existing ledger; refusing reset')
                os.close(os.open(self.database, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
            with closing(self.connect()) as db, db:
                db.execute('PRAGMA journal_mode=WAL')
                db.execute('BEGIN IMMEDIATE')
                db.execute('CREATE TABLE IF NOT EXISTS run(config TEXT NOT NULL, accounted TEXT NOT NULL, '
                           'finished TEXT NOT NULL, stopped TEXT, auth_blocked INTEGER NOT NULL)')
                db.execute('CREATE TABLE IF NOT EXISTS calls(id TEXT PRIMARY KEY, project TEXT NOT NULL, data TEXT NOT NULL)')
                db.execute('CREATE INDEX IF NOT EXISTS calls_by_project ON calls(project)')
                db.execute('CREATE INDEX IF NOT EXISTS active_or_failed ON calls(project) WHERE ' + ACTIVE_OR_FAILED)
                current = db.execute('SELECT config FROM run').fetchone()
                if current is None:
                    if not created and self.json_path is None:
                        raise ValueError('missing existing spending state; refusing reset')
                    state = {'version': 1, 'config': config, 'calls': []}
                    if self.json_path and os.fstat(owned.fileno()).st_size:
                        state = json.load(owned)
                    if state.get('version') != 1 or state.get('config') != config:
                        raise ValueError('ledger configuration mismatch')
                    rows = state['calls']
                    used = sum((Decimal(r['accounted']) for r in rows), Decimal(0))
                    done = sum((Decimal(r['accounted']) for r in rows if r['finished']), Decimal(0))
                    stop = state.get('spending_stop')
                    db.execute('INSERT INTO run VALUES (?,?,?,?,?)', (json.dumps(config), str(used), str(done),
                               json.dumps(stop) if stop else None, any(r['http_status'] in (401, 403) for r in rows)))
                    db.executemany('INSERT INTO calls VALUES (?,?,?)',
                                   [(r['id'], r['project'], json.dumps(r)) for r in rows])
                elif new_run or json.loads(current[0]) != config:
                    raise ValueError('ledger configuration mismatch')
            if self.json_path and not os.fstat(owned.fileno()).st_size:
                self._export(owned)

    def connect(self):
        if self.json_path and not self.json_path.exists():
            raise FileNotFoundError(self.json_path)
        return sqlite3.connect(self.database.resolve().as_uri() + '?mode=rw', uri=True, timeout=30)

    @contextmanager
    def write(self):
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            yield db
            changed = db.total_changes
        if self.json_path and changed:
            # Callers explicitly using the historical JSON filename still receive
            # live JSON. Public runs export once after all proxy workers drain.
            with self.json_path.open('r+b') as output:
                fcntl.flock(output, fcntl.LOCK_EX)
                self._export(output)

    def capture(self, projects, cursor=None, pending=()):
        """A turn reads its new calls plus any older calls that could still settle."""
        projects = set(projects or ())
        with closing(self.connect()) as db:
            db.execute('BEGIN')
            clauses, args = [], []
            capture = {'calls': []}
            if projects:
                clauses.append('project IN (' + ','.join('?' for _ in projects) + ')')
                args.extend(projects)
            if cursor == 'start':
                capture['cursor'] = db.execute('SELECT COALESCE(MAX(rowid),0) FROM calls').fetchone()[0]
                clauses.append('(' + ACTIVE_OR_FAILED + ')')
            elif cursor is not None:
                after = int(cursor)
                if not 0 <= after < 2**63:
                    raise ValueError('Invalid usage cursor')
                clauses.append('rowid > ?')
                args.append(after)
                if pending:
                    # A single OR can make SQLite rescan all calls for a project.
                    # Older IDs and the new rowid range are disjoint and already ordered.
                    pending = tuple(pending)
                    marks = ','.join('?' for _ in pending)
                    older = db.execute(f'SELECT rowid, project, data FROM calls WHERE id IN ({marks}) ORDER BY rowid', pending)
                    capture['calls'].extend(json.loads(data) for seq, project, data in older
                                            if seq <= after and (not projects or project in projects))
            where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
            rows = db.execute('SELECT data FROM calls' + where + ' ORDER BY rowid', args)
            capture['calls'].extend(json.loads(data) for data, in rows)
            return capture

    def state(self):
        with closing(self.connect()) as db:
            db.execute('BEGIN')
            result = {'version': 1, 'config': self.config,
                      'calls': [json.loads(r[0]) for r in db.execute('SELECT data FROM calls ORDER BY rowid')]}
            stop, = db.execute('SELECT stopped FROM run').fetchone()
            if stop:
                result['spending_stop'] = json.loads(stop)
            return result

    def _export(self, stream):
        stream.seek(0)
        stream.write(json.dumps(self.state(), separators=(',', ':')).encode())
        stream.truncate()
        stream.flush()
        os.fsync(stream.fileno())
