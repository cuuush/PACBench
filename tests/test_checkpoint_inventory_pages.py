"""Completed checkpoint inventories can span native API pages."""
import io
import json
import sys
from types import SimpleNamespace

import pytest

from pacbench.hermes_gateway import GatewayLifecycleError
from pacbench.providers import hindsight_evidence, supermemory


@pytest.mark.parametrize('provider', ['hindsight', 'supermemory'])
@pytest.mark.parametrize('case', ['50', '100', '500', 'pending', 'grew', 'duplicate', 'failed'])
def test_checkpoint_reads_all_pages_and_restarts_only_while_unsettled(monkeypatch, provider, case):
    count = int(case) if case.isdecimal() else 201
    offsets = []

    def rows(offset, limit):
        nonlocal count
        offsets.append(offset)
        if case == 'grew' and len(offsets) == 2:
            count += 1
        page = [{'id': str(i), 'status': 'done'} for i in range(offset, min(offset + limit, count))]
        if case == 'pending' and len(offsets) == 1:
            page[0]['status'] = 'processing'
        if offset == 100 and case == 'duplicate':
            page[0]['id'] = '0'
        if offset == 100 and case == 'failed':
            page[0]['status'] = 'cancelled' if provider == 'hindsight' else 'failed'
        return page

    if provider == 'hindsight':
        async def list_operations(*, bank_id, offset, limit):
            ops = []
            for item in rows(offset, limit):
                if item['status'] == 'done':
                    item['status'] = 'completed'
                ops.append(SimpleNamespace(**item, model_dump=lambda mode, item=item: dict(item)))
            return SimpleNamespace(bank_id=bank_id, total=count, offset=offset, operations=ops)

        async def close():
            pass

        async def skip_sleep(seconds):
            pass

        def client(*args, **kwargs):
            return SimpleNamespace(aclose=close, operations=SimpleNamespace(list_operations=list_operations))
        monkeypatch.setitem(sys.modules, 'hindsight_client', SimpleNamespace(Hindsight=client))
        monkeypatch.setattr(hindsight_evidence.asyncio, 'sleep', skip_sleep)
        read = lambda: hindsight_evidence.settled_operations('http://127.0.0.1:1', 'bank')
    else:
        def page(request, timeout):
            body = json.loads(request.data)
            assert body['containerTags'] == ['bank'] and not body['includeContent']
            number, limit = body['page'], body['limit']
            items = rows((number - 1) * limit, limit)
            return io.BytesIO(json.dumps({'memories': items, 'pagination': {'currentPage': number,
                'totalPages': (count + limit - 1) // limit, 'totalItems': count}}).encode())
        monkeypatch.setattr(supermemory.urllib.request, 'urlopen', page)
        monkeypatch.setattr(supermemory.time, 'sleep', lambda _: None)
        read = lambda: supermemory.wait_for_settled_checkpoint('http://127.0.0.1:1', 'key', 'bank')

    if case in ('duplicate', 'failed'):
        with pytest.raises(GatewayLifecycleError):
            read()
        assert offsets == [0, 100]
    else:
        assert [row['id'] for row in read()] == [str(i) for i in range(count)]
        restarts = [0] if case == 'pending' else [0, 100] if case == 'grew' else []
        assert offsets == restarts + list(range(0, count, 100))
