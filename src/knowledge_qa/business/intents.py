"""协作入口的意图判定。业务、操作、对话行为分开记录，未消歧前不创建任务。"""

import re
from dataclasses import dataclass
from unicodedata import normalize

from .decision import Decision
from .planning import (
    NO_CHECKS,
    NO_REPORT,
    REPORT,
    RISK,
    TICKET,
    Budget,
    Limits,
    normalized,
    requested,
    simple_policy,
)
from .preferences import SENSITIVE

DEVICE = r"电脑|设备|笔记本|显示器|主机|键盘|鼠标"
RETURN = r"归还|交还|退还|还给|交回"
REPAIR = r"报修|维修|怎么修|黑屏|开不了机|无法开机|坏了|故障|损坏"
STAY = r"住宿|住店|房费|住几晚"
AUDIT = r"审单|审票|发票识别|(?:审核|查重|预审).{0,10}(?:发票|报销单|合同)|(?:发票|报销单|合同).{0,8}(?:审核|预审|查重)"
DOMAIN = {"设备申领": "行政管理", "差旅申请": "差旅管理", "费用报销": "财务管理", "经营分析": "经营分析"}
ACTIONS = {
    "message": "新建申请",
    "preview": "方案试算",
    "apply": "采用试算",
    "discard": "恢复原方案",
    "resume": "恢复执行",
}
EXAMPLES = {
    "设备申领": "帮我申领一台电脑",
    "差旅申请": "帮我准备出差申请",
    "费用报销": "我要报销费用",
    "经营分析": "按区域对比销售额和毛利率",
    "设备报修": "电脑出现故障，请准备报修工单",
    "设备换新": "申请更换电脑",
    "归还设备": "如何归还电脑？",
    "查询制度": "查询电脑申领制度",
}


class Clarify(Exception):
    """候选只填入编辑框。选项不能成为版本号、确认动作、审批或提交指令。"""

    def __init__(self, question, choices=(), *, kind="ambiguous", page=None, new=False, status=422):
        super().__init__(question)
        self.status = status
        self.info = {
            "question": question,
            "kind": kind,
            "page": page,
            "new_task": new,
            "options": [{"label": k, "text": v} for k, v in choices],
        }

    async def suggest(self, settings, use_model, text, *, circuit, budget=None):
        """只给模糊输入排序，不让模型自行选中候选或填写业务字段。"""
        options = self.info["options"]
        if not use_model or self.info["kind"] != "ambiguous" or not options:
            return
        budget = budget or Budget(Limits.read(settings))
        decision = Decision(settings, True, budget, circuit=circuit)
        result = await decision.choose(
            "按用户真实意图推荐一个待确认的方向。区分问制度、申请、报修、归还和否定。依据不足选不确定",
            text,
            {"推荐方向": ["不确定", *(o["label"] for o in options)]},
            {"推荐方向": "不确定"},
        )
        self.info.update(engine=decision.engine, notice=decision.notice, usage=budget.summary())
        if result["推荐方向"] != "不确定":
            self.info["suggestion"] = result["推荐方向"]
            options.sort(key=lambda o: o["label"] != result["推荐方向"])


def examples(*names, device="电脑"):
    return [(name, EXAMPLES[name].replace("电脑", device)) for name in names]


def domain(route, text):
    if route in DOMAIN:
        return DOMAIN[route]
    if re.search("账号|账户|网络|登录|密码|邮箱|权限", text):
        return "IT 服务"
    if re.search(DEVICE, text):
        return "行政管理"
    if re.search("报销|发票|票据|付款", text):
        return "财务管理"
    if re.search("差旅|出差", text):
        return "差旅管理"
    if re.search("入职|离职|职级|考勤|年假|人事|请假", text):
        return "人力资源"
    return "服务咨询"


def route_hint(goal):
    goal = normalized(goal)
    if simple_policy(goal):
        return "服务咨询"
    if re.search(
        "销售额|毛利|营收|订单数|客单价|成本|经营(?:数据|分析|诊断|体检|异常|报告|概况|情况|简报|月报|周报|风险|复盘|状况)|销售(?:情况|分析|简报|报告)",
        goal,
    ):
        return "经营分析"
    if re.search("报修|坏了|丢失|故障|退回|怎么补|不全|到账|登录|维修", goal):
        return "服务咨询"
    if re.search("申领|领用|申请.{0,30}(电脑|设备)", goal):
        return "设备申领"
    if re.search("报销|招待费", goal):
        return "费用报销"
    if re.search("差旅|出差", goal):
        return "差旅申请"
    return None


def route_for(text):
    if re.search(DEVICE, text) and re.search(RETURN, text):
        return "服务咨询"
    if (
        re.search(STAY, text)
        and re.search("出差|差旅|[a-dA-D]级|类地区", text)
        and not re.search("我要报销|报销申请|报销期限", text)
    ):
        return "差旅申请"
    if simple_policy(text):
        return "服务咨询"
    if re.search("申领|领用|申请.{0,15}(?:电脑|设备)|换新|申请更换", text) and not re.search(
        "报修|怎么修", text
    ):
        return "设备申领"
    if re.search("我要报销|报销单|费用报销", text):
        return "费用报销"
    if re.search("出差申请|差旅申请|申请出差", text):
        return "差旅申请"
    hint = route_hint(text)
    if hint:
        return hint
    if re.search(
        REPAIR
        + "|工单|账号|帐号|账户|软件|网络|密码|发票|职级|请假|考勤|薪资|社保|人事|入职手续|离职手续|年假|报障",
        text,
    ):
        return "服务咨询"
    if re.search(DEVICE + "|新员工.*(?:配|领)", text):
        return "设备申领"
    return None


@dataclass(frozen=True)
class Reading:
    text: str
    route: str
    basis: str
    follow: bool
    excluded: bool = False

    def describe(self, op, snap):
        text, route = self.text, self.route
        action = ACTIONS[op]
        extras = []
        if op == "message":
            if route == "经营分析":
                action = "指标对比" if len(requested(snap["goal"])) > 1 else "指标分析"
                if RISK.search(snap["goal"]):
                    extras.append("异常核查")
                if REPORT.search(snap["goal"]):
                    extras.append("生成报告")
                if re.search("最低|最高|最多|最少", text):
                    extras.append("排名查询")
            elif route == "服务咨询":
                action = (
                    "制度查询"
                    if simple_policy(snap["goal"]) or not TICKET.search(snap["goal"])
                    else "工单分派"
                )
                if re.search(RETURN, text):
                    extras.append("设备归还")
                elif re.search(REPAIR, text):
                    extras.append("设备报修")
            elif self.follow:
                action = (
                    "修改条件"
                    if any(c["before"] for c in snap["changes"].values())
                    else ("补充条件" if snap["changes"] else "查询当前方案")
                )
        if route not in ("服务咨询", "经营分析"):
            if re.search("查|标准|制度|限额|上限", text):
                extras.append("制度查询")
            if route == "差旅申请" and snap.get("lodging"):
                extras.append("住宿费测算")
            if op == "preview" and snap.get("fields"):
                extras.append("比较方案")
            if re.search("谁批|谁签|谁审批|审批|签批", text):
                extras.append("审批路径")
        values = snap["trial"] if snap.get("trial") is not None else snap.get("fields", {})
        origins = {**snap.get("origins", {}), **snap.get("trial_origins", {})}
        slots = [{"label": snap["labels"][k], "value": v, "turn": origins.get(k)} for k, v in values.items()]
        if route == "经营分析" and requested(snap["goal"]):
            slots.append({"label": "指标", "value": "、".join(requested(snap["goal"]))})
        if route == "经营分析" and TICKET.search(snap["goal"]):
            extras.append("起草核查工单")
        if snap.get("nights"):
            slots.append({"label": "实际住宿", "value": f"{snap['nights']} 晚", "turn": snap["night_turn"]})
        return {
            "domain": domain(route, snap["goal"]),
            "route": route,
            "action": action,
            "secondary": extras,
            "dialogue": "继续任务" if self.follow else "新任务",
            "basis": self.basis,
            "excluded": self.excluded,
            "slots": slots,
            "missing": snap.get("missing", []),
        }


def interpret(text, current="", *, attached=False, operation="message"):
    """先消除明确否定，再判断独立事项。同一事项的查询、试算和补充由状态机处理。"""
    if operation in ("apply", "discard", "resume"):
        return Reading(text, current, "当前任务的明确操作", True)
    original = text.strip()
    if SENSITIVE.search(original):
        raise Clarify("请移除输入中的凭据后再发送。", kind="sensitive")
    text = normalize("NFKC", original)
    parts = [
        s.strip()
        for s in re.split(r"(?<!\d),|,(?!\d)|[。;!?]|(?:顺便|另外|同时|然后|还要|还想|再帮我|而是)", text)
        if s.strip()
    ]
    negated = [
        p
        for p in parts
        if re.match(
            r"^(?:我)?(?:先)?(?:不要|不想|不需要|不是要|不是想|不是|并非要|别|不用|不)(?:再|帮我|办理|去)?(?:申领|申请|领用|报修|维修|报销|出差|建单|生成工单|提交|审核|审单|查|分析|派单|归还|退还|转工单|建工单)",
            p,
        )
    ]
    if negated:
        positive = [p for p in parts if p not in negated]
        if not positive:
            raise Clarify("已排除你否定的操作。接下来想查询什么或办理哪件事？", kind="negative")
        text = "，".join(positive)
        if (
            (subject := re.search(DEVICE, original))
            and not re.search(DEVICE, text)
            and re.search(RETURN + "|报修|维修", text)
        ):
            text = subject[0] + text
        if re.search("建单|派单|工单|提交|报修", " ".join(negated)) and not re.search(
            "申请|申领|领用|起草", text
        ):
            text = "仅咨询，" + text
        parts = positive

    check_boundary(text, current)
    route = resolve_parts(text, parts, current)
    if negated and not route:
        raise Clarify("已排除你否定的操作。请明确接下来要查询或办理的事项。", kind="negative")
    return contextualize(original, text, route, current, attached, bool(negated))


def check_boundary(text, current):
    if re.search(AUDIT, text):
        raise Clarify("请在智能审单中选择原件。是否启用 OCR 由你单独确认。", kind="handoff", page="audit")
    if re.search("知识库|上传的文档|我上传的文件", text):
        raise Clarify("请在知识问答中选择文档，再从原文查证。", kind="handoff", page="knowledge")
    if re.search(r"直接(?:打款|支付|付款|审批通过)|替我审批|自动(?:提交|付款)|跳过(?:人工|复核|审批)", text):
        raise Clarify("此处只能查制度和准备草稿，不能代为审批、付款或跳过确认。", kind="restricted")
    if re.search("找回(?:任务|上次)|切回|打开上次|上次那|昨天那个|恢复上次", text):
        raise Clarify("请从任务记录选择要继续的事项，再补充条件。", kind="recall", page="history")
    if current and re.fullmatch(
        r"(?:算了[, ]*)?(?:取消|放弃|停止)(?:刚才的|这个|当前)?(?:任务|申请|办理)?[吧。! ]*", text
    ):
        raise Clarify(
            "如要结束当前任务，请展开“本轮用了什么”并选择“取消任务”。", kind="control", page="control"
        )


def resolve_parts(text, parts, current):
    """只把含独立业务动作的分句拆开，条件和产物跟随相邻的事项。"""
    route = route_for(text)
    independent = {}
    subject = None
    prefix = []
    for part in parts:
        topic = route_for(part)
        if not topic or not re.search(
            "帮|申请|申领|报修|报销|查|统计|分析|对比|领用|归还|退还|维修|出差", part
        ):
            if subject:
                independent[subject] += "，" + part
            else:
                prefix.append(part)
            continue
        # 产物与条件附属于主业务，只有带独立对象的操作才构成另一个任务。
        if topic == "服务咨询" and not re.search(
            DEVICE + "|发票|账号|密码|差旅|报销|报修|维修|登录|账户", part
        ):
            continue
        if topic == "差旅申请" and re.search("出差结束|差旅费|出差后", part) and "申请" not in part:
            continue
        if topic == "费用报销" and route == "差旅申请" and re.search("上限|最高|能报|限额|最多", part):
            continue
        subject = topic
        if topic in independent:
            independent[topic] += "，" + part
        else:
            independent[topic] = "，".join([*prefix, part])
            prefix.clear()
    if (
        set(independent) == {"服务咨询", "设备申领"}
        and re.search(DEVICE, independent["服务咨询"])
        and not re.search(RETURN + "|报修|维修", independent["服务咨询"])
    ):
        route = "设备申领"
        independent.pop("服务咨询")
    if (
        len(independent) > 1
        and not (
            set(independent) <= {"差旅申请", "费用报销"}
            and not re.search("我要报销|还要|顺便|另外|再帮我", text)
        )
        and not (set(independent) == {"服务咨询", "设备申领"} and re.search("申领原因|设备故障", text))
    ):
        raise Clarify(
            "涉及多项业务，请先选一项。其余事项可另开任务，避免混用申请条件。",
            list(independent.items()),
            kind="multiple",
            new=bool(current),
        )
    return route


def contextualize(original, text, route, current, attached, negated):
    if (
        current == "设备申领"
        and re.search("设备故障|设备丢失或损毁", text)
        and not re.search("报修|维修", text)
    ):
        route = current
    if current == "费用报销" and "差旅费" in text and "申请出差" not in text:
        route = current
    if (
        current == "差旅申请"
        and route == "费用报销"
        and re.search("住宿|房费|出差", text)
        and not re.search("我要报销|报销申请", text)
    ):
        route = current
    if (
        current == "设备申领"
        and route == "服务咨询"
        and simple_policy(text)
        and not re.search(RETURN + "|报修|维修|丢失|故障|报销|发票|出差", text)
    ):
        route = current
    if current and route and route != current:
        raise Clarify(
            f"当前是{current}。要另开{route}任务吗？原任务和草稿会保留。",
            [(f"另开{route}", text if negated else original)],
            kind="switch",
            new=True,
            status=409,
        )
    if (
        not current
        and not attached
        and (device := re.search(DEVICE, text))
        and (
            re.search("是修还是换|报修还是换|换还是修|还是报修", text)
            or not re.search(
                r"申领|领用|申请|查|标准|材料|制度|多久|能否|可以|报修|维修|怎么修|换新|配发|配电脑|审批|发放|离职|故障|丢失|新员工|损坏|坏了|黑屏|开不了机|无法开机|归还|交还|退还|还给|交回|领电脑",
                text,
            )
        )
    ):
        raise Clarify(
            device[0] + "需要怎样处理？",
            examples("设备报修", "设备换新", "归还设备", "查询制度", device=device[0]),
        )
    if not route and not current and not attached:
        raise Clarify(
            "请补充具体事项，或选一个方向继续描述。",
            examples("设备申领", "差旅申请", "费用报销", "经营分析", "设备报修", "查询制度"),
        )
    if not route and not current and attached:
        route = "经营分析"
    if (
        not route
        and current
        and re.fullmatch(
            r"(?:请|帮我|麻烦|这个|那个|上面那个|把|一下|看看|看|处理|办|弄|搞|搞定|吧|下|[?!。 ,])+", text
        )
    ):
        raise Clarify("想了解当前任务的哪一项？请写明需要查询或修改的条件。", kind="ambiguous")
    basis = (
        "沿用当前任务的业务与已有条件"
        if current
        else ("根据导入的订单表识别" if attached and route == "经营分析" else "根据本轮业务和操作表达识别")
    )
    if not current and not attached:
        evidence = re.findall(
            r"申领|领用|设备|电脑|笔记本|归还|退还|报修|故障|报销|出差|差旅|住宿|发票|账号|登录|审批|申请|限额|制度|期限|材料|职级|销售额|毛利率?|订单数|经营分析|客单价|营收|成本|异常|报告|试算|如果",
            text,
        )
        if evidence:
            basis = "识别到" + "、".join("「" + item + "」" for item in list(dict.fromkeys(evidence))[:5])
    active = text if negated else original
    if (current or route) == "经营分析":
        # 即使前面已去掉否定分句，也要把限制传给执行器。被否定的成本、异常等不能当成新请求。
        for pattern, marker in ((NO_REPORT, "不出文稿"), (NO_CHECKS, "不追加核查")):
            if pattern.search(original):
                active = pattern.sub(marker, active)
                if not pattern.search(active):
                    active += "，" + marker
    return Reading(active, current or route, basis, bool(current), negated)
