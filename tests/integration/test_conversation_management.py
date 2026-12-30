from uuid import uuid4

import pytest

from knowledge_qa.qa.providers.deepseek import DeepSeekClient


def populated(client, question='报销期限？'):
    cid = client.post('/conversations').json()['conversation_id']
    assert client.post('/ask', json={'question': question, 'conversation_id': cid}).status_code == 200
    return cid


def test_list_continue_archive_restore_delete_and_preserve_documents(client, monkeypatch):
    assert client.post('/documents', files={'file': ('流程.txt', '报销期限为十个工作日。'.encode())}).status_code == 200
    documents = client.get('/documents').json()
    cid = populated(client, '第一条实际工作问题')
    listing = client.get('/conversations').json()
    assert listing[0]['conversation_id'] == cid and listing[0]['title'] == '第一条实际工作问题'
    assert listing[0]['turn_count'] == 1 and listing[0]['updated_at']
    saved = client.get(f'/conversations/{cid}').json()
    assert client.patch(f'/conversations/{cid}', json={'archived': True}).json()['archived']
    assert client.get('/conversations').json() == []
    assert client.get('/conversations?archived=true').json()[0]['conversation_id'] == cid
    def unexpected(*args):
        raise AssertionError('归档会话不应调用模型')
    with monkeypatch.context() as patch:
        patch.setattr(DeepSeekClient, 'resolve_context', unexpected)
        assert client.post('/ask', json={'question': '追问', 'conversation_id': cid}).status_code == 409
    assert not client.patch(f'/conversations/{cid}', json={'archived': False}).json()['archived']
    assert client.get(f'/conversations/{cid}').json()['turns'] == saved['turns']
    assert client.post('/ask', json={'question': '新的追问', 'conversation_id': cid}).status_code == 200
    assert client.get('/conversations').json()[0]['turn_count'] == 2
    assert client.delete(f'/conversations/{cid}').status_code == 204
    assert client.get(f'/conversations/{cid}').status_code == 404
    assert client.delete(f'/conversations/{cid}').status_code == 404
    assert client.get('/documents').json() == documents


def test_batch_delete_rejects_active_missing_or_invalid_ids_without_partial_delete(client):
    first, second = populated(client, '甲'), populated(client, '乙')
    client.patch(f'/conversations/{first}', json={'archived': True})
    for ids, status in [([first, second], 409), ([first, str(uuid4())], 409), ([], 422), (['not-a-uuid'], 422)]:
        assert client.post('/conversations/archived/delete', json={'conversation_ids': ids}).status_code == status
        assert client.get(f'/conversations/{first}').status_code == 200
    client.patch(f'/conversations/{second}', json={'archived': True})
    assert client.post('/conversations/archived/delete', json={'conversation_ids': [first, second]}).status_code == 204
    assert client.get('/conversations?archived=true').json() == []


@pytest.mark.parametrize('payload', [{'archived': 'false'}, {'archived': True, 'extra': 1}, {}])
def test_archive_contract_is_strict(client, payload):
    cid = client.post('/conversations').json()['conversation_id']
    assert client.patch(f'/conversations/{cid}', json=payload).status_code == 422
    assert not client.get(f'/conversations/{cid}').json()['archived']


def test_archive_missing_and_database_errors_are_actionable(client, monkeypatch):
    import sqlite3

    assert client.patch(f'/conversations/{uuid4()}', json={'archived': True}).status_code == 404
    store = client.app.state.conversations
    def fail(*args, **kwargs):
        raise sqlite3.OperationalError('locked')
    for name, method, url, body in [
        ('list', 'get', '/conversations', None),
        ('set_archived', 'patch', f'/conversations/{uuid4()}', {'archived': True}),
        ('delete', 'delete', f'/conversations/{uuid4()}', None),
        ('delete_archived', 'post', '/conversations/archived/delete', {'conversation_ids': [str(uuid4())]}),
    ]:
        monkeypatch.setattr(store, name, fail)
        result = getattr(client, method)(url, **({'json': body} if body is not None else {}))
        assert result.status_code == 503
