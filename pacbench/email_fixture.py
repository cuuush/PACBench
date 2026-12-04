"""Reusable RFC 5322 mailbox and read-only TLS IMAP fixture, without provider APIs.

Synthetic Inbox/Sent mail is served over the same protocol as a local mail bridge.
No expected facts, extraction or archive writes participate in this transport.
"""
from __future__ import annotations

import fcntl
import imaplib
import json
import os
import re
import secrets
import shlex
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime, formataddr
from pathlib import Path
from types import SimpleNamespace

from .evidence_store import save
from .imessage_fixture import identity
from .loopback import serving


def mail_address(name):
    return identity(name)['uid'].lower() + '@mail.example.test'


OBSERVED_HEADERS = 'observed-email-headers-v2'


def _certificate(root, env=None):
    cert, key = root/'cert.pem', root/'key.pem'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1',
                    '-nodes', '-days', '1', '-subj', '/CN=localhost', '-addext', 'subjectAltName=IP:127.0.0.1',
                    '-keyout', str(key), '-out', str(cert)], check=True, capture_output=True, env=env)
    return cert, key


def append_emails(path, messages, *, observed_headers_only=False):
    """Persist stable UIDs, Message-IDs and reply headers across daily snapshots."""
    path = Path(path)
    exists = path.exists()
    mailbox = json.loads(path.read_text()) if exists else {'version': 1, 'messages': []}
    if exists and (mailbox.get('header_condition') == OBSERVED_HEADERS) != observed_headers_only:
        raise ValueError('Email header condition differs from existing snapshot')
    if observed_headers_only:
        mailbox['header_condition'] = OBSERVED_HEADERS
    known = {}
    message_ids = set()
    counts = Counter()
    threads = defaultdict(list)
    original_count = len(mailbox['messages'])
    for row in mailbox['messages']:
        known[row['source']['source_id']] = row['source']
        message_ids.add(row['message_id'])
        counts[row['folder']] += 1
        if not observed_headers_only:
            threads[row['source']['thread']].append(row['message_id'])
    for source in sorted(messages, key=lambda m: (m['written_at'], m['source_id'])):
        if source['channel'] != 'email':
            raise ValueError('Email fixture requires email source messages')
        if source['source_id'] in known:
            if known[source['source_id']] != source:
                raise ValueError('Conflicting email replay')
            continue
        metadata = source.get('structured') or {}
        roster = metadata.get('participants', [])
        subject = metadata.get('email_subject')
        if ('Me' not in roster or source['sender'] not in roster or len(roster) < 2
                or len(set(roster)) != len(roster) or not subject
                or not isinstance(source['from_owner'], bool)
                or source['from_owner'] != (source['sender']=='Me')):
            raise ValueError('Email needs declared recipients, subject and ownership')
        own_id = '<' + str(uuid.uuid5(uuid.NAMESPACE_URL, source['source_id'])) + '@mail.example.test>'
        headers = metadata.get('email_headers', {}) if observed_headers_only else {}
        if (not isinstance(headers,dict) or set(headers) - {'To','Cc','Message-ID','In-Reply-To','References'}
                or any(not isinstance(v,str) or '\r' in v or '\n' in v for v in headers.values())):
            raise ValueError('Invalid observed email headers')
        own_id = headers.get('Message-ID', own_id)
        if own_id in message_ids:
            raise ValueError('Duplicate source Message-ID')
        msg = EmailMessage(policy=SMTP)
        msg['From'] = formataddr((source['sender'], mail_address(source['sender'])))
        if not observed_headers_only:
            msg['To'] = ', '.join(formataddr((p, mail_address(p))) for p in roster if p != source['sender'])
        msg['Date'] = format_datetime(datetime.fromisoformat(source['written_at']))
        msg['Message-ID'] = own_id
        earlier = threads.get(source['thread'], ())
        msg['Subject'] = ('Re: ' if earlier else '') + subject
        if observed_headers_only:
            for name, value in headers.items():
                if name != 'Message-ID':
                    msg[name] = value
        elif earlier:
            msg['In-Reply-To'] = earlier[-1]
            msg['References'] = ' '.join(earlier)
        body = source['text']
        if re.search(r'\r(?!\n)', body):
            # The text encoder converts a literal CR to a new SMTP line.
            msg.set_content(body.encode('utf-8'), maintype='text', subtype='plain', params={'charset':'utf-8'})
        else:
            msg.set_content(body)
        folder = 'Sent' if source['from_owner'] else 'INBOX'
        counts[folder] += 1
        row = {'source': source, 'folder': folder, 'uid': counts[folder],
               'message_id': own_id, 'rfc822': msg.as_bytes().decode('utf-8')}
        if observed_headers_only:
            row['transport_assigned_headers'] = ['From'] + ([] if 'Message-ID' in headers else ['Message-ID'])
        mailbox['messages'].append(row)
        known[source['source_id']] = source
        message_ids.add(own_id)
        if not observed_headers_only:
            threads[source['thread']].append(own_id)
    if not exists or len(mailbox['messages']) != original_count:
        save(path, mailbox)
    return {'format': 'RFC5322 over read-only TLS IMAP', 'message_count': len(mailbox['messages']),
            'limitations': ['Synthetic mailbox; not a running Proton Bridge',
                            'Text-only messages; no attachments, delivery or read receipts']}


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.do_handshake()
        self.wfile.write(b'* OK [CAPABILITY IMAP4rev1] Synthetic mailbox ready\r\n')
        authenticated = False
        folder = None
        for raw in self.rfile:
            parts = shlex.split(raw.decode('utf-8').strip())
            if len(parts) < 2:
                break
            tag, command, *args = parts
            command = command.upper()
            status = 'OK'
            if command == 'CAPABILITY':
                self.wfile.write(b'* CAPABILITY IMAP4rev1\r\n')
            elif command == 'LOGIN':
                authenticated = args == [self.server.user, self.server.password]
                status = 'OK' if authenticated else 'NO'
            elif command == 'LOGOUT':
                self.wfile.write(b'* BYE Closing mailbox\r\n')
            elif not authenticated:
                status = 'NO'
            elif command == 'LIST':
                self.wfile.write(b'* LIST () "/" "Sent"\r\n* LIST () "/" "INBOX"\r\n')
            elif command in ('SELECT', 'EXAMINE'):
                folder = args[0]
                if folder not in self.server.folders:
                    folder = None
                    status = 'NO'
                else:
                    count = len(self.server.folders[folder])
                    self.wfile.write(f'* {count} EXISTS\r\n* OK [UIDVALIDITY 1]\r\n'.encode())
            elif command == 'STATUS':
                self.wfile.write(f'* STATUS "{args[0]}" (UIDVALIDITY 1)\r\n'.encode())
            elif command == 'UID' and folder:
                subcommand = args[0].upper()
                by_uid = self.server.folders[folder]
                if subcommand == 'SEARCH':
                    rows = by_uid.values()
                    criteria = ' '.join(args[1:]).strip('()')
                    match = re.fullmatch(r'UID (\d+):\*(?: SINCE \d{2}-[A-Za-z]{3}-\d{4})?', criteria, re.I)
                    by_id = re.fullmatch(r'HEADER MESSAGE-ID (<[^<>]+>)', criteria, re.I)
                    if not match and not by_id and criteria.upper()!='ALL':
                        self.wfile.write(f'{tag} BAD Unsupported search criteria\r\n'.encode())
                        self.server.commands.append({'command':command,'operation':'SEARCH','folder':folder,'status':'BAD'})
                        continue
                    if match:
                        rows = [r for r in rows if r['uid'] >= int(match[1])]
                    if by_id:
                        rows = [r for r in rows if r['message_id'] == by_id[1]]
                    since = re.search(r'SINCE (\d{2}-[A-Za-z]{3}-\d{4})', criteria, re.I)
                    if since:
                        floor = datetime.strptime(since[1], '%d-%b-%Y').date()
                        rows = [r for r in rows if datetime.fromisoformat(r['source']['written_at']).date() >= floor]
                    ids = ' '.join(str(r['uid']) for r in rows)
                    self.wfile.write(f'* SEARCH {ids}\r\n'.encode())
                elif subcommand == 'FETCH':
                    row = by_uid.get(int(args[1]))
                    if row:
                        fields = ' '.join(args[2:]).upper()
                        prefix = f'* {row["uid"]} FETCH (UID {row["uid"]}'
                        if 'INTERNALDATE' in fields:
                            source = row['source']
                            stamp = datetime.fromisoformat(source.get('arrived_at') or source['written_at'])
                            value = stamp.strftime('%d-%b-%Y %H:%M:%S %z')
                            prefix += f' INTERNALDATE "{value}"'
                        if fields == '(INTERNALDATE)':
                            self.wfile.write((prefix + ')\r\n').encode())
                        else:
                            data = row['rfc822'].encode('utf-8')
                            header_only = 'HEADER.FIELDS' in fields
                            if header_only:
                                data = data.split(b'\r\n\r\n', 1)[0] + b'\r\n\r\n'
                            body = 'BODY[HEADER]' if header_only else 'BODY[]'
                            self.wfile.write(f'{prefix} {body} {{{len(data)}}}\r\n'.encode())
                            self.wfile.write(data + b')\r\n')
                else:
                    status = 'BAD'
            else:
                status = 'BAD'
            self.server.commands.append({'command': command, 'operation': args[0] if command == 'UID' else None,
                                         'folder': folder, 'status': status})
            self.wfile.write(f'{tag} {status} {command} completed\r\n'.encode())
            if command == 'LOGOUT':
                break


class MailboxServer(socketserver.ThreadingTCPServer):
    """Ephemeral localhost TLS IMAP endpoint exposing the currently released snapshot."""
    def __init__(self, path):
        self.replace_messages(json.loads(Path(path).read_text())['messages'])
        self.commands = []
        self.user = mail_address('Me')
        self.password = secrets.token_urlsafe(24)
        self.connections = set()
        self.connection_lock = threading.Lock()

    def replace_messages(self, messages):
        folders = {'INBOX': {}, 'Sent': {}}
        for row in messages:
            folder = folders[row['folder']]
            if row['uid'] in folder:
                raise ValueError('Duplicate UID within mailbox folder')
            folder[row['uid']] = row
        self.folders = folders
        self.messages = messages

    def get_request(self):
        sock, address = super().get_request()
        try:
            # IMAP literals and their tagged completion are separate small TLS writes.
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            client = self.context.wrap_socket(sock, server_side=True, do_handshake_on_connect=False)
        except BaseException:
            sock.close()
            raise
        with self.connection_lock:
            self.connections.add(client)
        return client, address

    def close_request(self, request):
        with self.connection_lock:
            self.connections.discard(request)
        super().close_request(request)

    def handle_error(self, request, client_address):
        if not isinstance(sys.exception(), (ssl.SSLEOFError, ConnectionError)):
            super().handle_error(request, client_address)

    def server_close(self):
        # Release reads and TLS handshakes on this read-only fixture before joining workers.
        with self.connection_lock:
            for client in self.connections:
                try:
                    socket.socket.shutdown(client, socket.SHUT_RDWR)
                except OSError:
                    pass
        super().server_close()

    def __enter__(self):
        with tempfile.TemporaryDirectory(prefix='pacbench-imap-') as tmp:
            self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.context.load_cert_chain(*_certificate(Path(tmp)))
        super().__init__(('127.0.0.1', 0), _Handler)
        self.port = self.server_address[1]
        self._serving = serving(self)
        self._serving.__enter__()
        return self

    def __exit__(self, *exc):
        self._serving.__exit__(*exc)


PYMAP_VERSION = '0.36.7'

_command_logs = {}
_log_lock = threading.Lock()
_observing = False


def _observe_command(event, args):
    if event != 'imaplib.send':
        return
    connection, data = args
    if connection.host != '127.0.0.1':
        return
    with _log_lock:
        commands = _command_logs.get(connection.port)
        if commands is None:
            return
        # Keep only the operation. Login arguments and message literals are private.
        if re.fullmatch(rb'[A-Z]+\d+ STARTTLS\r\n', data):
            commands.append({'command': 'STARTTLS', 'operation': 'STARTTLS'})
        else:
            match = re.fullmatch(rb'[A-Z]+\d+ UID (FETCH|SEARCH) [^\r\n]+\r\n', data)
            if match:
                commands.append({'command': 'UID', 'operation': match[1].decode()})


@contextmanager
def _record_commands(port):
    global _observing
    commands = []
    with _log_lock:
        if not _observing:
            # CPython audit hooks are permanent. Install once across all trials.
            sys.addaudithook(_observe_command)
            _observing = True
        _command_logs[port] = commands
    try:
        yield commands
    finally:
        with _log_lock:
            del _command_logs[port]


def _ok(result):
    status, data = result
    if status != 'OK':
        raise RuntimeError(f'Maildir IMAP request failed ({status})')
    return data


def populate(client, messages, *, verify_only=False):
    """Require an exact historical prefix, then APPEND and fetch back this snapshot."""
    imported = 0
    folders = {}
    cursors = {}
    for folder in ('INBOX', 'Sent'):
        expected = [m for m in messages if m['folder'] == folder]
        if not any(_ok(client.list('""', folder))):
            if verify_only:
                raise ValueError('Audited mailbox folder is missing')
            _ok(client.create(folder))
        _ok(client.select(folder, readonly=True))
        existing = _ok(client.uid('SEARCH', None, 'ALL'))[0].split()
        if len(existing) > len(expected):
            raise ValueError('IMAP mailbox already contains later or unrelated mail')
        if verify_only and len(existing) != len(expected):
            raise ValueError('Audited mailbox does not contain the complete snapshot')
        for i, uid in enumerate(existing):
            _verify_message(client, uid, expected[i])
        uids = existing
        additions = expected[len(existing):]
        if additions:
            for row in additions:
                stamp = datetime.fromisoformat(row['source'].get('arrived_at') or row['source']['written_at'])
                _ok(client.append(folder, None, stamp, row['rfc822'].encode()))
            imported += len(additions)
            _ok(client.select(folder, readonly=True))
            uids = _ok(client.uid('SEARCH', None, 'ALL'))[0].split()
            if len(uids) != len(expected) or uids[:len(existing)] != existing:
                raise ValueError('IMAP mailbox UID prefix or snapshot count differs')
            for uid, row in zip(uids[len(existing):], additions):
                _verify_message(client, uid, row)
        folders[folder] = len(uids)
        validity = client.response('UIDVALIDITY')[1]
        if not validity or not validity[0] or not validity[0].isdigit():
            raise ValueError('Maildir server did not expose folder UIDVALIDITY')
        cursors[folder] = {'uidvalidity':int(validity[0]), 'highest_uid':int(uids[-1]) if uids else 0}
    return {'appended': imported, 'verified_by_folder': folders, 'server_cursors':cursors, 'readback_comparison': 'RFC5322 header folding and CRLF/LF equivalence'}


def fetch_mail_bytes(client, uid, arrived_at):
    """Read one message and validate its UID and INTERNALDATE in the same IMAP reply."""
    data = _ok(client.uid('FETCH', uid, '(UID INTERNALDATE BODY.PEEK[])'))
    if (len(data) != 2 or not isinstance(data[0], tuple) or not isinstance(data[1], bytes)
            or not data[1].endswith(b')')):
        raise ValueError('IMAP message fetch did not return its bytes')
    prefix, body = data[0]
    attributes = prefix + b' ' + data[1]
    if re.findall(rb'\bUID (\d+)\b', attributes) != [uid]:
        raise ValueError('IMAP returned a different message UID')
    match = re.search(rb'\bINTERNALDATE "([^"]+)"', attributes)
    if not match or datetime.strptime(match[1].decode(), '%d-%b-%Y %H:%M:%S %z') != arrived_at:
        raise ValueError('IMAP internal delivery date differs from source arrival')
    return body


def _verify_message(client, uid, expected):
    source = expected['source']
    body = fetch_mail_bytes(client, uid, datetime.fromisoformat(source.get('arrived_at') or source['written_at']))
    def canonical(raw):
        headers, separator, body = raw.replace(b'\r\n', b'\n').partition(b'\n\n')
        if not separator:
            raise ValueError('Invalid RFC 5322 message')
        # The on-disk Maildir library refolds headers when serializing them.
        return re.sub(rb'\n[ \t]+', b' ', headers), body
    if canonical(body) != canonical(expected['rfc822'].encode()):
        raise ValueError('Stored IMAP headers or body differ from frozen mail')


@contextmanager
def maildir_server(snapshot, state, python, *, verify_only=False):
    """Keep mail and UIDs across nights. The server only binds loopback."""
    state = Path(state).absolute()
    marker = state/'.pacbench-maildir-owner'
    if state != state.resolve():
        raise ValueError('Synthetic mailbox storage must be a run-owned directory')
    if verify_only and not state.is_dir():
        raise ValueError('Audited mailbox is missing')
    try:
        state.mkdir(mode=0o700)
    except FileExistsError:
        if not marker.is_file() or marker.is_symlink() or marker.read_text() != 'PACBench synthetic Maildir v1\n':
            raise ValueError('Refusing to use an existing unowned mailbox')
    else:
        marker.write_text('PACBench synthetic Maildir v1\n')
    with marker.open('r') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if any(p.is_symlink() for p in state.rglob('*')):
            raise ValueError('Unexpected symlink in private Maildir state')
        with _start_server(snapshot, state, python, verify_only=verify_only) as server:
            yield server


@contextmanager
def _start_server(snapshot, state, python, *, verify_only):
    messages = json.loads(Path(snapshot).read_text())['messages']
    user = mail_address('Me')
    password = secrets.token_urlsafe(32)
    # pymap natively supports passwd/shadow-format account files under its
    # Maildir root. Generate the salted hash with its own installed library.
    with tempfile.TemporaryDirectory(prefix='imap-', dir=state) as tmp:
        work = Path(tmp)
        env = {'HOME': tmp, 'PATH': os.defpath, 'TMPDIR': tmp, 'LANG': 'C.UTF-8'}
        version, hashed = subprocess.check_output([str(python), '-c',
            'import sys; from importlib.metadata import version; from pysasl.hashing import BuiltinHash; '
            'print(version("pymap")); print(BuiltinHash().hash(sys.stdin.read()))'],
            input=password, text=True, env=env).splitlines()
        if version != PYMAP_VERSION:
            raise ValueError(f'Expected pymap {PYMAP_VERSION}, found {version}')
        (state/'pymap-etc-passwd').write_text(f'{user}:x::::mail:\n')
        (state/'pymap-etc-shadow').write_text(f'{user}:{hashed}:::::::\n')
        cert, key = _certificate(work, env)
        context = ssl.create_default_context(cafile=str(cert))
        with socket.socket() as reservation:
            reservation.bind(('127.0.0.1', 0))
            port = reservation.getsockname()[1]
        process = subprocess.Popen([str(python), '-c', 'from pymap.main import main; main()', '--host', '127.0.0.1',
                                    '--port', str(port), '--cert', str(cert), '--key', str(key),
                                    'maildir', str(state.resolve())], cwd=work, env=env,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 10
            while process.poll() is None:
                try:
                    client = imaplib.IMAP4('127.0.0.1', port, timeout=3)
                    break
                except ConnectionRefusedError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('Maildir IMAP did not start')
                    time.sleep(.05)
            else:
                raise RuntimeError(f'Maildir IMAP server exited ({process.returncode})')
            with client:
                _ok(client.starttls(context))
                _ok(client.login(user, password))
                receipt = populate(client, messages, verify_only=verify_only)
            with _record_commands(port) as commands:
                yield SimpleNamespace(user=user, password=password, port=port, commands=commands,
                                      deployment={'server':'pymap', 'version':version,
                                                  'security':'STARTTLS', **receipt})
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def email_server(snapshot, root, *, verify_only=False):
    python = os.environ.get('PACBENCH_IMAP_SERVER_PYTHON')
    if python:
        return maildir_server(snapshot, Path(root)/'synthetic-maildir', python, verify_only=verify_only)
    if json.loads(Path(snapshot).read_text()).get('header_condition') == OBSERVED_HEADERS:
        raise ValueError('V2 email collection requires the isolated IMAP server runtime')
    return MailboxServer(snapshot)
