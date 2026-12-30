import hashlib
import json

import pytest

from scripts.reindex import reindex
from knowledge_qa.storage.files.local import save_original


def legacy_document(client, *, save=True):
    settings = client.app.state.settings
    content = "第一条 采购文件保存。\n\n应当至少保存十五年。\n\n第二条 不得伪造。".encode()
    filename = "模拟采购法.txt"
    doc_id = hashlib.sha256(filename.encode() + b"\0" + content).hexdigest()
    source = client.app.state.store.client.create_collection("legacy_reindex", embedding_function=None)
    source.add(ids=[f"{doc_id}:0"], documents=[content.decode()], embeddings=[[1.0, 0.0, 0.0]],
               metadatas=[{"document_id": doc_id, "filename": filename, "location": "全文"}])
    if save:
        save_original(settings.raw_data_dir, doc_id, ".txt", content)
    return source, doc_id


def test_reindex_preserves_old_collection_ids_and_can_resume(client, tmp_path):
    source, doc_id = legacy_document(client)
    path = tmp_path / "audit.json"
    report = reindex(source.name, client.app.state.settings, path)
    assert report['complete'] and source.count() == 1
    assert client.app.state.store.contains(doc_id)
    assert report['documents'][0]['articles'] == 2
    assert len(client.app.state.store.expand_parents(client.app.state.store.chunks())) == 2
    assert json.loads(path.read_text(encoding='utf-8')) == report
    again = reindex(source.name, client.app.state.settings, tmp_path / 'retry.json')
    assert again['new_chunks'] == report['new_chunks']


def test_reindex_preflight_rejects_missing_original_before_publishing(client, tmp_path):
    source, _ = legacy_document(client, save=False)
    with pytest.raises(FileNotFoundError):
        reindex(source.name, client.app.state.settings, tmp_path / 'audit.json')
    assert client.app.state.store.documents() == [] and source.count() == 1
