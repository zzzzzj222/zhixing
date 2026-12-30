"""独立核对触发口径、候选范围和可重放的图约束。"""

from copy import deepcopy

import pytest

from knowledge_qa.business.analytics import AnalysisError, SharedOrders
from knowledge_qa.business.insights import verify_scope
from knowledge_qa.business.planning import (
    Budget,
    Limits,
    Node,
    Plan,
    PlanError,
    restore_plan,
)
from knowledge_qa.business.signals import conclusion, observe
from knowledge_qa.core.settings import Settings

GOAL = "分析一下各区域毛利率"


def test_agent_token_budget_leaves_room_for_replanning_and_respects_override(monkeypatch):
    monkeypatch.delenv("AGENT_TOKEN_BUDGET", raising=False)
    limits = Limits.read(Settings(_env_file=None))
    assert limits.tokens == Limits().tokens == 32_000
    budget = Budget(limits, spent=16_000)
    assert budget.reserve(1_000)
    assert budget.reserve(15_000)
    assert not budget.reserve(1)

    monkeypatch.setenv("AGENT_TOKEN_BUDGET", "16000")
    custom = Limits.read(Settings(_env_file=None))
    assert custom.tokens == 16_000
    assert not Budget(custom, spent=16_000).reserve(1)


def metric(pairs, name="毛利率"):
    rows = ["订单号,日期,部门,区域,销售额,成本"]
    rows.extend(f"V3-{i},2026-01-02,销售部,区{i},{s},{c}" for i, (s, c) in enumerate(pairs))
    return SharedOrders.read("\n".join(rows).encode(), GOAL, [name]).compute(name)


@pytest.mark.parametrize(("cost", "gap", "expected"), [("79.99", 4.99, 0), ("80", 5, 1), ("80.01", 5.01, 1)])
def test_threshold_compares_percentage_points_on_visible_precision(cost, gap, expected):
    source = metric([(100, cost), (100, 75)])
    signal = observe(source, 5)
    assert signal["flag_count"] == expected
    assert signal["focus"]["baseline"] == 25 and signal["focus"]["gap"] == gap
    assert observe(source, 6)["flag_count"] == 0
    assert "单笔" in signal["summary"] if expected else "未达到" in signal["summary"]


def test_peers_exclude_current_group_and_weight_by_sales():
    source = metric([(10000, 9200), (100, 30), (900, 720)])
    signal = observe(source, 5)
    assert source["total"] == 9.55
    assert signal["focus"] == {"label": "区0", "count": 1, "baseline": 25, "value": 8, "gap": 17}
    assert signal["flag_count"] == 1
    assert verify_scope("cost_check", source, signal)["data"] == {
        "count": 1,
        "sales": 10000,
        "cost": 9200,
        "profit": 800,
    }
    with pytest.raises(AnalysisError):
        verify_scope("order_check", source, {**signal, "dimension": "部门"})
    with pytest.raises(AnalysisError):
        conclusion(signal, [{"data": {"count": 2}}])


def test_negative_profit_caps_findings_at_five_and_proves_scope():
    source = metric([(100, 100 + x) for x in range(8)], "毛利")
    signal = observe(source, 5)
    assert signal["kind"] == "negative_profit" and signal["flag_count"] == 7
    assert [c["value"] for c in signal["candidates"]] == [-7, -6, -5, -4, -3]
    assert "5 组" in signal["summary"]
    check = verify_scope("cost_check", source, signal)
    assert check["data"]["profit"] == -25
    assert conclusion(signal, [check])["data"]["verified_count"] == 5
    assert observe(metric([(10, 10), (20, 20)], "毛利"), 5)["flag_count"] == 0
    assert observe(metric([(10, 10)]), 5) is None
    assert observe(metric([(10, 10), (20, 20)], "销售额"), 5) is None


def test_patch_is_atomic_and_restore_replays_only_authorized_additions():
    plan = Plan([Node("left", "metric", metric="毛利率")], "rules", "", Limits())
    initial = plan.public()
    for roles, trigger in [(["review"], "left"), (["order_check"] * 2, "left"), (["cost_check"], "unknown")]:
        with pytest.raises(PlanError):
            plan.extend(roles, "", trigger)
        assert plan.public() == initial
    plan.extend(["order_check"], "", "left", signal=observe(metric([(100, 120), (100, 75)]), 5))
    plan.extend(["cost_check"], "", "order_check", signal={"kind": "loss_orders"})
    saved = plan.public()
    assert restore_plan("经营分析", GOAL, Limits(), saved).public()["nodes"] == saved["nodes"]
    for edit in ["edge", "trigger", "node", "version", "added", "links", "review"]:
        altered = deepcopy(saved)
        if edit == "edge":
            altered["nodes"][-1]["depends_on"].remove("cost_check")
        elif edit == "trigger":
            altered["changes"][0]["trigger"] = "plan"
        elif edit == "node":
            altered["nodes"][1]["agent"] = "service"
        elif edit == "version":
            altered["version"] = 2
        elif edit == "added":
            altered["changes"][1]["added"].append("report")
        elif edit == "links":
            altered["changes"][0]["links"] = []
        else:
            altered["nodes"].append(Node("review", "review", ("risk",)).public())
        with pytest.raises(PlanError):
            restore_plan("经营分析", GOAL, Limits(), altered)
    with pytest.raises(PlanError):
        restore_plan("经营分析", "只看各区域毛利率", Limits(), saved)
    with pytest.raises(PlanError):
        restore_plan("经营分析", GOAL, Limits(replans=1), saved)
