"""在已核对版本的模拟制度上生成办事指引。规则只选择适用条款，不做审批。"""

import re
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt

from knowledge_qa.core.settings import ROOT
from knowledge_qa.ingestion.parsers.documents import parse_document
from knowledge_qa.schemas.rag import Chunk, TextUnit


class GuideInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scenario: str
    values: dict[str, str | StrictInt | StrictFloat] = Field(default_factory=dict)


class GuideField(BaseModel):
    key: str
    label: str
    type: Literal["select", "number", "text"]
    options: list[str] = Field(default_factory=list)
    required: bool = True
    placeholder: str = ""


class GuideForm(BaseModel):
    id: str
    title: str
    description: str
    fields: list[GuideField]
    example: dict[str, str]


class GuideSource(TextUnit):
    filename: str


class GuideResult(BaseModel):
    title: str
    summary: str
    materials: list[str]
    steps: list[str]
    notes: list[str]
    draft: str
    sources: list[GuideSource]
    nightly_limit: int | None = None


PURPOSE = GuideField(key="purpose", label="事由", type="text", required=False, placeholder="选填，用于起草申请")
# 申领理由与《设备申领制度》第十条逐项对应。
REASONS = ["新员工入职", "达到使用年限", "设备故障", "岗位调整", "项目临时增配", "设备丢失或损毁"]
FORMS = [
    GuideForm(
        id="equipment", title="设备申领", description="按岗位和预算核对设备配置、申领条件与审批人。",
        fields=[
            GuideField(key="role", label="岗位序列", type="select",
                       options=["研发技术类", "设计创意类", "销售客户类", "职能管理类", "实习生/外包"]),
            GuideField(key="reason", label="申领原因", type="select", options=REASONS),
            GuideField(key="amount", label="申领金额（元）", type="number", placeholder="例如 12500"),
            PURPOSE,
        ],
        example={"role": "研发技术类", "reason": "新员工入职", "amount": "12500", "purpose": "本地模型开发"},
    ),
    GuideForm(
        id="travel", title="差旅申请", description="按职级、目的地类别和出差天数确定住宿上限与审批要求。",
        fields=[
            GuideField(key="grade", label="员工职级", type="select", options=["A级", "B级", "C级", "D级"]),
            GuideField(key="region", label="目的地类别", type="select",
                       options=["一类地区", "二类地区", "三类地区", "境外地区"]),
            GuideField(key="days", label="连续出差天数", type="number", placeholder="例如 3"),
            PURPOSE,
        ],
        example={"grade": "D级", "region": "一类地区", "days": "3", "purpose": "客户回访"},
    ),
    GuideForm(
        id="expense", title="费用报销", description="按费用类别和单据总额列出报销凭证与办理时限。",
        fields=[
            GuideField(key="category", label="费用类别", type="select",
                       options=["差旅费", "业务招待费", "市内交通费", "办公费", "培训费", "会议费"]),
            GuideField(key="amount", label="报销单合计（元）", type="number", placeholder="例如 5500"),
            PURPOSE,
        ],
        example={"category": "业务招待费", "amount": "5500", "purpose": "客户接待"},
    ),
]


# 固定三个样例及规则版本。原文有变必须先复核规则，不能拿新条款为旧结论背书。
SAMPLES = ROOT / "data" / "samples"
POLICIES = {
    "equipment": ("设备申领制度.docx", "bdbbacd36dc548b08b5aba8b430c3979863f1c75839267a27b3972946dc6a884"),
    "travel": ("差旅报销制度.docx", "9f5ccada28c40c81726892719cfd2d115e8b48feacfbd59da3637dab6dc160ee"),
    "expense": ("费用报销办理流程.docx", "2791d588e6d720efa8b9f48acd44fac2fc3965c621f2f1aff5f78351101e393e"),
}


class PolicyUnavailable(Exception):
    """样例缺失、版本变更或条款位置无法核实。"""


@lru_cache(maxsize=len(POLICIES))
def _sections(filename: str, content: bytes) -> list[Chunk]:
    return parse_document(filename, content)


class Policy:
    """复用知识库的 DOCX 解析器，用正文标题和表格首列定位原文。每次请求单独收集依据。"""

    def __init__(self, scenario: str):
        self.filename, expected = POLICIES[scenario]
        content = (SAMPLES / self.filename).read_bytes()
        if sha256(content).hexdigest() != expected:
            raise PolicyUnavailable
        self.sections = _sections(self.filename, content)
        self.sources: list[GuideSource] = []

    def cite(self, heading: str, *, row: str = "", paragraphs: tuple[int, ...] = ()) -> dict[str, str]:
        """段落编号从 1 开始，表格保留表头和目标行。"""
        section = next((s for s in self.sections if s.heading.endswith(heading)
                        and s.kind == ("table" if row else "text")), None)
        if section is None:
            raise PolicyUnavailable
        units = section.units
        columns = {}
        if row:
            match = next((u for u in units[1:] if u.text.startswith(f"{row} | ")), None)
            if not match:
                raise PolicyUnavailable
            units = [units[0], match]
            columns = dict(zip(units[0].text.split(" | "), match.text.split(" | "), strict=True))
        elif paragraphs:
            units = [units[n - 1] for n in paragraphs]
        self.sources.append(GuideSource(
            filename=self.filename, location=f"{heading} · {units[-1].location}" if row else heading,
            text="\n".join(u.text for u in units),
        ))
        return columns


def _equipment(p: Policy, role: str, reason: str, amount: str, purpose: str) -> GuideResult:
    config = p.cite("第九条 岗位配置标准", row=role)
    p.cite("第十条 申领条件", paragraphs=(REASONS.index(reason) + 2,))
    condition = p.sources[-1].text.split("）", 1)[-1].rstrip("；。")
    p.cite("第十三条 申领流程")
    p.cite("第十四条 办理时限", paragraphs=(2, 3, 4, 5))
    p.cite("第十一条 不予申领的情形")
    if Decimal(amount) > 30000:
        approval = "超过 30,000 元，报总经理审批"
    elif Decimal(amount) > 10000:
        approval = "超过 10,000 元，报分管领导审批"
    else:
        approval = "不超过 10,000 元，标准内由行政部负责人签批"
    return GuideResult(
        title="设备申领", summary=f"本次申领 {amount} 元，{approval}。",
        materials=["《设备申领单》填写名称、规格型号、数量、用途和期望到货时间", "部门负责人签字确认"],
        steps=[
            f"先核对申领条件是否满足。{condition}。",
            "提交行政部，1 个工作日内审核配置、现有设备和库存。",
            f"需求审核通过后，按本次金额办理。{approval}。涉及分管领导或总经理审批的时限为 2 个工作日。",
            "有库存时 2 个工作日内调拨。需采购时，标准配置到货不超过 10 个工作日，定制或特殊配置不超过 20 个工作日。",
            "与行政部共同验收，登记后签署《设备领用登记表》。",
        ],
        notes=[
            f"{role}配置上限为{config['办公电脑配置']}。移动终端为{config['移动终端']}，外设为{config['外设配置']}。",
            "超出配置标准时，第十一条列为不予受理或暂缓发放，第十三条另有报批要求。请先向行政部核实。",
        ],
        draft=f"设备申领单（草稿）\n岗位：{role}\n申领原因：{reason}\n用途：{purpose}\n设备名称、规格及数量：待补充\n"
              f"申领金额：{amount} 元\n期望到货时间：待补充\n部门负责人签字：待确认",
        sources=p.sources,
    )


def _travel(p: Policy, grade: str, region: str, days: str, purpose: str) -> GuideResult:
    abroad = region == "境外地区"
    p.cite("第十条 出差申请与审批权限", paragraphs=(1, ["D级", "C级", "B级", "A级"].index(grade) + 2, 6))
    approval = p.sources[-1].text.splitlines()[1].split("）", 1)[-1].rstrip("；。")
    limit = p.cite("表2 住宿费限额标准（单位：元/人·天）", row=grade)[region]
    p.cite("第二十一条 住宿天数计算")
    p.cite("第十一条 出差天数与人数控制")
    materials = ["出差申请写明事由、目的地、起止日期、同行人员、交通工具和费用预算"]
    steps = ["出差前在办公系统提交申请。", f"{approval}。审批人收到申请后 1 个工作日内完成审批。"]
    notes = ["住宿按实际住宿夜数计算，以发票记载的入住和离店日期为准。", "多人同行需说明必要性，并经上一级审批人核准。"]
    if int(days) > 15:
        steps.append("连续出差超过 30 日，须报董事长批准。" if int(days) > 30 else "连续出差超过 15 日，须报总经理批准。")
    extra = ""
    if abroad:
        p.cite("第三十一条 境外出差的特别审批")
        materials.append("补充出访任务、邀请方、行程安排及外汇使用计划")
        steps.append("境外及港澳台行程还需经总经理批准，并报董事长备案。")
        notes.append("单个国家停留原则上不超过 7 天，出访国家原则上不超过 3 个，同一团组原则上不超过 5 人。")
        extra = "\n出访任务、邀请方、行程安排及外汇使用计划：待补充"
    p.cite("第二十八条 报销凭证要求", paragraphs=(2, 3, 4, 5, 6) if abroad else (2, 3, 4, 5))
    materials.append("报销时留存审批单、交通票据、住宿发票、公务事由说明及成果材料")
    if abroad:
        materials.append("另备出入境记录、汇率折算说明及境外票据中文摘要")
    p.cite("第三十三条 外汇与回国结算" if abroad else "第二十七条 报销时限")
    steps.append(f"行程结束后 {10 if abroad else 15} 个工作日内提交报销申请。")
    return GuideResult(
        title="差旅申请", summary=f"{grade}员工赴{region}出差 {days} 天，住宿限额为每人每天 {limit} 元。",
        nightly_limit=int(limit),
        materials=materials, steps=steps, notes=notes,
        draft=f"出差申请（草稿）\n职级：{grade}\n事由：{purpose}\n目的地：{region}（具体地点待补充）\n"
              f"起止日期：待补充，共 {days} 天\n同行人员、交通工具及费用预算：待补充{extra}",
        sources=p.sources,
    )


def _expense(p: Policy, category: str, amount: str, purpose: str) -> GuideResult:
    rule = p.cite("表 1 各类费用报销凭证材料清单", row=category)
    p.cite("5. 分级审批", paragraphs=(1,))
    p.cite("3. 系统填报报销单", paragraphs=(1, 3))
    p.cite("4. 部门负责人初审", paragraphs=(1, 3))
    p.cite("6. 财务审核", paragraphs=(1, 3))
    p.cite("资金支付", paragraphs=(1, 3))
    total = Decimal(amount)
    if total >= 200000:
        approval = "须经总经理审批"
    elif total >= 50000:
        approval = "增加财务部负责人审批"
    elif total >= 5000:
        approval = "增加分管领导审批"
    else:
        approval = "部门负责人审批后直接转财务审核"
    notes = [rule["特别要求"] + "。"]
    if category in ("业务招待费", "差旅费"):
        p.cite("1. 费用发生与事前审批", paragraphs=(1,))
        notes.append("须提前申请，并在填报时关联申请单编号。紧急情况须在费用发生后 2 个工作日内补办并说明原因。")
        if category == "业务招待费":
            notes.append("单次招待预算超过 3,000 元须经分管领导事前审批。")
    if total > 50000:
        notes.append("单张报销单超过 50,000 元，付款前须经财务部负责人复核。")
    return GuideResult(
        title="费用报销", summary=f"{category}报销单合计 {amount} 元，{approval}。",
        materials=[f"必备凭证包括{rule['必备凭证']}", f"补充材料包括{rule['补充材料']}"],
        steps=[
            "每月 1 日至 10 日填报并关联电子发票或上传票据影像，逾期顺延至次月。",
            "部门负责人在 2 个工作日内初审。本人提交的报销单由分管领导初审。",
            f"按整单金额分级，{approval}。",
            "审批通过后财务在 3 个工作日内审核，每月 25 日至 28 日集中付款。",
        ],
        notes=notes,
        draft=f"费用报销单（草稿）\n费用类别：{category}\n报销金额：{amount} 元\n事由：{purpose}\n"
              f"发生日期、成本中心和项目归属：待补充\n待附凭证：{rule['必备凭证']}\n补充材料：{rule['补充材料']}",
        sources=p.sources,
    )


def generate_guide(request: GuideInput) -> GuideResult:
    form = next((item for item in FORMS if item.id == request.scenario), None)
    if form is None:
        raise ValueError("请选择设备申领、差旅申请或费用报销。")
    if request.values.keys() - {field.key for field in form.fields}:
        raise ValueError("表单包含其他事项的字段，请重新选择事项。")
    values = {}
    for field in form.fields:
        value = str(request.values.get(field.key, "")).strip()
        if field.required and not value:
            raise ValueError(f"请补充{field.label}。")
        if field.options and value not in field.options:
            raise ValueError(f"请从列表中选择{field.label}。")
        if field.key == "amount" and (not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,2})?", value) or Decimal(value) <= 0):
            raise ValueError("请输入正数金额，整数部分不超过 12 位，最多两位小数。")
        if field.key == "days" and not re.fullmatch(r"[1-9][0-9]{0,3}", value):
            raise ValueError("请输入 1 至 9999 的整数天数。")
        if field.key == "purpose" and (len(value) > 200 or not value.isprintable()):
            raise ValueError("请将事由写在一行，不超过 200 字。")
        values[field.key] = value or "待补充"
    handler = {"equipment": _equipment, "travel": _travel, "expense": _expense}[form.id]
    return handler(Policy(form.id), **values)
