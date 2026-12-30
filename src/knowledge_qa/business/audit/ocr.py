"""百度 AI 开放能力公有云接口，使用 IAM API Key，授权只在服务端生成。"""

import json
from base64 import b64encode
from threading import Lock
from time import monotonic, sleep
from urllib.parse import urlencode

import httpx

from .store import AuditError, AuditStore

# 免费资源限制为每秒 2 次。两个接口共用间隔，给网络时延变化留出余量。
REQUEST_INTERVAL_SECONDS = 0.6


def extract(kind, payload):
    """发票只保留审单字段，通用识别按行返回文字，丢弃服务商追踪信息。"""
    if not isinstance(payload, dict):
        raise AuditError("百度 OCR 返回格式异常，请手动录入。", 502)
    if payload.get("error_code"):
        code = str(payload["error_code"])
        # 只传递短数字错误码和本机说明，原始 error_msg 可能包含敏感请求信息。
        limits = {
            "4": "服务端集群繁忙，请稍后再试。",
            "17": "当日请求额度不可用，请在文字识别控制台核对免费资源与当天用量。",
            "18": "每秒请求数超限，请稍后再试。若单次请求仍受限，请到文字识别控制台核对免费资源。",
            "19": "请求总额度不可用，请在文字识别控制台核对免费资源和有效期。",
        }
        if code in limits:
            raise AuditError(f"百度 OCR（{code}）{limits[code]}也可以手动录入。", 429)
        if code in {"6", "14", "100", "110", "111", "401", "403"}:
            raise AuditError(f"百度 OCR（{code}）请检查 IAM API Key 与此接口的授权。", 502)
        suffix = f"（{code}）" if len(code) <= 6 and code.isascii() and code.isdigit() else ""
        raise AuditError(f"百度 OCR{suffix}未能识别，请检查单据类型、清晰度或接口授权。", 502)
    words = payload.get("words_result")
    if not isinstance(words, dict if kind == "invoice" else list):
        raise AuditError("百度 OCR 返回格式异常，请手动录入。", 502)
    if kind == "invoice":
        mapping = {
            "发票号码": "InvoiceNum",
            "发票代码": "InvoiceCode",
            "开票日期": "InvoiceDate",
            "购买方名称": "PurchaserName",
            "销售方名称": "SellerName",
            "合计金额": "TotalAmount",
            "合计税额": "TotalTax",
            "价税合计": "AmountInFiguers",
        }
        rows = []
        for label, name in mapping.items():
            value = words.get(name)
            if name == "InvoiceNum" and words.get("InvoiceNumDigit"):
                value = words["InvoiceNumDigit"]
            if isinstance(value, (int, float, str)) and str(value).strip():
                rows.append(f"{label}：{value}")
        # 百度按列返回数组，税率或数量列可能缺行，必须按 row 对齐。
        commodities = {}
        for field, label in (
            ("CommodityName", "项目名称"),
            ("CommodityNum", "数量"),
            ("CommodityPrice", "单价"),
            ("CommodityAmount", "金额"),
            ("CommodityTaxRate", "税率"),
            ("CommodityTax", "税额"),
        ):
            items = words.get(field)
            if not isinstance(items, list):
                continue
            for i, item in enumerate(items):
                if isinstance(item, dict) and isinstance(item.get("word"), (str, int, float)):
                    number = str(item.get("row", i + 1))
                    commodities.setdefault(number, {})[label] = str(item["word"]).replace("\n", " ")
        for item in commodities.values():
            rows.extend(f"{name}：{value}" for name, value in item.items())
    else:
        rows = [w["words"] for w in words if isinstance(w, dict) and isinstance(w.get("words"), str)]
    text = "\n".join(rows).strip()
    if not text or len(text) > 30000:
        raise AuditError("百度 OCR 未返回可用字段，请核对单据类型后手动填写。", 422)
    return text


class BaiduOCR:
    def __init__(self, settings, store: AuditStore):
        self.store = store
        self.settings = settings
        # 当前应用为单进程。同单并发取缓存，网络调用期间不占用 SQLite 写锁。
        self.lock = Lock()
        self._next_request = 0.0

    def status(self):
        return {
            "configured": bool(self.settings.baidu_ocr_api_key.get_secret_value().strip()),
            "used": self.store.usage(),
            "limit": self.settings.baidu_ocr_monthly_limit,
        }

    def recognize(self, kind, key, image):
        endpoint = "vat_invoice" if kind == "invoice" else "general_basic"
        with self.lock:
            cached = self.store.cached(key)
            if cached:
                return cached, False
            token = self.settings.baidu_ocr_api_key.get_secret_value().strip()
            if not token:
                raise AuditError("尚未配置百度 OCR，可对照原件手动录入。", 503)
            body = urlencode({"image": b64encode(image)})
            if len(body) > 8_000_000:
                raise AuditError("图片编码后超过 8 MB，请压缩后上传。", 413)
            self.store.reserve(self.settings.baidu_ocr_monthly_limit)
            try:
                with httpx.Client(timeout=25, trust_env=False) as client:
                    delay = self._next_request - monotonic()
                    if delay > 0:
                        sleep(delay)
                    self._next_request = monotonic() + REQUEST_INTERVAL_SECONDS
                    result = client.post(
                        f"https://aip.baidubce.com/rest/2.0/ocr/v1/{endpoint}",
                        content=body,
                        headers={
                            "Content-Type": "application/x-www-form-urlencoded",
                            "Authorization": "Bearer " + token,
                        },
                    )
                    result.raise_for_status()
                    text = extract(kind, json.loads(result.content, parse_float=str))
            except (httpx.HTTPError, ValueError, UnicodeError):
                raise AuditError("百度 OCR 请求失败，已停止。请核对网络和凭据或手动填写。", 502) from None
            self.store.cache(key, text)
            return text, True
