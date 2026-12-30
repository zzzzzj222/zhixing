"""完整段落打包、法规条款父子块和表格行分组。"""

import re

from knowledge_qa.schemas.rag import Chunk, TextUnit

CHUNKING_VERSION = "structure-parent-v3"
ARTICLE = re.compile(r"^[ \t\u3000]*(第[零〇一二两三四五六七八九十百千万0-9]+条(?:之[一二三四五六七八九十0-9]+)?)")
ARTICLE_BOUNDARY = re.compile(r"(?m)(?=^[ \t\u3000]*第[零〇一二两三四五六七八九十百千万0-9]+条)")
CHAPTER = re.compile(r"^[ \t\u3000]*第[零〇一二两三四五六七八九十百千万0-9]+[编章节]")


def structured_sections(sections: list[Chunk]) -> list[Chunk]:
    """作用：识别条号，将同条各段组成父条款；参数：解析段；返回：结构段，保留段落及出处。"""
    result = []
    article_units: list[TextUnit] = []
    article_heading = ""
    chapter = ""
    previous_heading = ""

    def flush():
        """作用：保存完整父条款；参数：无；返回：无。"""
        if article_units:
            result.append(Chunk(text="\n".join(u.text for u in article_units),
                                location=f"{article_heading}：" + "；".join(dict.fromkeys(u.location for u in article_units)),
                                units=list(article_units), heading=article_heading, kind="article"))
            article_units.clear()

    for section in sections:
        if section.heading != previous_heading:
            flush()
            chapter = ""
            article_heading = ""
            previous_heading = section.heading
        if section.kind == "table":
            flush()
            if article_heading and not section.heading:
                section = section.model_copy(update={"heading": article_heading})
            result.append(section)
            continue
        if ARTICLE.match(section.heading.split(" / ")[-1]):
            flush()
            result.append(section.model_copy(update={"kind": "article"}))
            continue
        plain = []
        for unit in section.units or [TextUnit(text=section.text, location=section.location)]:
            for part in ARTICLE_BOUNDARY.split(unit.text):
                text = part.strip()
                if not text:
                    continue
                piece = TextUnit(text=text, location=unit.location)
                match = ARTICLE.match(text)
                if match:
                    if plain:
                        result.append(section.model_copy(update={"text": "\n".join(u.text for u in plain), "units": plain}))
                        plain = []
                    flush()
                    article_heading = " / ".join(dict.fromkeys(h for h in (section.heading, chapter, match[1]) if h))
                    article_units.append(piece)
                elif CHAPTER.match(text):
                    flush()
                    article_heading = ""
                    chapter = text
                    plain.append(piece)
                elif article_heading:
                    article_units.append(piece)
                else:
                    plain.append(piece)
        if plain:
            result.append(section.model_copy(update={"text": "\n".join(u.text for u in plain), "units": plain}))
    flush()
    group = []
    current = ""

    def bind_parent():
        """作用：将同条正文、表格及续文绑定到完整父条款；参数：无；返回：无。"""
        if group and current:
            parent = TextUnit(text="\n".join(s.text if s.heading and s.text.startswith(s.heading)
                                             else "\n".join(p for p in (s.heading, s.text) if p) for s in group),
                              location="；".join(dict.fromkeys(s.location for s in group)))
            for item in group:
                item.parent = parent
        group.clear()

    for index, section in enumerate(result):
        root = []
        key = ""
        for title in section.heading.split(" / "):
            title = title.split("\n", 1)[0]
            root.append(title)
            if ARTICLE.match(title):
                key = " / ".join(root)
                break
        if key != current:
            bind_parent()
            current = key
        section = section.model_copy()
        result[index] = section
        group.append(section)
    bind_parent()
    return result


def split_sections(sections: list[Chunk], size: int = 600, overlap: int = 100) -> list[Chunk]:
    """作用：以 size 为目标打包完整段落/表格行，法规以条为父块，不机械拆段。
    参数：sections 为来源段；size 为目标字符数；overlap 仅保留旧调用校验，结构块不做字符重叠。
    返回：带来源和父块的子块；长段单独成块，模型超限由入库编码阶段处理。
    """
    if not 0 <= overlap < size:
        raise ValueError("需要满足 0 <= overlap < size")
    chunks = []
    for section in structured_sections(sections):
        units = section.units or [TextUnit(text=section.text, location=section.location)]
        heading = section.heading
        if section.kind == "table" and units:
            heading = "\n".join(p for p in (heading, units[0].text) if p)
            units = units[1:] or units
        parent_text = section.text if section.heading and section.text.startswith(section.heading) else "\n".join(p for p in (section.heading, section.text) if p)
        parent = section.parent or (TextUnit(text=parent_text, location=section.location)
                                    if section.kind in {"article", "table"} else None)
        pending = []

        def emit():
            """作用：保存当前完整段落组；参数：无；返回：无。"""
            if pending:
                text = "\n".join(p for p in (heading, *(u.text for u in pending)) if p)
                location = "；".join(dict.fromkeys(u.location for u in pending))
                if section.heading:
                    location = f"{section.heading}：{location}"
                chunks.append(Chunk(text=text, location=location, index=len(chunks), kind=section.kind,
                                    parent=parent, units=list(pending), heading=heading))
                pending.clear()

        for unit in units:
            length = len("\n".join(p for p in (heading, *(u.text for u in pending), unit.text) if p))
            if pending and length > size:
                emit()
            pending.append(unit)
        emit()
    return chunks


def split_oversized(chunk: Chunk) -> list[Chunk]:
    """作用：仅在 Embedding 明确超限后按句界/字符二分，保留完整父段。
    参数：chunk 为模型拒绝的单块；返回：严格变短的两个子块，避免截断丢文。
    """
    if len(chunk.text) < 2:
        raise ValueError("单字符仍超过 Embedding 上限，请检查模型配置")
    parent = chunk.parent or TextUnit(text=chunk.text, location=chunk.location)
    if len(chunk.units) > 1:
        middle = len(chunk.units) // 2
        return [chunk.model_copy(update={"text": "\n".join(p for p in (chunk.heading, *(u.text for u in units)) if p),
                                        "units": units, "parent": parent,
                                        "location": "；".join(u.location for u in units)})
                for units in (chunk.units[:middle], chunk.units[middle:])]
    middle = len(chunk.text) // 2
    boundaries = [m.end() for m in re.finditer(r"[。！？；\n]", chunk.text)
                  if len(chunk.text) // 4 <= m.end() <= len(chunk.text) * 3 // 4]
    cut = min(boundaries, key=lambda n: abs(n - middle)) if boundaries else middle
    return [chunk.model_copy(update={"text": chunk.text[start:end], "parent": parent,
                                    "units": [], "heading": "",
                                    "location": f"{chunk.location}，超限拆分字符 {start + 1}–{end}"})
            for start, end in ((0, cut), (cut, len(chunk.text)))]
