"""The selected native v5 namespace and document-status API, without inference."""
from __future__ import annotations


def namespace(plugin, home):
    config = plugin._load_supermemory_config(str(home))
    tag = plugin._sanitize_tag(plugin._expand_container_tag(config['container_tag'], 'default'))
    if not config['base_url'].startswith('http://127.0.0.1:'):
        raise ValueError('Supermemory requires the run-owned local server')
    return config, tag


def document(client, tag, identifier, *, endpoint=None, key=None):
    """Keep the native response; read readiness from its documented system field."""
    import urllib.parse
    value = client.documents.get(tag, urllib.parse.quote(identifier, safe='')).model_dump(mode='json')
    if value.get('id') != identifier or not isinstance(value.get('system'), dict):
        raise ValueError('Supermemory native document identity or system status missing')
    system = value['system']
    state = {'id': value['id'], 'status': system.get('status'),
             'dreaming_status': system.get('dreaming_status', system.get('dreamingStatus'))}
    if state['status']=='done' and state['dreaming_status'] is None and endpoint and key:
        witness = completion_witness(endpoint, key, tag, identifier, value)
        state['dreaming_status'] = witness['dreaming_status']
        state['native_completion_witness'] = witness
    return value, state


def completion_witness(endpoint, key, tag, identifier, value=None, *, include_native_source=False):
    """Observe the published local server's v3 consolidation field read-only.

    server-v0.0.9's v5 document response omits dreamingStatus. Its v3 read
    endpoint exposes the actual native phase. Bind both APIs to one namespace,
    public ID, exact content and metadata; never infer completion from indexing.
    No writes, retries, queue changes or SDK downgrade are involved.
    """
    import hashlib
    import json
    import urllib.parse
    from datetime import datetime
    from urllib.request import Request, urlopen
    if not endpoint.startswith('http://127.0.0.1:'):
        raise ValueError('Native consolidation observer must stay on run-owned loopback')
    # The native GET resolves both opaque and public IDs inside the requested
    # namespace. One lookup also returns the physical ID used in the receipt.
    url = endpoint.rstrip('/') + '/v3/documents/' + urllib.parse.quote(identifier, safe='')
    request = Request(url + '?' + urllib.parse.urlencode({'namespace':tag}),
                      headers={'Authorization':'Bearer '+key})
    with urlopen(request, timeout=10) as response:
        native = json.load(response)
    native_id = native.get('id')
    tags = native.get('containerTags', native.get('container_tags'))
    created = ((value or {}).get('system') or {}).get('createdAt')
    if (not isinstance(native_id,str) or not native_id or native.get('customId',native.get('custom_id'))!=identifier
            or not isinstance(tags,list) or tag not in tags or native.get('tombstonedAt',native.get('tombstoned_at'))
            or created and datetime.fromisoformat(created) != datetime.fromisoformat(native['createdAt'])
            or value is not None and (native.get('content')!=value.get('content') or native.get('metadata')!=value.get('metadata'))):
        raise ValueError('Native consolidation witness differs from v5 source or namespace')
    phase=native.get('dreamingStatus',native.get('dreaming_status'))
    if not isinstance(phase,str):raise ValueError('Native consolidation status unavailable')
    content=native.get('content')
    return {'protocol':'supermemory-native-v3-completion-observer-v1',
            'native_id':native_id,'public_id':identifier,'namespace':tag,
            'status':native.get('status'),'dreaming_status':phase,
            'content_sha256':hashlib.sha256(content.encode()).hexdigest() if isinstance(content,str) else None,
            'metadata':native.get('metadata'),'processing_forced':False,
            **({'native_source':{'id':identifier,'content':content,'metadata':native.get('metadata')},
                'source_binding':'independent-v3-source-observation-v1'} if include_native_source else {})}
