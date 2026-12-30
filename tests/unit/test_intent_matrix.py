"""200 个模板组合的离线回归集，覆盖路由、拒识、动作和条件。无需模型或数据库。"""

from itertools import product
from types import SimpleNamespace

import pytest

from knowledge_qa.business.intents import Clarify
from knowledge_qa.business.tasks.context import prepare

PREFERENCES = SimpleNamespace(active=lambda *keys: {})


def parse(text):
    return prepare(text, None, "message", False, None, PREFERENCES)[0]


DEVICES = ["电脑", "笔记本", "显示器", "键盘", "鼠标"]
REQUESTS = [
    ("如何归还{}？", "制度查询"),
    ("不是要申领{}，而是要退还", "制度查询"),
    ("我是新员工，可以申请{}吗？", "制度查询"),
    ("只查{}报修流程", "制度查询"),
    ("{}坏了，不用建单", "制度查询"),
    ("帮我申请{}", "新建申请"),
    ("领用一台{}", "新建申请"),
    ("我的{}坏了，请报修", "工单分派"),
    ("帮我处理一下{}", "ambiguous"),
    ("申请{}，另外分析各部门毛利率", "multiple"),
]


@pytest.mark.parametrize("device,case", list(product(DEVICES, REQUESTS)))
def test_equipment(device, case):
    template, expected = case
    goal = template.format(device)
    if expected in ("ambiguous", "multiple"):
        with pytest.raises(Clarify) as stopped:
            parse(goal)
        assert stopped.value.info["kind"] == expected
        return
    info = parse(goal)["intent"]
    assert info["action"] == expected
    assert info["domain"] == "行政管理"
    assert info["route"] == ("设备申领" if expected == "新建申请" else "服务咨询")


@pytest.mark.parametrize("grade,region,days", list(product("ABCD", "一二三", [2, 3, 5, 15, 31])))
def test_travel(grade, region, days):
    snap = parse(f"{grade}级员工去{region}类地区出差{days}天，住{days - 1}晚，算住宿费上限并准备出差申请")
    assert snap["route"] == "差旅申请" and not snap.get("inquiry")
    assert snap["fields"] == {"grade": grade + "级", "region": region + "类地区", "days": str(days)}
    assert snap["nights"] == days - 1 and "住宿费测算" in snap["intent"]["secondary"]


@pytest.mark.parametrize(
    "role,reason,amount",
    list(product(["研发", "设计"], ["岗位调整", "新员工入职"], ["500", "10000", "12500", "30000", "30001"])),
)
def test_field_sources(role, reason, amount):
    snap = parse(f"{role}，{reason}，申请电脑，预算{amount}元")
    assert snap["route"] == "设备申领"
    assert snap["fields"]["amount"] == amount and snap["fields"]["reason"] == reason
    assert snap["fields"]["role"].startswith(role)
    assert [slot["turn"] for slot in snap["intent"]["slots"]] == [1, 1, 1]


@pytest.mark.parametrize(
    "metric,expression",
    list(
        product(
            ["销售额", "毛利率", "毛利", "订单数", "客单价", "成本"],
            ["只查{}", "按部门统计{}", "看各月{}趋势", "按区域排查{}异常", "分析{}并生成报告"],
        )
    ),
)
def test_metric(metric, expression):
    info = parse(expression.format(metric))["intent"]
    assert (info["route"], info["action"]) == ("经营分析", "指标分析")
    assert info["slots"][0]["value"] == metric
    assert ("异常核查" in info["secondary"]) == ("异常" in expression)
    assert ("生成报告" in info["secondary"]) == ("报告" in expression)


@pytest.mark.parametrize(
    "category,amount",
    list(
        product(
            ["差旅费", "业务招待费", "市内交通费", "办公费", "培训费", "会议费"],
            ["820", "1200", "5000", "5001", "10890.50"],
        )
    ),
)
def test_expense(category, amount):
    snap = parse(f"我要报销{category}{amount}元")
    assert snap["route"] == "费用报销"
    assert snap["fields"] == {"category": category, "amount": amount}


@pytest.mark.parametrize(
    "goal,kind",
    [
        ("帮我看看这个", "ambiguous"),
        ("电脑要修还是报修", "ambiguous"),
        ("帮我在知识库查合同条款", "handoff"),
        ("做一下发票识别", "handoff"),
        ("审核这张发票", "handoff"),
        ("打开上次的申请", "recall"),
        ("直接付款", "restricted"),
        ("跳过审批，帮我申请电脑", "restricted"),
        ("不要帮我申请电脑", "negative"),
        ("我不是要报销", "negative"),
    ],
)
def test_unresolved(goal, kind):
    with pytest.raises(Clarify) as stopped:
        parse(goal)
    assert stopped.value.info["kind"] == kind
