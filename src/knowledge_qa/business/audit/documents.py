"""审单专用解析。文字页不调用 OCR，图片按页授权，原件不入知识库。"""

import re
from base64 import b64encode
from contextlib import closing
from datetime import date
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from threading import Lock
from typing import Literal
from unicodedata import normalize

import pypdfium2 as pdfium
from PIL import Image, ImageOps
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from knowledge_qa.business.guides import SAMPLES

from .ocr import BaiduOCR
from .store import AuditError

SAMPLE = SAMPLES / "模拟住宿发票.pdf"
Kind = Literal["invoice", "expense", "contract"]
MAX_PAGES = 12
_pdf_lock = Lock()  # PDFium 不支持跨线程同时调用。


def image_bytes(content: bytes, page: int = 1, *, for_ocr=False) -> bytes:
    """只输出栅格化页面，不在浏览器执行上传 PDF 内的脚本，不外发 EXIF。"""
    width = 2800 if for_ocr else 1650
    try:
        if content.startswith(b"%PDF-"):
            with _pdf_lock, pdfium.PdfDocument(content) as pdf:
                if not 1 <= page <= min(len(pdf), MAX_PAGES):
                    raise AuditError("所选页码超出范围。")
                with closing(pdf[page - 1]) as sheet:
                    longest = max(sheet.get_size())
                    if not 1 < longest <= 18000:
                        raise AuditError("PDF 页面大小异常。")
                    with closing(sheet.render(scale=width / longest)) as bitmap:
                        image = bitmap.to_pil().convert("RGB").copy()
        else:
            if page != 1:
                raise AuditError("图片只有一页。")
            with Image.open(BytesIO(content), formats=["JPEG", "PNG"]) as src:
                if src.width * src.height > 24_000_000 or getattr(src, "n_frames", 1) != 1:
                    raise AuditError("请使用不超过 2400 万像素的静态图片。")
                src.thumbnail((width, width), Image.Resampling.LANCZOS)
                oriented = ImageOps.exif_transpose(src).convert("RGBA")
                image = Image.new("RGB", oriented.size, "white")
                image.paste(oriented, mask=oriented.getchannel("A"))
        if min(image.size) < 15:
            raise AuditError("单据尺寸过小或比例异常。")
        output = BytesIO()
        image.save(output, "JPEG", quality=93, subsampling=0)
        return output.getvalue()
    except AuditError:
        raise
    except (OSError, RuntimeError, ValueError, OverflowError, SyntaxError, Image.DecompressionBombError):
        raise AuditError("无法预览该文件，请检查 PDF 或图片是否完整。") from None


def read_pages(filename, content):
    ext = Path(filename).suffix.lower()
    if ext in {".jpg", ".jpeg", ".png"} and content.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")):
        return [""]
    if ext != ".pdf" or not content.startswith(b"%PDF-"):
        raise AuditError("请上传有效的 PDF、JPG 或 PNG 单据。")
    try:
        pdf = PdfReader(BytesIO(content))
        if pdf.is_encrypted:
            raise AuditError("请先解除 PDF 的密码保护。")
        if not 1 <= len(pdf.pages) <= MAX_PAGES:
            raise AuditError(f"每次只审一份单据，PDF 请控制在 {MAX_PAGES} 页以内。")
        pages = []
        for p in pdf.pages:
            text = (p.extract_text() or "").replace("\x00", "").strip()
            if len(text) > 30000:
                raise AuditError("单页文字过多，请拆分后重试。")
            pages.append(text)
        return pages
    except AuditError:
        raise
    except (
        PyPdfError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
        OSError,
        RecursionError,
        OverflowError,
    ):
        raise AuditError("PDF 已损坏或无法解析，请重新导出。") from None


NUMBERS = {
    "invoice": r"(?:数电票号码|发票号码|发票号|票据号码|票号)",
    "expense": r"(?:报销单编号|报销单号|单据编号|申请单号)",
    "contract": r"(?:合同编号|合同号码|合同号|协议编号|协议号)",
}
TOTALS = {
    "invoice": r"(?:价税合计(?:\s*\(小写\))?|\(小写\)|含税金额|发票总额|总金额)",
    "expense": r"(?:报销单合计|报销总额|报销金额|合计金额|费用合计|金额合计)",
    "contract": r"(?:合同总金额|合同金额|合同总额|合同总价|合同价款|协议金额|含税总价)",
}


def fields_from_text(kind: Kind, raw: str):
    text = re.sub(r"[ \t]+", " ", normalize("NFKC", raw).replace("\r", "\n"))

    def values(label, pattern):
        return list(dict.fromkeys(re.findall(label + r"\s{0,4}[:：]?\s{0,4}" + pattern, text, re.IGNORECASE)))

    def unique(label, pattern):
        found = values(label, pattern)
        return found[0].strip() if len(found) == 1 else ""

    def money(label):
        value = unique(
            label,
            r"(?:人民币)?\s{0,4}[¥￥]?\s{0,4}([+-]?(?:[0-9]{1,3}(?:,[0-9]{3}){1,3}|[0-9]{1,12})(?:\.[0-9]{1,4})?)(?![0-9.,]|\s{0,4}[万亿])",
        ).replace(",", "")

        if re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,2})?", value):
            return f"{Decimal(value):.2f}"
        return value

    numbers = values(NUMBERS[kind], r"([0-9a-zA-Z][0-9a-zA-Z_/-]{2,47})(?![0-9a-zA-Z_/-])")
    if len(numbers) > 1:
        raise AuditError("检测到多个单据编号。请按一份单据一个文件拆分，避免串单。")
    when = unique(
        r"(?:开票日期|签订日期|签约日期|报销日期|申请日期|填报日期)",
        r"(\d{4}[年./-]\d{1,2}[月./-]\d{1,2}日?|\d{8})",
    )
    if when:
        try:
            y, m, d = (when[:4], when[4:6], when[6:]) if when.isdigit() else re.findall(r"\d+", when)
            when = date(int(y), int(m), int(d)).isoformat()
        except ValueError:
            when = ""
    total = money(TOTALS[kind])
    fields = {
        "number": numbers[0] if numbers else "",
        "code": "",
        "date": when,
        "total": total,
        "net": "",
        "tax": "",
        "claim": total,
        "buyer": "",
        "seller": "",
        "item": "",
    }
    name = r"([^\n]{1,100})"
    if kind == "invoice":
        fields.update(
            code=unique("发票代码", r"([0-9]{10,12})"),
            net=money(r"(?:合计金额|不含税金额|金额合计)"),
            tax=money(r"(?:合计税额|税额合计|总税额)"),
            buyer=unique(r"(?:购买方名称|购方名称|购买方\s*名称)", name),
            seller=unique(r"(?:销售方名称|销方名称|销售方\s*名称)", name),
            item=unique(r"(?:项目名称|货物名称|服务名称)", name),
        )
    elif kind == "expense":
        fields.update(
            buyer=unique(r"(?:报销人|申请人)", name),
            seller=unique(r"(?:所属部门|报销部门)", name),
            net=money(r"(?:明细合计|票据合计|发票合计)"),
        )
    else:
        fields.update(
            buyer=unique(r"甲方(?:名称)?", name),
            seller=unique(r"乙方(?:名称)?", name),
            net=money(r"(?:付款合计|付款计划合计|分期合计)"),
        )
    return fields


def line_items(text):
    """只取标注完整的数量、单价和金额。版式不明时不猜测错位的表格列。"""
    items = []
    number = r"(?:[0-9]{1,3}(?:,[0-9]{3}){1,3}|[0-9]{1,12})(?:\.[0-9]{1,8})?"
    text = normalize("NFKC", text)
    for block in re.split(r"(?:项目名称|货物名称|服务名称)\s{0,4}:?\s{0,4}", text)[1:]:
        lines = block.strip().splitlines()
        if not lines:
            continue
        values = {}
        for label in ("数量", "单价", "金额"):
            hits = re.findall(
                r"(?:^|\n)\s*" + label + r"\s{0,4}:?\s{0,4}[¥￥]?(" + number + r")\s*(?=\n|$)", block
            )
            if len(hits) == 1:
                values[label] = hits[0].replace(",", "")
        if len(values) == 3:
            items.append(
                {"name": lines[0][:100], "qty": values["数量"], "price": values["单价"], "amount": values["金额"]}
            )
    return items


def parse(filename, content, kind: Kind, ocr: BaiduOCR, allow_ocr=False):
    pages = read_pages(filename, content)
    preview = image_bytes(content)
    digest = sha256(content).hexdigest()
    methods, missing = [], []
    cache_prefix = f"{digest}:" + ("vat:" if kind == "invoice" else "general:")
    if allow_ocr:
        uncached = sum(not text and not ocr.store.cached(f"{cache_prefix}{i}") for i, text in enumerate(pages, 1))
        status = ocr.status()
        if uncached and status["used"] + uncached > status["limit"]:
            raise AuditError("本机剩余 OCR 次数不足，未发送新请求。请手动补录。", 429)
    for i, text in enumerate(pages, 1):
        if text:
            methods.append("PDF 文本")
            continue
        key = f"{cache_prefix}{i}"
        cached = ocr.store.cached(key)
        if cached:
            pages[i - 1] = cached
            methods.append("OCR 缓存")
        elif allow_ocr:
            pages[i - 1], sent = ocr.recognize(kind, key, image_bytes(content, i, for_ocr=True))
            methods.append("百度 OCR" if sent else "OCR 缓存")
        else:
            methods.append("待补录")
            missing.append(i)
    text = "\n".join(pages)
    fields = fields_from_text(kind, text)
    nights = re.search(r"共\s*([1-9][0-9]{0,2})\s*晚", text)
    sample = kind == "invoice" and SAMPLE.exists() and content == SAMPLE.read_bytes()
    items = line_items(text) if kind == "invoice" else []
    if len(items) > 100:
        raise AuditError("单据明细超过 100 行，请拆分核对。")
    doc = {
        "digest": digest,
        "kind": kind,
        "sample": sample,
        "fields": fields,
        "items": items,
        "methods": methods,
        "missing": missing,
        "lodging": bool(re.search(r"住宿|房费", text)),
    }
    return {
        **doc,
        "document_id": ocr.store.documents.add(doc),
        "ocr": ocr.status(),
        "nights": int(nights[1]) if nights else None,
        "pages": pages,
        "preview": b64encode(preview).decode("ascii"),
    }
