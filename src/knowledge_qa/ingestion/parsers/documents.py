"""解析文字型 PDF、DOCX（含表格）、UTF-8/GB18030 TXT。"""

from io import BytesIO
from pathlib import Path
import re
from zipfile import ZipFile

from docx import Document
from docx.table import Table
from pypdf import PdfReader

from knowledge_qa.schemas.rag import Chunk, TextUnit

SUPPORTED = {".pdf", ".docx", ".txt"}


def _docx_sections(content: bytes) -> list[Chunk]:
    """作用：按标题归并条款，保留表格上下文；参数：DOCX 字节；返回：来源位置与文本列表。"""
    sections = []
    headings: list[tuple[int, str]] = []
    texts: list[str] = []
    locations: list[str] = []

    def flush():
        """作用：保存当前条款并清空正文缓冲；参数：无；返回：无。"""
        if texts:
            context = " / ".join(text for _, text in headings)
            sections.append(Chunk(text="\n".join(p for p in (context, *texts) if p),
                                  location=f"{context}：{'；'.join(locations)}" if context else "；".join(locations),
                                  heading=context, units=[TextUnit(text=t, location=loc)
                                                          for t, loc in zip(texts, locations, strict=True)]))
            texts.clear()
            locations.clear()

    for i, block in enumerate(Document(BytesIO(content)).iter_inner_content(), 1):
        if isinstance(block, Table):
            location = f"表格（正文块 {i}）"
            caption = ""
            if texts and texts[-1].startswith("表"):
                caption = texts.pop()
                location = locations.pop() + "；" + location
            flush()
            context = " / ".join(text for _, text in headings)
            heading = "\n".join(p for p in (context, caption) if p)
            units = [TextUnit(text=" | ".join(c.text for c in row.cells), location=f"{location}，第 {row_index} 行")
                     for row_index, row in enumerate(block.rows, 1)]
            sections.append(Chunk(text="\n".join(p for p in (heading, *(u.text for u in units)) if p),
                                  location=f"{context}：{location}" if context else location,
                                  heading=heading, units=units, kind="table"))
            continue
        else:
            style = block.style.name.lower()
            if style.startswith("toc "):
                continue
            text = block.text.strip()
            # 根据正文样式判断标题级别，按标题归并条款；
            if style.startswith("heading ") and style.split()[-1].isdigit():
                flush()
                level = int(style.split()[-1])
                headings = [(n, title) for n, title in headings if n < level]
                headings.append((level, text))
                continue
            location = f"段落（正文块 {i}）"
        if not text.strip():
            continue
        texts.append(text)
        locations.append(location)
    flush()
    if not sections and headings:
        sections.append(Chunk(text=" / ".join(text for _, text in headings), location="标题"))
    return sections


def parse_document(filename: str, content: bytes) -> list[Chunk]:
    """作用：提取文档文字，并保留页码或正文块位置。
    参数：filename 为文件名（用于判断格式）；content 为原文件字节。
    返回：带位置的文本段列表；无文字、损坏或超限时抛出 ValueError。
    """
    suffix = Path(filename).suffix.lower()
    if suffix not in SUPPORTED:
        raise ValueError("仅支持 PDF、Word .docx、TXT；旧版 .doc 请先另存为 .docx")
    try:
        if suffix == ".pdf":
            reader = PdfReader(BytesIO(content))
            if reader.is_encrypted:
                raise ValueError("请先解密 PDF")
            if len(reader.pages) > 200:
                raise ValueError("第一版最多支持 200 页 PDF")
            sections = [Chunk(text=p.extract_text() or "", location=f"第 {i} 页") for i, p in enumerate(reader.pages, 1)]
        elif suffix == ".docx":
            with ZipFile(BytesIO(content)) as archive:
                if sum(item.file_size for item in archive.infolist()) > 50 * 1024 * 1024:
                    raise ValueError("DOCX 解压后超过 50 MB")
            sections = _docx_sections(content)
        else:
            try:
                text = content.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = content.decode("gb18030")
            sections = [Chunk(text=text, location="全文")]
    except Exception as exc:
        if isinstance(exc, ValueError):
            raise
        raise ValueError("文档解析失败，请检查文件是否损坏或格式不符") from exc
    if sum(len(section.text) for section in sections) > 200_000:
        raise ValueError("第一版最多支持 20 万字符，请拆分文档")
    result = []
    for section in sections:
        section.text = section.text.replace("\x00", "").strip()
        if not section.text:
            continue
        if not section.units:
            # shortcut: TXT/PDF 以空行为段界；PDF 单换行可能只是排版换行，不推断跨页自然段。
            section.units = [TextUnit(text=m.group(), location=f"{section.location}，字符 {m.start() + 1}–{m.end()}")
                             for m in re.finditer(r"\S[\s\S]*?(?=\n[ \t]*\n|\Z)", section.text)]
        else:
            section.units = [u.model_copy(update={"text": u.text.replace("\x00", "").strip()})
                             for u in section.units if u.text.replace("\x00", "").strip()]
        result.append(section)
    if not result or not any(s.text for s in result):
        raise ValueError("没有可提取的文字；扫描 PDF 需要先进行 OCR")
    return result
