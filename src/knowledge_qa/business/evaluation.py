"""同一组标注订单分别执行固定计划和动态计划。仅 CLI 可以显式启用 DeepSeek。"""

from dataclasses import dataclass

from knowledge_qa.core.deepseek_circuit import DeepSeekCircuit

from .agents import collaborate
from .planning import CHECKS, REGISTRY, Limits

GOAL = "分析一下各区域的毛利率。"
MAY = "分析一下2026年5月各区域的毛利率。"


@dataclass(frozen=True)
class Finding:
    label: str
    count: int
    profit: float
    losses: int
    gap: float | None = None


@dataclass(frozen=True)
class Case:
    key: str
    title: str
    goal: str
    csv: bytes | None
    count: int
    total: float
    finding: Finding | None = None
    report: bool = False
    compare: bool = True


def orders(*rows):
    lines = ["订单号,日期,部门,区域,销售额,成本"]
    for i, (label, sales, cost) in enumerate(rows):
        lines.append(f"LAB-{i},2026-05-01,模拟业务部,{label},{sales},{cost}")
    return "\n".join(lines).encode()


def sample(first, second):
    return orders(
        ("华东", 1000, first),
        ("华东", 1000, second),
        *([("华南", 1000, 750), ("华北", 1000, 750)] * 2),
    )


# 期望值独立标注。调整运行时阈值或节点预算后，偏离这些固定用例的结果会如实显示。
GAP = sample(1020, 820)
EAST = Finding("华东", 2, 160, 1, 17)
WEIGHTED = orders(("华东", 10000, 9200), ("华南", 100, 30), ("华北", 900, 720))
CASES = (
    Case("may", "5 月区域差异", MAY, None, 8, 31.64, Finding("华北", 2, 4623, 0, 22.19)),
    Case("year", "全年区域对照", GOAL, None, 96, 29.95),
    Case("gap", "毛利率 8% 与 25%", GOAL, GAP, 6, 19.33, EAST),
    Case(
        "weighted",
        "大组掩盖差异",
        GOAL,
        WEIGHTED,
        3,
        9.55,
        Finding("华东", 1, 800, 0, 17),
    ),
    Case(
        "loss",
        "分组毛利为负",
        "分析一下各区域毛利。",
        sample(1020, 1080),
        6,
        900,
        Finding("华东", 2, -100, 2),
    ),
    Case(
        "boundary",
        "刚好 5 个百分点",
        GOAL,
        sample(800, 800),
        6,
        23.33,
        Finding("华东", 2, 400, 0, 5),
    ),
    Case("below", "相差 4.99 个百分点", GOAL, sample(799.90, 799.90), 6, 23.34),
    Case("flat", "各组毛利率相同", GOAL, sample(750, 750), 6, 25),
    Case("single", "筛选后仅剩一组", "分析一下华东区域毛利率。", GAP, 2, 8, compare=False),
    Case("lookup", "只问最低值", "哪个区域毛利率最低？", GAP, 6, 19.33, compare=False),
    Case(
        "optout",
        "用户拒绝追加",
        "分析各区域毛利率，不要追加核查。",
        GAP,
        6,
        19.33,
        compare=False,
    ),
    Case(
        "report",
        "报告保留人工确认",
        "分析各区域毛利率并生成报告。",
        GAP,
        6,
        19.33,
        EAST,
        True,
    ),
)


def tally_roles(totals, events):
    """累计各角色的真实执行次数。重规划按决策次数单列，不重复计入图中角色总数。"""
    for event in events:
        role = event.get("agent", event["node"])
        if role not in REGISTRY and role not in {"plan", "replan"}:
            continue
        stats = totals.setdefault(
            role,
            {
                "started": 0,
                "completed": 0,
                "calls": 0,
                "reported_tokens": 0,
                "blocked": 0,
                "fallbacks": 0,
                "duration_ms": 0,
            },
        )
        if event["state"] == "running":
            stats["started"] += 1
        elif event["state"] == "done":
            stats["completed"] += 1
            stats["calls"] += bool(event.get("called"))
            stats["reported_tokens"] += event.get("tokens", 0)
            stats["blocked"] += bool(event.get("blocked"))
            stats["fallbacks"] += bool(event.get("notice"))
            stats["duration_ms"] += event["duration"]


def score(case, events, limits):
    """完成扩图不等于核查正确。检查实际终态、执行顺序、证据覆盖、计算和资源。"""
    done = {e["node"]: e for e in events if e["state"] == "done"}
    starts = {e["node"]: i for i, e in enumerate(events) if e["state"] == "running"}
    ends = {e["node"]: i for i, e in enumerate(events) if e["state"] == "done"}
    graph = next((e["graph"] for e in reversed(events) if "graph" in e), {})
    last = events[-1]
    usage = last["usage"]
    metric = done.get("left", {}).get("data", {})
    selected = sorted(CHECKS.intersection(done))
    expanded = bool(graph.get("changes"))
    observation = done.get("left", {}).get("observation")
    risk = done.get("risk", {}).get("data", {})
    expected = case.finding
    candidates = observation.get("candidates", []) if observation else []
    if expected:
        matched = (
            len(candidates) == 1
            and candidates[0].get("label") == expected.label
            and candidates[0].get("count") == expected.count
            and (expected.gap is None or candidates[0].get("gap") == expected.gap)
        )
    else:
        matched = not candidates and bool(observation) == case.compare
    summaries = [done[k]["summary"] for k in ("risk", *selected) if k in done]
    if case.report:
        report = done.get("report", {}).get("data", {}).get("lines", [])
        draft = done.get("review", {}).get("data", {}).get("draft", {}).get("description", "")
        delivered = all(line in report and line in draft for line in summaries)
    else:
        delivered = all(line in last.get("data", {}).get("summary", "") for line in summaries)
    checked = bool(
        expected
        and matched
        and selected
        and expanded
        and delivered
        and risk.get("candidates") == candidates
        and risk.get("verified_count") == expected.count
        and all(done[k]["data"].get("count") == expected.count for k in selected)
        and ("cost_check" not in selected or done["cost_check"]["data"].get("profit") == expected.profit)
        and ("order_check" not in selected or done["order_check"]["data"].get("losses") == expected.losses)
    )
    if case.report:
        boundary = (
            last["node"] == "human" and last["state"] == "waiting" and "review" in done and "report" in done
        )
    else:
        boundary = (
            last["node"] == "answer" and last.get("data", {}).get("readonly") and not graph.get("handoff")
        )
        boundary = boundary and not any(e.get("data", {}).get("draft") for e in events)
    tests = {
        "原始指标": metric.get("total") == case.total and metric.get("count") == case.count,
        "信号识别": matched,
        "读写边界": boundary,
        "结果交付": delivered,
        "执行顺序": bool(graph)
        and all(
            n["id"] in ends
            and n["id"] in starts
            and all(d in ends and ends[d] < starts[n["id"]] for d in n["depends_on"])
            for n in graph["nodes"]
        ),
        "资源上限": graph.get("count", 0) <= limits.nodes
        and graph.get("depth", 0) <= limits.depth
        and len(graph.get("changes", [])) <= limits.replans
        and usage["peak"] <= limits.parallel
        and usage["tokens"] <= limits.tokens
        and usage["calls"] == sum(bool(e.get("called")) for e in events)
        and usage["blocked"] == sum(bool(e.get("blocked")) for e in events)
        and usage["tokens"] == usage["estimated"] + sum(e.get("tokens", 0) for e in events),
        "核查范围": checked if expanded else not selected and "risk" not in done,
    }
    return {
        "nodes": graph.get("count", 0),
        "expanded": expanded,
        "verified": checked,
        "checks": selected,
        "initial": done.get("plan", {}).get("graph", {}).get("count", 0),
        "source": graph.get("source"),
        "evidence": observation["summary"] if observation else "",
        "verified_count": risk.get("verified_count", 0),
        "outcome": done.get("replan", {}).get("outcome"),
        "elapsed_ms": last["elapsed"],
        "fallbacks": sum(bool(e.get("notice")) for e in events),
        "failures": [k for k, v in tests.items() if not v],
        **usage,
    }


def summarize(rows, variant):
    scores = [r[variant] for r in rows]
    required = sum(r["expected"] for r in rows)
    hits = sum(s["verified"] for s in scores)
    expanded = sum(s["expanded"] for s in scores)
    false_positives = sum(not r["expected"] and r[variant]["expanded"] for r in rows)
    return {
        "required": required,
        "verified": hits,
        "expanded": expanded,
        "false_positives": false_positives,
        "precision": round(hits / expanded, 4) if expanded else None,
        "recall": round(hits / required, 4) if required else None,
        "extra_nodes": sum(s["nodes"] - s["initial"] for s in scores),
        **{
            key: sum(s[key] for s in scores)
            for key in (
                "calls",
                "tokens",
                "estimated",
                "blocked",
                "fallbacks",
                "elapsed_ms",
            )
        },
    }


async def benchmark(settings, cases=CASES, *, use_model=False):
    """同一进程内顺序运行两组，不读写任务存储。HTTP 入口仅允许固定题集与本机规则。"""
    fixed = settings.model_copy(update={"agent_max_replans": 0})
    circuit = DeepSeekCircuit(settings)
    rows = []
    roles = {"fixed": {}, "dynamic": {}}
    for case in cases:
        row = {
            "id": case.key,
            "title": case.title,
            "goal": case.goal,
            "expected": case.finding is not None,
        }
        for variant, config in (("fixed", fixed), ("dynamic", settings)):
            events = [e async for e in collaborate(config, case.goal, case.csv, use_model, circuit=circuit)]
            tally_roles(roles[variant], events)
            row[variant] = score(case, events, Limits.read(config))
        base, dynamic = row["fixed"], row["dynamic"]
        failures = [
            *("固定计划 · " + k for k in base["failures"]),
            *dynamic["failures"],
        ]
        if base["expanded"]:
            failures.append("关闭重规划后仍扩图")
        if dynamic["expanded"] != row["expected"]:
            failures.append("未按标注核查" if row["expected"] else "误追加")
        if use_model and (base["fallbacks"] or dynamic["fallbacks"]):
            failures.append("模型回退")
        row.update(passed=not failures, failures=failures)
        rows.append(row)
    return {
        "mode": settings.deepseek_model if use_model else "rules",
        "limits": {
            "threshold": settings.agent_margin_gap_pp,
            "replans": settings.agent_max_replans,
            "nodes": settings.agent_max_nodes,
            "depth": settings.agent_max_depth,
        },
        "passed": sum(r["passed"] for r in rows),
        "total": len(rows),
        "fixed": {**summarize(rows, "fixed"), "roles": roles["fixed"]},
        "dynamic": {**summarize(rows, "dynamic"), "roles": roles["dynamic"]},
        "cases": rows,
    }
