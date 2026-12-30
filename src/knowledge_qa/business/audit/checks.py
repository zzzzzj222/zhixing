"""明确且可复算的核对规则。金额采用人民币元、十进制定点运算，不采信模型算术。"""

import re
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Literal
from unicodedata import normalize

from pydantic import BaseModel, ConfigDict, Field, field_validator

from knowledge_qa.business.guides import Policy

from .store import CST, AuditStore

CATEGORIES = Literal["差旅住宿", "差旅费", "业务招待费", "市内交通费", "办公费", "培训费", "会议费", "其他"]
TYPES = {"invoice": "发票", "expense": "报销单", "contract": "合同"}


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Fields(Input):
    number: str = Field("", max_length=48)
    code: str = Field("", max_length=12)
    date: str = Field("", max_length=10)
    total: str = Field("", max_length=18)
    net: str = Field("", max_length=18)
    tax: str = Field("", max_length=18)
    claim: str = Field("", max_length=18)
    buyer: str = Field("", max_length=100)
    seller: str = Field("", max_length=100)
    item: str = Field("", max_length=100)

    @field_validator("total", "net", "tax", "claim")
    @classmethod
    def money(cls, value):
        if not value:
            return ""
        value = normalize("NFKC", value)
        if not re.fullmatch(r"(?:[0-9]{1,12}|[0-9]{1,3}(?:,[0-9]{3}){1,3})(?:\.[0-9]{1,2})?", value):
            raise ValueError("金额须为非负人民币金额，最多两位小数。")
        return f"{Decimal(value.replace(',', '')):.2f}"

    @field_validator("number", "code")
    @classmethod
    def standardize(cls, value):
        return normalize("NFKC", value).upper().replace(" ", "")


class Review(Input):
    document_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    fields: Fields
    category: CATEGORIES = "其他"
    grade: Literal["A级", "B级", "C级", "D级", ""] = ""
    region: Literal["一类地区", "二类地区", "三类地区", "境外地区", ""] = ""
    nights: int | None = Field(None, ge=1, le=365, strict=True)
    use_model: bool = Field(False, strict=True)


class Approval(Input):
    decision: Literal["通过", "退回"]
    note: str = Field(default="", max_length=500)


def field_check(doc, review: Review):
    fields = review.fields
    kind = doc["kind"]
    issues = []
    if kind == "invoice":
        if not re.fullmatch(r"[0-9]{8}|[0-9]{20}", fields.number):
            issues.append("请核对 8 位发票号码或 20 位数电票号。")
        elif len(fields.number) == 8 and not re.fullmatch(r"[0-9]{10}|[0-9]{12}", fields.code):
            issues.append("8 位票号还需要 10 或 12 位发票代码。")
    elif not re.fullmatch(r"[0-9A-Z_\-/\u4e00-\u9fff]{3,48}", fields.number):
        issues.append(f"请补齐{TYPES[kind]}编号。")
    if not fields.buyer or not fields.seller:
        issues.append(
            {
                "invoice": "请核对购买方和销售方。",
                "contract": "请核对合同甲乙方。",
                "expense": "请补齐报销人与所属部门。",
            }[kind]
        )
    try:
        when = date.fromisoformat(fields.date)
        if when > datetime.now(CST).date():
            issues.append("单据日期晚于今天，请核对。")
    except ValueError:
        issues.append("请填写有效的单据日期。")
    edits = [k for k, v in fields.model_dump().items() if v != doc["fields"][k]]
    return {
        "issues": issues,
        "edits": edits,
        "tool": "字段校验",
        "summary": "、".join(dict.fromkeys(doc["methods"]))
        + f" · 共 {len(doc['methods'])} 页，人工修改 {len(edits)} 项。",
        "details": ["仅检查格式与完整性，未进行发票验真。"] if kind == "invoice" else [],
    }


def amounts(doc, review: Review):
    f = review.fields
    issues, details = [], []
    total, claim = Decimal(f.total or 0), Decimal(f.claim or 0)
    if not total or not claim:
        issues.append("单据总额与本次申请金额都应大于零。")
    elif claim > total:
        issues.append(f"申请金额高于单据总额 {claim - total:,.2f} 元。")
    else:
        details.append(f"申请 {claim:,.2f} 元，单据总额 {total:,.2f} 元。")
    if doc["kind"] == "invoice":
        with localcontext() as arithmetic:
            arithmetic.prec = 48
            for position, item in enumerate(doc["items"], 1):
                expected = (Decimal(item["qty"]) * Decimal(item["price"])).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                details.append(f"{item['name']} · {item['qty']} × {item['price']} = {expected:,.2f} 元。")
                if expected != Decimal(item["amount"]):
                    issues.append(f"第 {position} 项数量与单价的乘积不等于明细金额，请核对折扣或舍入。")
        if not f.net or not f.tax:
            issues.append("请补齐不含税金额和税额，免税票请确认后填 0。")
        else:
            value = Decimal(f.net) + Decimal(f.tax)
            details.append(f"不含税金额 {Decimal(f.net):,.2f} + 税额 {Decimal(f.tax):,.2f} = {value:,.2f} 元。")
            if value != total:
                issues.append(f"价税合计与票面总额相差 {abs(value - total):,.2f} 元。")
    else:
        label = "付款计划合计" if doc["kind"] == "contract" else "票据合计"
        if not f.net:
            issues.append(f"请填写{label}，用于核对总额。")
        elif Decimal(f.net) != total:
            issues.append(f"{label}与单据总额相差 {abs(Decimal(f.net) - total):,.2f} 元。")
        else:
            details.append(f"{label}与单据总额一致。")
    return {
        "issues": issues,
        "details": details,
        "tool": "Decimal 金额核算",
        "summary": issues[0] if issues else details[-1],
    }


def duplicates(doc, review: Review, store: AuditStore):
    previous = store.previous(doc, review.fields.model_dump())
    if not previous and (
        review.fields.number != doc["fields"]["number"] or review.fields.code != doc["fields"]["code"]
    ):
        previous = store.previous(doc, doc["fields"])
    problems = [f"与已通过的审单记录 #{previous} 重复。"] if previous else []
    return {
        "issues": problems,
        "previous": previous,
        "tool": "本机审单台账",
        "summary": problems[0] if problems else "本机已通过的记录中未发现重复。",
        "details": ["按文件摘要或同类单据编号比对。未覆盖其他系统及退回记录。"],
    }


def policy_checks(doc, review: Review, focus="凭证要求"):
    if doc["kind"] == "contract":
        return {
            "issues": [],
            "details": ["仅对编号、日期、签约方和金额做形式核对。请另行确认条款、签章、履约及付款条件。"],
            "summary": "暂无合同专用制度，条款需另行人工审核。",
            "tool": "制度范围检查",
            "sources": [],
        }
    expense = Policy("expense")
    category = review.category
    issues, details, sources = [], [], []
    is_stay = category == "差旅住宿"
    amount = Decimal(review.fields.claim or 0)
    if category == "其他":
        issues.append("费用类别未匹配模拟制度，请选择适用类别或退回补充。")
    if doc["lodging"] and not is_stay:
        issues.append("单据中包含住宿项目，请按差旅住宿单独核对，不要混合报销。")
    if is_stay:
        travel = Policy("travel")
        travel.cite("第十九条 住宿费限额标准")
        if not all((review.grade, review.region, review.nights)):
            issues.append("住宿限额需要员工职级、目的地类别和实际住宿夜数。")
        else:
            nightly = Decimal(travel.cite("表2 住宿费限额标准（单位：元/人·天）", row=review.grade)[review.region])
            maximum = nightly * review.nights
            details.append(
                f"{review.grade} · {review.region} · 单人标准 {nightly:,.0f} 元 × {review.nights} 晚 = {maximum:,.2f} 元。"
            )
            if amount > maximum:
                issues.append(f"申请金额超出住宿标准 {amount - maximum:,.2f} 元。")
                details.append("主办方指定酒店等例外需另附通知及批准材料，由人工核实。")
            if review.region == "境外地区":
                details.append("请人工确认人民币折算及强制性税费。")
        travel.cite("第二十条 住宿费报销规则", paragraphs=(3,))
        travel.cite("第二十一条 住宿天数计算")
        sources.extend(travel.sources)
    if category != "其他":
        row = expense.cite("表 1 各类费用报销凭证材料清单", row="差旅费" if is_stay else category)
        details.append(f"请核对{row['必备凭证']}。{row['特别要求']}。")
        if category == "办公费" and amount > 2000:
            issues.append("单笔办公费超过 2,000 元，请核对采购申请。")
        if category == "市内交通费" and amount > 200:
            issues.append("本次市内交通费已超过单日 200 元标准，请核对事由说明。")
    heading = {"凭证要求": "2. 原始票据收集与整理", "审批路径": "5. 分级审批", "金额复核": "6. 财务审核"}[focus]
    expense.cite(heading, paragraphs=(1,))
    sources.extend(expense.sources)
    return {
        "issues": issues,
        "details": details,
        "sources": [s.model_dump() for s in sources],
        "summary": issues[0] if issues else details[0],
        "tool": f"模拟制度检索 · {focus}",
    }
