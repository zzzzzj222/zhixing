"""只从本轮原话填写业务字段。试算和正式草稿用不同的值与来源。"""

import re
from copy import deepcopy
from decimal import Decimal
from hashlib import sha256
from unicodedata import normalize

from fastapi import HTTPException

from ..agents import SCENARIOS
from ..analytics import DIMENSIONS, SAMPLE, parse_csv
from ..guides import POLICIES, SAMPLES, GuideInput, PolicyUnavailable, generate_guide
from ..intents import STAY, Clarify, domain, interpret
from ..planning import (
    EXPLORE,
    LOOKUP,
    METRICS,
    NO_CHECKS,
    NO_REPORT,
    REPORT,
    RISK,
    normalized,
)
from ..preferences import SENSITIVE, SIGNALS

PREVIEW = re.compile(r"如果|假设|假如|要是|试算|假定|换成.+呢|(?:降|提|调|改)到.+呢")
APPLY = re.compile(r"(?:采用(?:这个|试算|新方案)|(?:就)?按(?:这个|试算|新方案))(?:结果|方案)?")
DISCARD = re.compile(r"(?:取消|撤销)试算|(?:保留|还是|恢复|仍按|还是按)原(?:方案|申请|来(?:的)?)")
REVISE = re.compile(
    r"(?:就按|(?:确认|确定|正式)改[为成到]?|更正为|纠正为)(?:预算|金额|天数)?"
    r"(\d+(?:\.\d+)?)(元|块|天|日)?"
)
RELATIVE = re.compile(r"(?:再|多|少)?(?:增加|减少|加上|减掉|提高|降低|上调|下调|加|减|多|少|降|涨)\s*\d")
ROUTE_TITLES = {"设备申领": "申请电脑", "差旅申请": "出差申请", "费用报销": "费用报销"}


def chinese_number(text):
    """一万二、一万二千五（百）、一万零五十。不能可靠解释的写法要求重填。"""
    digits = "零一二三四五六七八九"
    total, digit, last_unit = 0, None, 100000
    explicit_zero = False
    for c in text.replace("两", "二"):
        if c == "零":
            if digit is not None or explicit_zero:
                return None
            explicit_zero = True
        elif c in digits:
            if digit is not None:
                return None
            digit = digits.index(c)
        else:
            unit = {"十": 10, "百": 100, "千": 1000, "万": 10000}[c]
            if unit >= last_unit or (digit is None and not (c == "十" and total == 0)):
                return None
            total += (digit or 1) * unit
            digit = None
            last_unit = unit
            explicit_zero = False
    if digit is not None:
        total += digit * (1 if explicit_zero or last_unit == 100000 else last_unit // 10)
    elif explicit_zero:
        return None
    return total


def normal(text):
    text = normalize("NFKC", text)
    text = re.sub(r"(?<=\d),(?=\d{3}(?:\D|$))", "", text)

    def amount(match):
        raw = match.group(1)
        if raw[0].isdigit():
            value = Decimal(raw[:-1]) * 10000
            if value != int(value):
                raise HTTPException(422, "请换算为元后填写完整金额。")
            value = int(value)
        else:
            value = chinese_number(raw)
        if value is None:
            raise HTTPException(422, "金额或天数不明确，请使用阿拉伯数字填写。")
        # 原句没有单位的“降到一万呢”，后续按上下文识别为金额。
        return str(value)

    text = re.sub(r"(?<![\d.])(\d{1,8}(?:\.\d{1,4})?万)(?![\d一二三四五六七八九千百十])", amount, text)
    text = re.sub(
        r"(?<![\d.])([零一二三四五六七八九两十百千万]+)(?=\s*(?:元|块|天|日|万|呢|[?。,]|$))", amount, text
    )
    return text


def read_fields(form, text, prior):
    text = normal(text)
    if RELATIVE.search(text):
        raise HTTPException(422, "请给出修改后的完整金额或天数，避免把增减量当成总量。")
    text = re.sub(r"(?:不是|不要|并非)[^,。]+[,。]\s*(?:而?是|改成|改为)", "", text)
    if re.search(r"(?:不是|并非|不要|取消|去掉|排除).{0,6}\d", text):
        raise HTTPException(422, "请明确需要保留的新值，不能只说明要排除的金额或天数。")
    text = re.sub(r"(?<![A-Za-z])([a-d])\s*级", lambda m: m[1].upper() + "级", text)
    text = re.sub(r"([一二三])类(?!地区)", r"\1类地区", text)
    if form.id == "equipment":
        for word, expanded in (
            ("研发", "研发技术类"),
            ("设计", "设计创意类"),
            ("新员工", "新员工入职"),
            ("新入职", "新员工入职"),
        ):
            if word in text and expanded not in text:
                text += " " + expanded
    fields, uncertain = {}, []
    for field in form.fields:
        key = field.key
        if field.options:
            hits = [v for v in field.options if v in text]
        elif key == "days":
            hits = re.findall(r"(?<![\d.\-])([1-9]\d{0,3})\s*[天日]", text)
            if not hits and prior:
                hits = re.findall(
                    r"(?:^|天数|改为|改成|换成|调整为|按)\s*([1-9]\d{0,3})\s*[呢吗吧?。 ]*$", text
                )
        elif key == "amount":
            if re.search(r"\d\s*(?:[kwKW]|千|万)|\d\s*[,，]\s*\d", text):
                raise HTTPException(422, "请使用完整的人民币金额，例如 12500 元。")
            if re.search(r"[-−]\s*\d+\s*(?:元|块)|(?:预算|金额|^)\s*[-−]\s*\d|\d+\.\d{3,}\s*元", text):
                raise HTTPException(422, "金额须为正数，最多两位小数。")
            number = r"(?<![\d.\-])(\d{1,12}(?:\.\d{1,2})?)"
            hits = re.findall(number + r"\s*(?:元|块)", text)
            if (prior or re.search("预算|金额|报价", text)) and not hits:
                hits = re.findall(
                    r"(?:^|预算|金额|报价|调整为|降至|升至|[调降提改]到|改为|改成|按|换成|或者?)\s*(?:是|为|[:=])?\s*"
                    + number
                    + r"(?![\d.A-Za-z]|\s*(?:台|个|人|年|月|天|日|%|万|千))",
                    text,
                )
            if any(Decimal(n) <= 0 for n in hits):
                raise HTTPException(422, "请填写大于零的金额。")
            if len(hits) == 1 and re.search(
                r"\d+(?:\.\d+)?\s*(?:元|块)?\s*(?:或|还是|到|至|[-~])\s*\d", text
            ):
                hits.append("不确定")
        else:
            hits = re.findall(r"(?:用途|事由|用于)\s*[:是为]?\s*([^,。\n]{1,200})", text)
        values = list(dict.fromkeys(hits))
        if len(values) == 1:
            fields[key] = values[0]
        elif len(values) > 1:
            uncertain.append(key)
    return fields, uncertain


def guide_fields(snap):
    return snap["trial"] if snap.get("trial") is not None else snap["fields"]


def trial_action(snap, text):
    """只在整句话明确表态时结束试算。否定、问句和引述不能按其中的关键词确认。"""
    command = re.sub(r"\s+", "", normalize("NFKC", text)).rstrip("。!.")
    command = re.sub(r"^(?:请|我)?(?:确认|确定)?(?=采用|就按|按|保留|取消|撤销|恢复)", "", command)
    command = re.sub(r"(?:办理|办|执行|处理)?吧?$", "", command)
    if APPLY.fullmatch(command):
        return "apply", text
    if DISCARD.fullmatch(command) or re.fullmatch(r"(?:算了,?)?还是(?:用)?之前那个(?:方案)?", command):
        return "discard", text
    if snap.get("trial") is not None:
        # 明确写出一个正式修改值时，只修订该字段，其他假设不一并带入。
        if match := REVISE.fullmatch(normal(command)):
            number, unit = match.groups()
            is_travel = snap["route"] == "差旅申请"
            if unit and (unit in ("天", "日")) != is_travel:
                raise HTTPException(422, "单位不匹配，请明确要修改的金额或天数。")
            return "message", number + ("天" if is_travel else "元")
        if re.search("采用|按这个|按新方案|保留原|取消试算|撤销试算|正式改|就按", command):
            raise HTTPException(422, "尚未更改原方案。请选择“采用试算”或“保留原方案”，也可以继续试算。")
        return "preview", text
    return ("preview" if PREVIEW.search(text) else "message"), text


def prepare_guide(snap, text, previous, operation):
    form = SCENARIOS[snap["route"]]
    # 首轮也可能已在同一句话的前半段提供了基准值。
    has_context = bool(previous or (operation == "preview" and snap["fields"]))
    changes, conflicts = read_fields(form, text, has_context)
    orig = snap["fields"]
    if operation == "apply" and snap.get("trial") is None:
        raise HTTPException(409, "没有可采用的试算结果。")
    if operation == "discard" and snap.get("trial") is None:
        raise HTTPException(409, "当前没有试算。")
    take_preview = operation in ("apply", "preview") and snap.get("trial") is not None
    target = {**(snap["trial"] if take_preview else orig), **changes}
    for key in conflicts:
        target.pop(key, None)
    if operation == "discard":
        target = orig.copy()
    delta = {
        k: {"before": orig.get(k), "after": target.get(k)}
        for k in set(orig) | set(target)
        if orig.get(k) != target.get(k)
    }
    if (
        previous
        and not changes
        and not conflicts
        and snap.get("night_turn") != snap["turn"]
        and not re.search("住宿|谁签批|谁批|报销上限", text)
        and operation in ("message", "preview")
        and not re.search(
            r"审批|谁批|流程|步骤|材料|怎么办|继续|草稿|时限|多久|能否|需要什么|重算|核对|重新|申请|指引|预算|先看",
            text,
        )
    ):
        raise HTTPException(422, "没找到能直接更新的条件。请写明要改的字段，或选择“新任务”另办一项。")
    labels = {f.key: f.label for f in form.fields}
    snap["labels"] = labels
    snap["missing"] = [f.label for f in form.fields if f.required and f.key not in target]
    if snap.get("lodging"):
        if not snap.get("nights"):
            snap["missing"].append("实际住宿夜数")
        elif target.get("days") and snap["nights"] > int(target["days"]):
            raise Clarify("住宿夜数超过出差天数，请核对行程。", kind="nights")
    snap["changes"] = delta
    trial_sources = snap.get("trial_origins", {})
    if operation == "preview":
        snap["trial_origins"] = {
            key: snap["turn"] if key in changes else trial_sources.get(key, snap["turn"])
            for key in target
            if key in delta
        }
    else:
        snap.pop("trial_origins", None)
    snap["trial"] = target if operation == "preview" else None
    snap["conflicts"] = [labels[k] for k in conflicts]
    if operation != "preview":
        snap["fields"] = target
        for k in delta:
            if k in target:
                snap["origins"][k] = snap["turn"]
            else:
                snap["origins"].pop(k, None)
    suffix = {"days": "天", "amount": "元"}
    snap["goal"] = (
        ROUTE_TITLES[form.title]
        + "，"
        + "，".join(labels[k] + " " + v + suffix.get(k, "") for k, v in target.items())
    )
    if operation == "discard" or operation == "apply":
        snap["conflicts"] = []


def policy_version(route):
    if route == "服务咨询":
        paths = [path for path, _ in POLICIES.values()] + ["新员工资料指引.txt"]
        return sha256(b"".join((SAMPLES / path).read_bytes() for path in paths)).hexdigest()
    if route not in SCENARIOS:
        return ""
    path, _ = POLICIES[SCENARIOS[route].id]
    return sha256((SAMPLES / path).read_bytes()).hexdigest()


def analysis_goal(snap, text, content):
    text = normalized(text)
    previous = snap.get("analysis")
    if not previous:
        return text
    # 同一指纹内才允许继承筛选；新问题可分别覆盖维度、时间和指标。
    orders = parse_csv(content if content is not None else SAMPLE.read_bytes())
    reset = bool(re.search("清除筛选|全部数据|重置筛选|取消筛选", text))
    metrics = list(dict.fromkeys(METRICS.findall(text)))
    append_metrics = bool(re.search("再加|加上|增加|补充|一起|和之前", text))
    carry_actions = not metrics or append_metrics
    if not metrics:
        metrics = snap["metrics"]
    elif append_metrics:
        metrics = list(dict.fromkeys([*snap["metrics"], *metrics]))
    group = next(
        (
            g
            for g, r in [
                ("月份", "按月|各月|月份|每月|趋势"),
                ("部门", "按部门|各部门|每个部门"),
                ("区域", "按区域|各区域|地区|大区"),
                ("合计", DIMENSIONS["合计"]),
            ]
            if re.search(r, text)
        ),
        previous["group_by"],
    )
    added = []
    if not reset:
        for attr, reset_word in [("region", "各区域"), ("department", "各部门")]:
            if (
                previous.get(attr)
                and reset_word not in text
                and not any(getattr(r, attr) in text for r in orders)
            ):
                added.append(previous[attr])
        if previous.get("period") and not re.search(r"\d+(?:[-年月])|各月", text):
            period = previous["period"]
            added.append(period if "-" in period else period + "年")
    key = "、".join(metrics)
    cleaned = METRICS.sub("", text)
    if carry_actions:
        # 仅补筛选或指标时，保留本项任务上轮明确要求的分析产物。新问题可单独改问其他指标。
        if not EXPLORE.search(text) and not LOOKUP.search(text) and not NO_CHECKS.search(text):
            if NO_CHECKS.search(snap["goal"]):
                cleaned += "，不追加核查"
            elif EXPLORE.search(snap["goal"]) and not LOOKUP.search(snap["goal"]):
                cleaned += "，继续分析"
        for pattern, restriction, action in [(RISK, NO_CHECKS, "排查异常"), (REPORT, NO_REPORT, "生成报告")]:
            if pattern.search(snap["goal"]) and not pattern.search(text) and not restriction.search(text):
                cleaned += "，" + action
    rank = re.search(r"(销售额|毛利率|毛利|订单数|成本|客单价)最[高低多少]", text)
    return f"按{group}统计{key}，{''.join(added)}{cleaned}" + (rank[0] if rank else "")


def prepare_lodging(snap, text, operation):
    """只使用明确夜数，出差天数不等于住宿夜数。"""
    if operation != "message":
        if snap.get("inquiry") and operation == "preview":
            raise Clarify("当前只查询住宿标准。请直接说明新的出差天数和实际住宿夜数。", kind="nights")
        return
    if re.search("帮我申请|出差申请|差旅申请|申请出差|办理出差|生成申请|起草申请", text):
        snap.pop("inquiry", None)
    elif re.search(STAY, text) and re.search("查|多少|算|限额|上限|标准", text):
        snap["inquiry"] = True
    if re.search(STAY, text) and re.search("算|一共|总共|最高|合计|总额|能报|总上限", text):
        snap["lodging"] = True
    counts = re.findall(
        r"(?<![\d.\-])([0-9]{1,4}|[零一二两三四五六七八九十]+)\s*[晚夜]", normalize("NFKC", text)
    )
    if counts:
        if len(counts) != 1 or re.search(
            r"不是|不要|增加|减少|多住|少住|如果|假如|试算|或者?|还是|[0-9一二两三四五六七八九十]\s*[-至到~]",
            text,
        ):
            raise Clarify("请单独说明确定的住宿夜数，例如“住 2 晚”。", kind="nights")
        n = int(counts[0]) if counts[0].isdigit() else chinese_number(counts[0])
        if not n:
            raise Clarify("请确认实际住宿夜数。", kind="nights")
        snap.update(nights=n, night_turn=snap["turn"], lodging=True)


def prepare(text, previous, operation, use_model, content, preferences):
    if SENSITIVE.search(text):
        raise HTTPException(422, "请去除凭据后再发送。")
    snap = (
        deepcopy(previous["snapshot"])
        if previous
        else {
            "turn": 0,
            "route": "",
            "fields": {},
            "origins": {},
            "trial": None,
            "changes": {},
            "missing": [],
            "labels": {},
        }
    )
    if previous and previous["state"] in ("done", "cancelled", "submitting", "running"):
        raise HTTPException(409, "任务正在执行或已结束。请先查看最新状态。")
    if operation == "resume":
        if not previous or previous["state"] not in ("paused", "interrupted", "failed"):
            raise HTTPException(409, "此任务不需要恢复。")
        if text:
            raise HTTPException(422, "继续执行时请勿同时更改条件。")
    elif not text and operation not in ("apply", "discard"):
        raise HTTPException(422, "请描述要处理的任务。")
    if not previous and operation in ("apply", "discard"):
        raise HTTPException(409, "请先选择需要处理的任务。")
    if operation in ("apply", "discard") and text:
        raise HTTPException(422, "确认或放弃试算时请勿夹带其他指令。")
    if not previous and re.fullmatch(
        r"(?:预算|改成|改为|调到|换成|就按|金额|如果|降到|按|一共|是|只看|\s)*[\d,.]+\s*(?:元|天|块)?[呢吗吧？?。 ]*",
        normal(text),
    ):
        raise HTTPException(409, "这句话需要一个明确的任务。请先从任务记录选择要继续的申请。")
    reading = interpret(text, snap["route"], attached=content is not None, operation=operation)
    route, text = reading.route, reading.text
    if previous and route == "服务咨询":
        old_area = domain(route, snap["goal"])
        area = domain(route, text)
        if area not in ("服务咨询", old_area) and old_area != "服务咨询":
            raise Clarify(
                f"当前咨询属于{old_area}。要另开{area}咨询吗？",
                [(f"另开{area}咨询", text)],
                kind="switch",
                new=True,
                status=409,
            )
    if route == "经营分析":
        data = content if content is not None else SAMPLE.read_bytes()
        digest = sha256(data).hexdigest()
        if previous and (snap.get("dataset") != digest or snap.get("custom") != (content is not None)):
            raise HTTPException(409, "请重新选择本次分析使用的同一份 CSV。更换订单表需要新建任务。")
        snap.update(dataset=digest, custom=content is not None)
    elif content is not None:
        raise HTTPException(422, "CSV 仅可用于经营分析。")
    if operation != "resume":
        snap.pop("plan", None)
    snap["route"] = route
    snap["use_model"] = use_model
    snap["preferences"] = preferences.active(
        "length", *(["order"] if route in SCENARIOS else ["analysis"] if route == "经营分析" else [])
    )
    if operation == "resume":
        if snap.get("intent"):
            snap["intent"]["dialogue"] = "恢复执行"
            snap["intent"]["basis"] = "沿用上次执行的任务和条件"
        return snap, operation
    snap["overrides"] = {}
    for key, options in SIGNALS.items():
        for value, pattern in options.items():
            if re.search(pattern, text) and not re.search("不用|不要|别", text):
                snap["overrides"][key] = value
    snap["turn"] += 1
    if route in SCENARIOS:
        if operation == "message":
            operation, text = trial_action(snap, text)
        if route == "差旅申请":
            if operation == "preview" and re.search("[晚夜]", text):
                raise Clarify("请先确认实际住宿夜数，再单独试算出差天数。", kind="nights")
            prepare_lodging(snap, text, operation)
        # 同一条原话有明确原值和假设值，先校验基准方案，再隔离试算字段。
        split = re.split(r"(?=如果|假如|要是|假设)", text, maxsplit=1)
        if not previous and operation == "preview" and len(split) == 2 and split[0]:
            initial, _ = read_fields(SCENARIOS[route], split[0], False)
            key = "days" if route == "差旅申请" else "amount"
            if key in initial:
                prepare_guide(snap, split[0], None, "message")
                if not snap["missing"]:
                    try:
                        snap["base_summary"] = generate_guide(
                            GuideInput(scenario=SCENARIOS[route].id, values=snap["fields"])
                        ).summary
                    except (ValueError, PolicyUnavailable) as exc:
                        raise HTTPException(422, "无法核实原方案的条件与制度，请单独补充原方案。") from exc
                text = split[1]
        prepare_guide(snap, text, previous, operation)
    elif operation != "message":
        raise HTTPException(422, "试算仅适用于办事申请。")
    elif route == "经营分析":
        snap["goal"] = analysis_goal(snap, text, content)
    else:
        notes = snap.get("notes", [])
        if previous:
            notes = (notes + [text])[-3:]
        snap["notes"] = notes
        snap["goal"] = (
            "。补充：".join([previous["snapshot"]["goal"].split("。补充：")[0], *notes]) if previous else text
        )
    snap["intent"] = reading.describe(operation, snap)
    if snap.get("inquiry"):
        snap["intent"]["action"] = "查询住宿标准"
        snap["intent"]["secondary"] = ["住宿费测算"] if snap.get("lodging") else []
    return snap, operation
