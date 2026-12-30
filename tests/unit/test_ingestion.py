import pytest
from pydantic import ValidationError
from pypdf import PdfWriter
from io import BytesIO
from docx import Document
from docx.enum.style import WD_STYLE_TYPE

from conftest import make_docx, make_pdf
from knowledge_qa.core.settings import Settings
from knowledge_qa.ingestion.chunking import split_sections, structured_sections
from knowledge_qa.ingestion.service import encode_chunks
from knowledge_qa.retrieval.embeddings.ollama import EmbeddingInputTooLong
from knowledge_qa.ingestion.parsers.documents import parse_document
from knowledge_qa.schemas.rag import Chunk, TextUnit


def test_long_paragraph_is_not_split_at_target_size():
    """作用：目标长度不截断完整段落，保留位置与序号；参数：无。"""
    chunks = split_sections([Chunk(text="0123456789ABCDEF", location="第 2 页")], size=8, overlap=2)
    assert [c.text for c in chunks] == ["0123456789ABCDEF"]
    assert all(c.location.startswith("第 2 页") for c in chunks)
    assert [c.index for c in chunks] == [0]


@pytest.mark.parametrize("size,overlap", [(5, 5), (5, -1), (0, 0)])
def test_invalid_chunk_settings(size, overlap):
    """作用：拒绝会死循环的分块设置；size：块长；overlap：重叠字符数。"""
    with pytest.raises(ValueError):
        split_sections([], size=size, overlap=overlap)


@pytest.mark.parametrize("encoding", ["utf-8-sig", "gb18030"])
def test_chinese_txt(encoding):
    """作用：验证中文编码；encoding：测试所用 TXT 编码。"""
    assert parse_document("模拟.txt", "差旅报销制度".encode(encoding))[0].text == "差旅报销制度"


def test_pdf_pages():
    """作用：检查 PDF 页码与文字；参数：无。"""
    sections = parse_document("policy.pdf", make_pdf())
    assert sections[1].location == "第 2 页"
    assert "120 yuan" in sections[1].text


def test_word_paragraph_and_table():
    """作用：检查 Word 段落及表格均被读取；参数：无。"""
    sections = parse_document("流程.docx", make_docx())
    assert "十个工作日" in sections[0].text
    assert "发票和审批单" in sections[1].text
    assert "表格" in sections[1].location


def test_word_headings_keep_conditions_tables_and_deadlines_together():
    """作用：回归目录去重、条款归并及长正文后的表格上下文；参数：无。"""
    doc = Document()
    # Word 的目录条目使用 toc 样式，正文标题不能和目录重复入库。
    doc.styles.add_style("toc 1", WD_STYLE_TYPE.PARAGRAPH)
    doc.add_paragraph("申领时限\t3", style="toc 1")
    doc.add_heading("设备申领制度", level=1)
    doc.add_heading("申领时限", level=2)
    doc.add_paragraph("无库存时按采购时限执行：")
    doc.add_paragraph("标准设备10个工作日，定制设备20个工作日。")
    doc.add_heading("配置标准", level=2)
    doc.add_paragraph("设备凭证要求。" * 100)
    doc.add_paragraph("表1 岗位配置上限")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "岗位"
    table.cell(0, 1).text = "内存"
    table.cell(1, 0).text = "研发"
    table.cell(1, 1).text = "32GB"
    stream = BytesIO()
    doc.save(stream)
    sections = parse_document("设备.docx", stream.getvalue())
    deadline = next(s for s in sections if "10个工作日" in s.text)
    assert "设备申领制度 / 申领时限" in deadline.text
    assert "无库存" in deadline.text and "20个工作日" in deadline.text
    config = next(s for s in sections if "32GB" in s.text)
    assert "配置标准" in config.text and "表1 岗位配置上限" in config.text
    assert "岗位 | 内存" in config.text and "表格" in config.location
    assert len(sections) == 3
    assert any(c.text == config.text for c in split_sections(sections))
    assert all("\t3" not in s.text for s in sections)


@pytest.mark.parametrize("filename,content", [("空.txt", b"  "), ("old.doc", b"123"), ("坏.pdf", b"invalid")])
def test_bad_documents(filename, content):
    """作用：拒绝空文档、旧 Word 和损坏 PDF；filename：文件名；content：文件字节。"""
    with pytest.raises(ValueError):
        parse_document(filename, content)


def test_scanned_pdf_is_not_silently_accepted():
    """作用：无文字 PDF 必须提示 OCR；参数：无。"""
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    stream = BytesIO()
    writer.write(stream)
    with pytest.raises(ValueError, match="OCR"):
        parse_document("scan.pdf", stream.getvalue())


def test_settings_paths_and_validation(tmp_path):
    """作用：验证配置路径与重叠边界；tmp_path：隔离目录。"""
    settings = Settings(_env_file=None, raw_data_dir=tmp_path, chroma_dir=tmp_path / "chroma")
    assert settings.chroma_dir.is_absolute()
    with pytest.raises(ValidationError):
        Settings(_env_file=None, chunk_overlap=600, chunk_size=600)


def parse_word(doc):
    stream = BytesIO()
    doc.save(stream)
    return parse_document("测试.docx", stream.getvalue())


def test_pack_whole_word_paragraphs_and_source_ranges():
    doc = Document()
    paragraphs = ["甲" * 200, "乙" * 250, "丙" * 300, "丁" * 800]
    for text in paragraphs:
        doc.add_paragraph(text)
    chunks = split_sections(parse_word(doc))
    assert [c.text for c in chunks] == [paragraphs[0] + "\n" + paragraphs[1], *paragraphs[2:]]
    assert "正文块 1" in chunks[0].location and "正文块 2" in chunks[0].location
    assert [c.index for c in chunks] == list(range(3))


def test_manual_word_linebreak_is_kept_inside_paragraph_and_headings_do_not_merge():
    doc = Document()
    doc.add_heading("申请条件", level=1)
    doc.add_paragraph("甲" * 400 + "\n" + "乙" * 400)
    doc.add_heading("办理时限", level=1)
    doc.add_paragraph("十个工作日")
    chunks = split_sections(parse_word(doc))
    assert len(chunks) == 2
    assert "甲" * 400 + "\n" + "乙" * 400 in chunks[0].text
    assert "十个工作日" not in chunks[0].text


def test_articles_keep_all_subparagraphs_and_do_not_mix_neighbouring_articles():
    doc = Document()
    doc.add_heading("测试法", level=1)
    doc.add_heading("第一章 总则", level=2)
    doc.add_paragraph("第一条 处理条件。")
    doc.add_paragraph("（一）须经批准。" * 100)
    doc.add_paragraph("（二）应当登记。" * 100)
    doc.add_paragraph("第二条 保存期限为十五年。")
    chunks = split_sections(parse_word(doc))
    first = [c for c in chunks if c.parent and "第一条" in c.parent.text]
    assert len(first) == 3 and len({c.parent.model_dump_json() for c in first}) == 1
    assert all("第二条" not in c.parent.text for c in first)
    assert "第一条" in first[0].parent.location
    assert "（一）须经批准。" * 100 in first[0].parent.text
    assert "（二）应当登记。" * 100 in first[0].parent.text
    assert any(c.parent and "第二条 保存期限" in c.parent.text for c in chunks)


def test_article_as_word_heading_and_cross_page_article_continuation():
    doc = Document()
    doc.add_heading("第四十四条 加班工资", level=1)
    doc.add_paragraph("休息日且不能补休，不低于200%。")
    doc.add_heading("附件", level=1)
    doc.add_paragraph("表单另行领取。")
    chunks = split_sections(parse_word(doc))
    assert chunks[0].parent and "第四十四条" in chunks[0].parent.text
    assert "表单" not in chunks[0].parent.text
    sections = [Chunk(text="第一条 条件甲。", location="第1页"),
                Chunk(text="补充条件乙。\n第二条 其他。", location="第2页")]
    articles = [s for s in structured_sections(sections) if s.kind == "article"]
    assert len(articles) == 2
    assert "补充条件乙" in articles[0].text
    assert "第1页" in articles[0].location and "第2页" in articles[0].location


def test_table_children_repeat_header_and_keep_whole_rows():
    doc = Document()
    doc.add_heading("配置标准", level=1)
    table = doc.add_table(rows=3, cols=2)
    for row, values in zip(table.rows, [("岗位", "额度"), ("研发", "3000元"), ("财务", "2000元")], strict=True):
        for cell, value in zip(row.cells, values, strict=True):
            cell.text = value
    chunks = split_sections(parse_word(doc), size=20, overlap=0)
    assert len(chunks) == 2
    assert all("岗位 | 额度" in c.text and c.parent for c in chunks)
    assert "研发 | 3000元" in chunks[0].text and "财务 | 2000元" in chunks[1].text


@pytest.mark.parametrize('heading_style', [True, False])
def test_article_parent_includes_embedded_table_and_continuation(heading_style):
    doc = Document()
    if heading_style:
        doc.add_heading('第一条 配置标准', level=1)
    else:
        doc.add_paragraph('第一条 配置标准')
    doc.add_paragraph('超出以下标准的部分由个人自理。')
    table = doc.add_table(rows=2, cols=2)
    for row, values in zip(table.rows, [('职级', '标准'), ('C级', '二等座')], strict=True):
        for cell, text in zip(row.cells, values, strict=True):
            cell.text = text
    doc.add_paragraph('特殊情况须事先批准。')
    if heading_style:
        doc.add_heading('第二条 其他', level=1)
    else:
        doc.add_paragraph('第二条 其他')
    doc.add_paragraph('其他事项另行规定。')
    chunks = split_sections(parse_word(doc))
    table_chunk = next(c for c in chunks if 'C级 | 二等座' in c.text)
    parent = table_chunk.parent
    assert parent and '个人自理' in parent.text and '事先批准' in parent.text
    assert '第二条' not in parent.text and '其他事项' not in parent.text
    assert all(c.parent == parent for c in chunks if '个人自理' in c.text or '事先批准' in c.text)


def test_only_actual_embedding_overflow_splits_and_preserves_parent_and_all_text():
    from unittest.mock import Mock

    embedder = Mock()
    def embed(texts):
        if any(len(text) > 12 for text in texts):
            raise EmbeddingInputTooLong()
        return [[len(text), 1] for text in texts]
    embedder.embed.side_effect = embed
    original = "第一句不能丢失。第二句也要保留。第三句包含条件。"
    chunks, vectors = encode_chunks([Chunk(text="短段", location="段1"), Chunk(text=original, location="段2")], embedder)
    assert chunks[0].text == "短段" and chunks[0].parent is None
    assert "".join(c.text for c in chunks[1:]) == original
    assert all(c.parent == TextUnit(text=original, location="段2") for c in chunks[1:])
    assert len(vectors) == len(chunks) and all(len(c.text) <= 12 for c in chunks)
    assert [c.index for c in chunks] == list(range(len(chunks)))


def test_encoding_network_failure_does_not_split_or_retry():
    from unittest.mock import Mock
    import httpx

    embedder = Mock()
    embedder.embed.side_effect = httpx.ConnectError("offline")
    with pytest.raises(httpx.ConnectError):
        encode_chunks([Chunk(text="甲" * 800, location="段1")], embedder)
    assert embedder.embed.call_count == 1


def test_embedding_overflow_of_group_splits_between_paragraphs_before_inside_them():
    from unittest.mock import Mock

    paragraphs = ['甲。' * 20, '乙。' * 20]
    section = Chunk(text='\n'.join(paragraphs), location='全文',
                    units=[TextUnit(text=t, location=f'段{i}') for i, t in enumerate(paragraphs)])
    embedder = Mock()
    def embed(texts):
        if any(len(t) > 50 for t in texts):
            raise EmbeddingInputTooLong()
        return [[1, 0] for _ in texts]
    embedder.embed.side_effect = embed
    chunks, _ = encode_chunks(split_sections([section]), embedder)
    assert [c.text for c in chunks] == paragraphs
