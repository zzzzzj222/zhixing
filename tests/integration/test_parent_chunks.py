from io import BytesIO

from docx import Document
import pytest

from knowledge_qa.qa.providers.deepseek import DeepSeekClient, GeneratedAnswer
from knowledge_qa.storage.vectors.chroma import VectorStore


def upload_law(client):
    doc = Document()
    doc.add_heading("模拟法", level=1)
    doc.add_paragraph("第一条 保存条件如下。")
    doc.add_paragraph("应当妥善保存采购文件。" * 80)
    doc.add_paragraph("不得擅自销毁。" * 90)
    doc.add_paragraph("第二条 最低保存期限为十五年。")
    stream = BytesIO()
    doc.save(stream)
    response = client.post("/documents", files={"file": ("模拟法.docx", stream.getvalue())})
    assert response.status_code == 200, response.text
    return response.json()


def test_parents_persist_expand_deduplicate_and_reach_generator(client, monkeypatch):
    document = upload_law(client)
    store = VectorStore(client.app.state.settings)
    children = [c for c in store.chunks(document_ids=[document['document_id']]) if "第一条" in c.text]
    assert len(children) >= 3 and len({c.parent_id for c in children}) == 1
    parents = store.expand_parents(children)
    assert len(parents) == 1 and ":parent:" in parents[0].chunk_id
    assert "应当妥善保存采购文件。" * 80 in parents[0].text
    assert "不得擅自销毁。" * 90 in parents[0].text
    assert "第二条" not in parents[0].text
    assert store.expand_parents(children, max_bytes=1) == children
    seen = []
    def generate(self, question, sources):
        seen.extend(sources)
        return GeneratedAnswer(answerable=True, answer="有保存要求。[1]", citations=[1])
    monkeypatch.setattr(DeepSeekClient, "generate", generate)
    result = client.post("/ask", json={"question": "采购文件保存有哪些要求？", "document_ids": [document['document_id']]}).json()
    assert result['answerable']
    assert all(s.document_id == document['document_id'] for s in seen)
    assert any("不得擅自销毁。" * 90 in s.text and "应当妥善保存采购文件。" * 80 in s.text for s in seen)
    assert len({s.chunk_id for s in seen}) == len(seen)
    assert client.delete(f"/documents/{document['document_id']}").status_code == 204
    assert not list(client.app.state.settings.raw_data_dir.glob(f"{document['document_id']}.*"))


def test_missing_parent_data_is_reported_instead_of_silently_changing_evidence(client):
    document = upload_law(client)
    store = client.app.state.store
    path = store.raw_data_dir / f"{document['document_id']}.{store.collection_name}.parents.json"
    path.unlink()
    with pytest.raises(ValueError, match="父块文件缺失"):
        store.expand_parents(store.chunks())
