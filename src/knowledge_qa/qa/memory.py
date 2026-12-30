"""仅保存用户意图与适用条件，和检索证据分开。"""

import re
from copy import deepcopy

from knowledge_qa.schemas.conversation import ContextState

FOCUS = (
    ("申请复核", r"(?:申请.{0,6})?复核|复审"),
    ("归还", r"归还|还回|返还"),
    ("借用", r"外借期限|最长.{0,3}(?:借用|外借)|借多久"),
    ("审批", r"审批|签批"),
    ("报销提交", r"提交报销|报销.{0,4}提交|报销期限"),
    ("住宿标准", r"住宿.{0,12}(?:标准|限额|上限|最多|最高)|每晚.{0,5}上限"),
    ("所需材料", r"材料|凭证|要带什么"),
)
REFERENCE = re.compile(r"同一?类(?:的)?(?:时限|期限|时间)|同一?(?:个)?(?:时限|期限)|这一项(?:呢|的)|一样的时限")
NEW = re.compile(r"^(?:另一个问题|换个(?:问题|话题)|新话题|重新开始|清空(?:条件|上下文)|不谈前面)")
BACK = re.compile(r"^(?:接着|回到|继续刚才|再聊|继续之前)(?!上一问|上个问题|前一问|上一个问题)")


def topics(text):
    return [name for name, pattern in FOCUS if re.search(pattern, text)]


def budget(turns, limit=3600):
    keep = []
    for turn in reversed(turns[-6:]):
        if len(turn.question) > limit:
            break
        keep.append(turn)
        limit -= len(turn.question)
    return list(reversed(keep))


def recall(conversation, question):
    """新话题隔离最近问题，明确返回时读取对应话题的最后一个摘要。"""
    previous = deepcopy(conversation.turns[-1].memory) if conversation.turns else {}
    archive = previous.pop("topics", [])
    last = conversation.context.model_copy(deep=True)
    recent = conversation.turns
    if NEW.match(question) or BACK.match(question) and topics(question):
        if previous and previous.get("focus"):
            archive = [item for item in archive if item["focus"] != previous["focus"]] + [previous]
        target = next(
            (item for item in reversed(archive) if any(f in topics(question) for f in item["focus"])), None
        )
        previous = deepcopy(target) if BACK.match(question) and target else {}
        last = ContextState.model_validate(previous.get("context", {}))
        recent = []
    elif previous.get("since"):
        recent = recent[-(conversation.turn_count - previous["since"] + 1) :]
    previous["topics"] = archive[-4:]
    return previous, last, budget(recent)


def resolve_reference(text, previous):
    if not REFERENCE.search(text) or topics(text):
        return text, ""
    choices = previous.get("focus", [])
    if len(choices) > 1:
        return text, "请明确要查哪项时限，" + "、".join(choices) + "？"
    if not choices:
        return text, ""
    focus = choices[0]
    unit = previous.get("unit", "")
    what = focus + "时限" + ("（按" + unit + "计）" if unit else "")
    return REFERENCE.sub(what, text), ""


def summarize(question, context, previous, turn):
    focus = topics(question)
    resolved = topics(context.question)
    if not focus:
        focus = resolved or (
            previous.get("focus", []) if REFERENCE.search(question) or context.clarification else []
        )
    unit = next(
        (x for x in ["工作日", "自然日", "小时", "元", "天"] if x in question or x in context.question), ""
    )
    prior = previous.get("focus", [])
    archive = previous.get("topics", [])
    switched = bool(focus and prior and not set(focus).intersection(prior) and not context.clarification)
    if switched:
        previous_topic = {k: v for k, v in previous.items() if k != "topics"}
        archive = [t for t in archive if t["focus"] != prior] + [previous_topic]
    summary = {
        "turn": turn,
        "focus": focus,
        "unit": unit or (previous.get("unit", "") if focus and focus == prior else ""),
        "since": turn if switched or NEW.match(question) or BACK.match(question) else previous.get("since", turn),
        "source_turn": previous.get("source_turn", turn)
        if focus and focus == prior and not topics(question)
        else turn,
        "negative": [v for v in context.conditions if re.search("不|除外|排除|未|无|没有", v)],
        "context": context.model_dump(),
        "topics": archive[-4:],
    }
    return summary
