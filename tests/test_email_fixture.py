"""Protocol/source checks, including the real Memcal IMAP reader when installed."""
import imaplib
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import threading
from email import message_from_bytes
from pathlib import Path
from types import SimpleNamespace

import pytest

from pacbench.workflows.delivery import prepare_sources
from pacbench.email_fixture import MailboxServer,append_emails,mail_address
from pacbench.imessage_fixture import identity


def email(id, sender, text, stamp, thread='ben-email'):
    return {'source_id':id,'channel':'email','thread':thread,'sender':sender,
            'text':text,'from_owner':sender=='Me','written_at':stamp,'collected_at':stamp,
            'structured':{'participants':['Me','Ben'],'email_subject':'Thursday dinner'}}


def exchange():
    return [email('incoming','Ben','Can we move our dinner to Saturday?', '2026-10-06T07:00:00-04:00'),
            email('reply','Me','Saturday works, same time.', '2026-10-06T07:10:00-04:00')]


def test_mailbox_tls_headers_references_folders_and_replay(tmp_path, monkeypatch):
    from pacbench.email_fixture import _Handler
    handle = _Handler.handle
    options = []

    def observe_socket(handler):
        options.append(handler.request.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY))
        handle(handler)

    monkeypatch.setattr(_Handler, 'handle', observe_socket)
    rows=exchange();path=tmp_path/'mailbox.json'
    append_emails(path,rows)
    before=path.read_bytes()
    before_stat=path.stat()
    append_emails(path,rows)
    assert (path.stat().st_ino,path.stat().st_mtime_ns) == (before_stat.st_ino,before_stat.st_mtime_ns)
    assert path.read_bytes()==before
    with pytest.raises(ValueError,match='Conflicting'):
        append_emails(path,[{**rows[0],'text':'changed'}])
    with MailboxServer(path) as server:
        context=ssl._create_unverified_context()  # synthetic localhost certificate
        with imaplib.IMAP4_SSL('127.0.0.1',server.port,ssl_context=context) as client:
            assert client.login(server.user,server.password)[0]=='OK'
            assert client.select('INBOX',readonly=True)==('OK',[b'1'])
            assert client.uid('SEARCH',None,'UID 1:*')[1]==[b'1']
            assert client.uid('SEARCH',None,'UID 2:*')[1]==[b'']
            assert client.response('UIDVALIDITY')[1] == [b'1']
            assert client.uid('FETCH','1','(INTERNALDATE)')[1] == [b'1 (UID 1 INTERNALDATE "06-Oct-2026 07:00:00 -0400")']
            wire = client.uid('FETCH','1','(BODY.PEEK[])')[1][0][1]
            assert wire == server.messages[0]['rfc822'].encode()
            first=message_from_bytes(wire)
            assert first['From'].endswith('<'+mail_address('Ben')+'>')
            assert first.get_payload(decode=True).decode().strip()==rows[0]['text']
            assert client.select('Sent',readonly=True)[0]=='OK'
            assert client.response('UIDVALIDITY')[1] == [b'1']
            assert client.uid('FETCH','1','(INTERNALDATE)')[1] == [b'1 (UID 1 INTERNALDATE "06-Oct-2026 07:10:00 -0400")']
            wire = client.uid('FETCH','1','(BODY.PEEK[])')[1][0][1]
            assert wire == server.messages[1]['rfc822'].encode()
            reply=message_from_bytes(wire)
            assert reply['In-Reply-To']==first['Message-ID']
            assert reply['References']==first['Message-ID']
            assert reply['Subject']=='Re: Thursday dinner'
            assert client.status('Sent','(UIDVALIDITY)')[1]==[b'"Sent" (UIDVALIDITY 1)']
        assert options == [1]
        assert all(c['status']=='OK' for c in server.commands)


def test_email_daily_snapshot_has_no_future_messages_and_shared_contact(tmp_path):
    rows=exchange()
    later={**rows[1],'written_at':'2026-10-07T07:10:00-04:00','collected_at':'2026-10-07T07:10:00-04:00'}
    schedule=prepare_sources(tmp_path,[rows[0],later],'America/New_York')
    for i,row in enumerate(schedule,1):
        source=tmp_path/'sources'/row['id']
        mailbox=json.loads((source/'mailbox.json').read_text())
        assert len(mailbox['messages'])==i
        assert all(m['source']['written_at'][:10]<=row['id'] for m in mailbox['messages'])
        vcf=(source/'chat.contacts.vcf').read_text()
        assert identity('Ben')['handle'] in vcf and mail_address('Ben') in vcf


def test_unchanged_daily_mailbox_receipt_requires_the_previous_bytes(tmp_path, monkeypatch):
    from pacbench.workflows import delivery
    from tests.test_imessage_membership import message

    mail = exchange()[0]
    chat = message('new-chat', '2026-10-12T17:00:00-04:00')
    copy = delivery.shutil.copyfile
    def corrupt(src, dest):
        copy(src, dest)
        if dest.name == 'mailbox.json':
            dest.write_bytes(b'{"messages":[]}\n')
    monkeypatch.setattr(delivery.shutil, 'copyfile', corrupt)
    with pytest.raises(ValueError, match='mailbox differs from the previous release'):
        prepare_sources(tmp_path, [mail, chat], 'America/New_York', observed_email_headers_only=True)


def test_stalled_tls_client_cannot_block_native_reads_or_mailbox_close(tmp_path):
    path = tmp_path/'mailbox.json'
    append_emails(path, exchange())
    with socket.socket() as idle:
        guard = threading.Timer(8, idle.close)
        guard.start()
        try:
            with MailboxServer(path) as server:
                idle.connect(('127.0.0.1',server.port))
                with imaplib.IMAP4_SSL('127.0.0.1', server.port, timeout=3,
                                      ssl_context=ssl._create_unverified_context()) as client:
                    client.login(server.user, server.password)
                    assert client.select('INBOX', readonly=True) == ('OK',[b'1'])
                    server.replace_messages([])
                    assert client.uid('SEARCH', None, 'ALL')[1] == [b'']
            assert idle.fileno() >= 0
            assert not server.connections
        finally:
            guard.cancel()
            guard.join()


def test_snapshot_tracks_ids_threads_and_folder_uids_across_releases(tmp_path):
    path = tmp_path/'mailbox.json'
    first, second = exchange()
    unrelated = {**second, 'source_id':'other','thread':'another'}
    third = {**first, 'source_id':'third','written_at':'2026-10-07T07:00:00-04:00'}
    append_emails(path, [first, second, unrelated])
    append_emails(path, [second, third])
    rows = json.loads(path.read_bytes())['messages']
    last = rows[-1]
    previous = [r['message_id'] for r in rows[:-1] if r['source']['thread'] == first['thread']]
    message = message_from_bytes(last['rfc822'].encode())
    assert message['References'].split() == previous
    assert message['In-Reply-To'].strip() == previous[-1]
    assert [(r['folder'],r['uid']) for r in rows] == [('INBOX',1),('Sent',1),('Sent',2),('INBOX',2)]

    observed = tmp_path/'observed.json'
    metadata = {**first['structured'], 'email_headers':{'Message-ID':'<duplicate@example.test>'}}
    append_emails(observed, [{**first,'structured':metadata}], observed_headers_only=True)
    before = observed.read_bytes()
    with pytest.raises(ValueError, match='Duplicate source Message-ID'):
        append_emails(observed, [{**third,'structured':metadata}], observed_headers_only=True)
    assert observed.read_bytes() == before


def test_maildir_observation_uses_one_hook_and_scopes_commands_by_port(monkeypatch):
    from pacbench import email_fixture as fixture
    hooks = []
    monkeypatch.setattr(sys, 'addaudithook', hooks.append)
    monkeypatch.setattr(fixture, '_observing', False)
    local = SimpleNamespace(host='127.0.0.1', port=301)
    with fixture._record_commands(301) as first, fixture._record_commands(302) as second:
        hook, = hooks
        hook('imaplib.send', (local, b'AB1 LOGIN user private\r\n'))
        hook('imaplib.send', (local, b'AB2 UID FETCH 1 (BODY.PEEK[])\r\n'))
        hook('imaplib.send', (SimpleNamespace(host='127.0.0.1',port=302), b'AB3 STARTTLS\r\n'))
    with fixture._record_commands(301) as next_run:
        hook('imaplib.send', (local, b'AB4 UID SEARCH ALL\r\n'))
    hook('imaplib.send', (local, b'AB5 UID SEARCH ALL\r\n'))
    assert len(hooks) == 1
    assert first == [{'command':'UID','operation':'FETCH'}]
    assert second == [{'command':'STARTTLS','operation':'STARTTLS'}]
    assert next_run == [{'command':'UID','operation':'SEARCH'}]
    assert not fixture._command_logs


def test_combined_fetch_verifies_uid_date_and_bytes_on_either_side_of_literal(tmp_path):
    from pacbench.email_fixture import _verify_message
    path = tmp_path/'mailbox.json'
    append_emails(path, exchange())
    row = json.loads(path.read_bytes())['messages'][0]
    body = row['rfc822'].encode()
    attrs = b'UID 1 INTERNALDATE "06-Oct-2026 07:00:00 -0400"'
    def verify(prefix, literal, suffix):
        def uid(*args):
            assert args == ('FETCH', b'1', '(UID INTERNALDATE BODY.PEEK[])')
            return 'OK', [(prefix, literal), suffix]
        _verify_message(SimpleNamespace(uid=uid), b'1', row)
    verify(b'1 (' + attrs + b' BODY[] {123}', body, b')')
    verify(b'1 (BODY[] {123}', body, attrs + b')')
    with pytest.raises(ValueError, match='UID'):
        verify(b'1 (BODY[] {123}', body, attrs.replace(b'UID 1',b'UID 10') + b')')
    with pytest.raises(ValueError, match='delivery date'):
        verify(b'1 (BODY[] {123}', body, attrs.replace(b'06-Oct',b'07-Oct') + b')')
    with pytest.raises(ValueError, match='headers or body'):
        verify(b'1 (BODY[] {123}', body + b'x', attrs + b')')


def test_mailbox_rejects_inconsistent_owner_metadata(tmp_path):
    with pytest.raises(ValueError,match='ownership'):
        append_emails(tmp_path/'mailbox.json',[{**exchange()[0],'from_owner':True}])


def test_document_audit_accepts_utf8_smtp_and_rejects_changed_body(tmp_path):
    from pacbench.document_audit import audit_ingestion
    from pacbench.workflows.source_plan import VERSION, processing_at
    from pacbench.evidence_store import save
    rows=[email('unicode', 'Ben', 'Confirmed — café at seven.\nSee you there!',
                '2026-10-06T07:00:00-04:00')]
    schedule=prepare_sources(tmp_path,rows,'America/New_York')
    arm=tmp_path/'repeat-1/mem0';row=schedule[0]
    meta=json.loads((tmp_path/'sources'/row['id']/'source.json').read_text())
    save(arm/row['file'], {'provider':'mem0','version':VERSION,'at':row['at'],
         'source_ids':row['source_ids'],'document_sha256':meta['document_sha256'],
         'hermes_ingestion_turns':0,'ready':True,'state':'ready','returncode':0,
         'processing_at':processing_at(row['at'],'mem0','America/New_York')})
    summary={'ingestion_schedule':schedule,'ingestion_version':VERSION,
             'process_timezone':'America/New_York'}
    save(arm/'pre-recall-isolation.json',{'hermes_sessions_before_recall':[],
         'builtin_memory_before_recall':{}})
    import sqlite3
    (arm/'hermes-home').mkdir()
    with sqlite3.connect(arm/'hermes-home/state.db') as db:
        db.execute('CREATE TABLE messages (id,session_id,role,content)')
        db.execute('CREATE TABLE sessions (id)')
        db.execute("INSERT INTO messages VALUES (1,'recall','user','When is dinner?')")
        db.execute("INSERT INTO sessions VALUES ('recall')")
    save(arm/'recall.json',{'session_id':'recall','prompt':'When is dinner?',
         'at':'2026-10-07T09:00:00-04:00'})
    assert audit_ingestion(tmp_path,arm,rows,summary)==[]
    path=tmp_path/'sources'/row['id']/'mailbox.json'
    mailbox=json.loads(path.read_text())
    mailbox['messages'][0]['rfc822']=mailbox['messages'][0]['rfc822'].replace('seven','eight')
    save(path,mailbox)
    assert 'email body differs from source' in audit_ingestion(tmp_path,arm,rows,summary)


def test_each_distinct_email_is_decoded_once_across_checkpoints(tmp_path, monkeypatch):
    import email as smtp
    from pacbench.document_audit import audit_sources

    messages = [email(str(day), 'Ben', f'Coffee on day {day} — confirmed.', f'2026-10-0{day}T08:00:00+00:00')
                for day in (1, 2, 3)]
    schedule = prepare_sources(tmp_path, messages, 'UTC', observed_email_headers_only=True)
    summary = {'ingestion_schedule':schedule, 'process_timezone':'UTC'}
    decoded = []
    def parse(wire):
        decoded.append(wire)
        return message_from_bytes(wire)
    monkeypatch.setattr(smtp, 'message_from_bytes', parse)
    assert audit_sources(tmp_path, messages, summary)[0] == []
    assert len(decoded) == 3

    path = tmp_path / 'sources' / schedule[-1]['id'] / 'mailbox.json'
    mailbox = json.loads(path.read_text())
    old = mailbox['messages'][0]
    old['rfc822'] = old['rfc822'].replace('Coffee', 'Dinner')
    mailbox['messages'][1]['folder'] = 'Sent'
    path.write_text(json.dumps(mailbox))
    decoded.clear()
    errors, _ = audit_sources(tmp_path, messages, summary)
    assert len(decoded) == 4
    assert {'source fixture changed', 'email ownership folder mismatch', 'email body differs from source'} <= set(errors)


def test_native_memcal_imap_reader_and_contacts_resolve_two_accounts(tmp_path):
    from pacbench.provider_versions import memcal_source
    repo=memcal_source(Path(__file__).resolve().parents[1])
    python=Path(__file__).resolve().parents[1]/'vendor/venv-hermes-isolated/bin/python'
    if not repo.exists() or not python.exists():
        pytest.skip('Optional sibling Memcal checkout/runtime not installed')
    rows=exchange()
    rows[0]['text'] += '\r\nSaturday at 7.\rBring a coat.'
    schedule=prepare_sources(tmp_path,rows,'America/New_York')
    from pacbench.document_audit import audit_sources
    assert audit_sources(tmp_path, rows, {'ingestion_schedule':schedule, 'process_timezone':'America/New_York'})[0] == []
    source=tmp_path/'sources'/schedule[0]['id']
    system_home=tmp_path/'system-home'
    target=system_home/'Library/Application Support/AddressBook/Sources/test/AddressBook-v22.abcddb'
    target.parent.mkdir(parents=True);shutil.copyfile(source/'chat.contacts.abcddb',target)
    with MailboxServer(source/'mailbox.json') as server:
        script='''
import json,os
from pathlib import Path
from memcal import db,identity
from memcal.config import Config
from memcal.sources import proton
cfg=Config(home=Path(os.environ['MEMCAL_HOME']))
cfg.ensure_dirs()
conn=db.open_db(cfg.db_path)
db.set_today('2026-10-06')
identity.import_contacts(conn)
with proton.Bridge(cfg) as bridge:
    assert bridge.select('INBOX')[0]
    incoming = proton.extract_text(bridge.message(1))
first=proton.ingest(conn,cfg)
again=proton.ingest(conn,cfg)
print(json.dumps({'read':first.read,'error':first.error,'replay_read':again.read,'incoming':incoming,
    'rows':[dict(r) for r in conn.execute('SELECT person,from_me,text,thread FROM archive')],
    'identities':[identity.resolve(conn,a) for a in json.loads(os.environ['TEST_ADDRESSES'])]}))
conn.close()
'''
        env={**os.environ,'PYTHONPATH':str(repo),'HOME':str(system_home),'TZ':'America/New_York',
             'MEMCAL_HOME':str(tmp_path/'memcal-home'),'PROTON_BRIDGE_HOST':'127.0.0.1',
             'PROTON_BRIDGE_PORT':str(server.port),'PROTON_BRIDGE_USER':server.user,
             'PROTON_BRIDGE_PASSWORD':server.password,
             'TEST_ADDRESSES':json.dumps([identity('Ben')['handle'],mail_address('Ben')])}
        proc=subprocess.run([str(python),'-c',script],env=env,cwd=tmp_path,capture_output=True,text=True,timeout=30)
        assert proc.returncode==0,proc.stderr
        result=json.loads(proc.stdout)
        assert result['incoming']==rows[0]['text']
        assert result['error'] is None and result['read']==2 and result['replay_read']==0
        assert result['identities']==['Ben','Ben']
        assert len(result['rows'])==2 and len({r['thread'] for r in result['rows']})==1
        assert all('Saturday' in r['text'] for r in result['rows'])


def test_v2_observed_headers_preserve_absence_and_literal_subject(tmp_path):
    from email import policy
    path = tmp_path/'mailbox.json'
    incoming, outgoing = exchange()
    outgoing['structured'] = {**outgoing['structured'], 'email_headers': {
        'Cc':'Desk <desk@example.test>', 'Message-ID':'<seen@example.test>'}}
    append_emails(path, [incoming, outgoing], observed_headers_only=True)
    a, b = json.loads(path.read_text())['messages']
    first, reply = (message_from_bytes(m['rfc822'].encode(),policy=policy.default) for m in (a,b))
    assert first['Subject'] == reply['Subject'] == 'Thursday dinner'
    assert all(m.get(k) is None for m in (first,reply) for k in ('To','In-Reply-To','References'))
    assert first.get('Cc') is None and str(reply['Cc']) == 'Desk <desk@example.test>'
    assert reply['Message-ID'] == '<seen@example.test>'
    assert a['transport_assigned_headers'] == ['From','Message-ID']
    assert b['transport_assigned_headers'] == ['From']
    with pytest.raises(ValueError, match='condition'):
        append_emails(path, [incoming])


def test_v2_requires_real_mailbox_runtime(tmp_path, monkeypatch):
    from pacbench.email_fixture import email_server
    path = tmp_path/'mailbox.json'
    append_emails(path, exchange(), observed_headers_only=True)
    monkeypatch.delenv('PACBENCH_IMAP_SERVER_PYTHON', raising=False)
    with pytest.raises(ValueError, match='requires'):
        email_server(path, tmp_path)


def test_maildir_rejects_later_prefix_and_preserves_unowned_state(tmp_path):
    from pacbench.email_fixture import maildir_server
    server_python = os.environ.get('PACBENCH_IMAP_SERVER_PYTHON')
    if not server_python:
        pytest.skip('Set PACBENCH_IMAP_SERVER_PYTHON to a private pinned pymap runtime')
    incoming, outgoing = exchange()
    earlier = tmp_path/'one.json'
    later = tmp_path/'two.json'
    append_emails(earlier, [incoming], observed_headers_only=True)
    append_emails(later, [incoming,outgoing], observed_headers_only=True)
    state = tmp_path/'service'
    for path, amount in ((earlier,1),(later,1),(later,0)):
        with maildir_server(path,state,server_python) as server:
            assert server.deployment['appended'] == amount
    with pytest.raises(ValueError, match='later or unrelated'):
        with maildir_server(earlier,state,server_python):
            pytest.fail('A mailbox with future messages must fail before collection')
    with pytest.raises(ValueError, match='missing'):
        with maildir_server(later,tmp_path/'absent',server_python,verify_only=True):
            pytest.fail('Read-only verification cannot provision a missing mailbox')
    assert not (tmp_path/'absent').exists()
    other = tmp_path/'unowned'
    other.mkdir()
    with pytest.raises(ValueError, match='unowned'):
        with maildir_server(earlier,other,server_python):
            pytest.fail('Cannot open unrelated mailbox')
    assert list(other.iterdir()) == []
