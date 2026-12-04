"""Incremental native extraction must not inherit a prior item's completion."""
from types import SimpleNamespace
import hashlib
import pytest
from provider_adapters.cognee_local import qualify_incremental_document,QualificationError

class Backend:
    url='http://127.0.0.1:8011'
    def __init__(self):self.docs={'old':'original'};self.writes=0
    def ensure_dataset(self,**kw):pass
    def list_datasets(self,**kw):return [{'id':'dataset','name':'pacbench_test'}]
    def list_dataset_data(self,**kw):return [{'id':i} for i in self.docs] if kw['offset']==0 else []
    def read_raw_data(self,**kw):return self.docs[kw['data_id']]
    def remember_permanent(self,**kw):
        self.writes+=1;self.docs['new']=kw['text']
        assert kw['session_ids']==[]
        return SimpleNamespace(raw={'status':'running'})
    def dataset_pipeline_status(self,**kw):return 'DATASET_PROCESSING_COMPLETED'


def status(completed):
    items=[{'id':'old','completed':True},{'id':'new','completed':completed}]
    return {'items':items,'total':2,'completed':1+int(completed),'pending':int(not completed)}


def qualify(b,read,**kwargs):
    return qualify_incremental_document(b,service_url=b.url,dataset='pacbench_test',text='next day raw thread',
        prior=[{'data_id':'old','source_sha256':hashlib.sha256(b'original').hexdigest()}],
        processing_status=read,sleep=lambda _:None,**kwargs)


def test_old_completed_run_does_not_pass_until_new_item_is_completed():
    b=Backend();observed=[]
    def read(**kw):
        observed.append(kw);return status(len(observed)>1)
    result=qualify(b,read)
    assert b.writes==1 and len(observed)==2
    assert result['item_completion_observations']==[status(False),status(True)]
    assert result['data_id']=='new' and result['processing_complete']


def test_pending_new_item_times_out_without_a_second_write():
    b=Backend();t=[0]
    def clock():t[0]+=.1;return t[0]
    with pytest.raises(QualificationError,match='deadline'):
        qualify(b,lambda **kw:status(False),clock=clock,timeout=3)
    assert b.writes==1


def test_changed_old_source_refuses_new_submission():
    b=Backend();b.docs['old']='changed'
    with pytest.raises(QualificationError,match='source changed'):qualify(b,lambda **kw:status(True))
    assert b.writes==0


def test_local_dataset_originals_are_fresh_and_new_upload_is_read_through_api(tmp_path):
    from unittest.mock import Mock

    backend = Backend()
    store = tmp_path / 'cognee-data'
    store.mkdir()
    original = store / 'earlier café.txt'
    original.write_bytes(b'original')
    new = store / 'next.txt'
    new.write_bytes(b'next day raw thread')
    paths = {'old':original, 'new':new}
    backend.list_dataset_data = lambda **kw: [dict(id=ident, datasetId='dataset', rawDataLocation=paths[ident].as_uri())
                                              for ident in backend.docs]
    backend.read_raw_data = Mock(side_effect=backend.read_raw_data)
    result = qualify(backend, lambda **kw: status(True), root=tmp_path)
    assert result['stored_source_verified'] and [c.kwargs['data_id'] for c in backend.read_raw_data.call_args_list] == ['new']
    del backend.docs['new']
    original.write_bytes(b'modified')
    with pytest.raises(QualificationError, match='source changed'):
        qualify(backend, lambda **kw: status(True), root=tmp_path)
    assert backend.writes == 1


def test_dataset_readback_stays_in_its_live_dataset_and_local_store(tmp_path):
    from unittest.mock import Mock
    from provider_adapters.cognee_local import dataset_documents, stored_bytes

    store = tmp_path / 'cognee-data'
    store.mkdir()
    outside = tmp_path / 'other.txt'
    outside.write_bytes(b'not this store')
    link = store / 'original'
    link.symlink_to(outside)
    row = {'id':'one', 'datasetId':'other', 'rawDataLocation':link.as_uri()}
    backend = Mock()
    backend.list_dataset_data.return_value = [row]
    with pytest.raises(QualificationError, match='another dataset'):
        dataset_documents(backend, 'ours', lambda: 1)
    row['datasetId'] = 'ours'
    with pytest.raises(ValueError, match='outside the run-owned store'):
        stored_bytes(backend, 'ours', row, store, 1)
    link.unlink()
    with pytest.raises(ValueError, match='missing'):
        stored_bytes(backend, 'ours', row, store, 1)
    link.write_bytes(b'\xff')
    with pytest.raises(UnicodeDecodeError):
        stored_bytes(backend, 'ours', row, store, 1)
    backend.read_raw_data.assert_not_called()
    backend.read_raw_data.return_value = 'native plaintext'
    for raw in (b'COGNEEENC\x01sealed', b'"JSON literal"'):
        link.write_bytes(raw)
        assert stored_bytes(backend, 'ours', row, store, 1) == b'native plaintext'
    assert backend.read_raw_data.call_count == 2


def test_dataset_listing_checks_identity_across_page_boundaries():
    from unittest.mock import Mock
    from provider_adapters.cognee_local import dataset_documents

    backend = Mock()
    rows = [{'id':str(i)} for i in range(1002)]
    backend.list_dataset_data.side_effect = lambda limit, offset, **_: rows[offset:offset+limit]
    assert len(dataset_documents(backend, 'ours', lambda: 1)) == len(rows)
    assert [call.kwargs['offset'] for call in backend.list_dataset_data.call_args_list] == [0, 1000]
    rows[-1] = rows[0]
    with pytest.raises(QualificationError, match='Duplicate'):
        dataset_documents(backend, 'ours', lambda: 1)


def test_native_capture_requires_explicit_attribution_and_complete_identity():
    b=Backend();b.docs['capture']='earlier observed native answer'
    with pytest.raises(QualificationError,match='Dataset differs'):qualify(b,lambda **kw:status(True))
    assert b.writes==0
    binding={'data_id':'capture','source_sha256':hashlib.sha256(b.docs['capture'].encode()).hexdigest()}
    def complete(**kw):
        items=[{'id':ident,'completed':True} for ident in b.docs]
        return {'items':items,'total':len(items),'completed':len(items),'pending':0}
    r=qualify(b,complete,native_captures=[binding]);assert b.writes==1 and r['native_captures']==[binding]


def test_same_count_with_wrong_completed_identity_does_not_pass():
    b=Backend();t=[0]
    def clock():t[0]+=.1;return t[0]
    wrong=status(True);wrong['items'][1]['id']='unrelated'
    with pytest.raises(QualificationError,match='deadline'):
        qualify(b,lambda **kw:wrong,clock=clock,timeout=3)
    assert b.writes==1


def test_invalid_native_counts_fail_closed():
    b=Backend();wrong=status(True);wrong['completed']=1
    with pytest.raises(QualificationError,match='completion response'):
        qualify(b,lambda **kw:wrong)
    assert b.writes==1


def test_blocking_import_rejects_missing_completion_after_first_read():
    backend = Backend()
    reads = []
    def upload(b, text, dataset, timeout):
        b.remember_permanent(text=text, session_ids=[])
        return {'status': 'completed'}
    def incomplete(**kwargs):
        reads.append(kwargs)
        return status(False)
    with pytest.raises(QualificationError, match='lacks graph or item completion'):
        qualify(backend, incomplete, blocking_upload=upload)
    assert backend.writes == len(reads) == 1
