"""本机证据驱动的追加核查。分组值可在本机回放，二次规划只接收类别。"""

from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal

from .analytics import AnalysisError
from .planning import CHECKS, NO_CHECKS, REGISTRY, PlanError

DIMENSION_KEYS = {"区域": "region", "部门": "department", "月份": "date"}


def bucket(row, dimension):
    key = DIMENSION_KEYS[dimension]
    return row[key][:7] if key == "date" else row[key]


def margin_peers(source):
    """按销售额给其余订单加权。剔除当前组以免大组掩盖自身偏差，整张表只扫一次。"""
    values = defaultdict(lambda: [Decimal(0), Decimal(0)])
    sales = profit = Decimal(0)
    for row in source["rows"]:
        group = values[bucket(row, source["group_by"])]
        revenue, earned = Decimal(str(row["sales"])), Decimal(str(row["profit"]))
        group[0] += revenue
        group[1] += earned
        sales += revenue
        profit += earned
    return {
        label: ((profit - gain) * 100 / (sales - value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        for label, (value, gain) in values.items()
        if sales > value
    }


def observe(source, threshold):
    """只比较口径可用的分组。毛利率按界面可复核的两位小数比较，金额亏损用零作基准。"""
    groups, metric = source["groups"], source["metric"]
    if len(groups) < 2 or source["group_by"] not in DIMENSION_KEYS or metric not in ("毛利率", "毛利"):
        return None
    margin = metric == "毛利率"
    references = margin_peers(source) if margin else {}
    eligible = []
    for group in groups:
        baseline = references.get(group["label"], Decimal(0))
        delta = baseline - Decimal(str(group["value"]))
        if margin and group["label"] not in references:
            continue
        eligible.append({**group, "baseline": float(baseline), "gap": float(delta)})
    if not eligible:
        return None
    eligible.sort(key=lambda g: -g["gap"])
    flagged = [g for g in eligible if (g["gap"] >= threshold if margin else g["gap"] > 0)]
    first = eligible[0]
    if margin:
        summary = (
            f"{first['label']}毛利率 {first['value']:g}%，其余订单加权毛利率 {first['baseline']:g}%，"
            f"相差 {first['gap']:g} 个百分点，{'达到' if flagged else '未达到'} {threshold:g} 个百分点的核查线。"
        )
    else:
        summary = f"{first['label']}毛利为 {first['value']:,.2f} 元。" if flagged else "各组毛利均非负。"
    if flagged:
        if len(flagged) > 1:
            summary += f"共 {len(flagged)} 组达到核查条件。"
        if len(flagged) > 5:
            summary += "仅选差距最大的 5 组。"
        if any(min(g["count"], source["count"] - g["count"]) < 2 for g in flagged[:5]):
            summary += "有单笔样本，请谨慎解读。"
    return {
        "kind": "margin_gap" if margin else "negative_profit",
        "metric_name": metric,
        "dimension": source["group_by"],
        "threshold": threshold if margin else 0,
        "summary": summary,
        "flag_count": len(flagged),
        "candidates": flagged[:5],
        "focus": first,
        "high": False,
        "baseline": first["baseline"],
    }


def conclusion(observation, checks):
    """以本次选定的差异组为准，不在核查后重新挑选范围，也不把相关性当作因果关系。"""
    count = sum(g["count"] for g in observation["candidates"])
    if not checks or not count or any(c["data"]["count"] != count for c in checks):
        raise AnalysisError("补充核查与原分组的订单范围不符，请重新分析。")
    return {
        "tool": "核对分组、样本数和核查结果",
        "summary": observation["summary"] + f"已核对 {count} 笔订单。差异仅作线索，不能据此认定原因。",
        "data": {**observation, "verified_count": count},
    }


def trigger_signal(graph, goal, node, results):
    """检查点重放不能再次发起同一轮扩图。显式排查仍沿用原来的全体基准。"""
    if NO_CHECKS.search(goal):
        return None
    existing = {n.agent for n in graph.nodes}
    output = results[node.id]
    if node.metric and graph.observation_node is None:
        signal = output.get("observation")
        if signal and signal["flag_count"]:
            return signal
    if node.agent == "risk" and not CHECKS.intersection(existing):
        risk = output["data"]
        if risk["flag_count"]:
            return {
                "kind": "group_difference",
                "metric_name": risk["metric_name"],
                "summary": f"{risk['metric_name']}有 {risk['flag_count']} 组偏离基准。",
            }
    if node.agent == "order_check" and "cost_check" not in existing and output["data"]["losses"]:
        return {
            "kind": "loss_orders",
            "metric_name": "毛利",
            "summary": f"在差异组中发现 {output['data']['losses']} 笔亏损订单。",
        }
    return None


OPTIONS = {
    "成本核对": ("cost_check",),
    "订单核对": ("order_check",),
    "同时核对": ("cost_check", "order_check"),
}


async def expand(graph, decision, signal, trigger):
    """先排除无权限或超额的补丁，再交给模型选择。没有可行解时不发模型请求。"""
    feasible = {}
    current = {n.id for n in graph.nodes}
    for label, roles in OPTIONS.items():
        try:
            candidate = graph.preview(roles, trigger)
        except PlanError:
            continue
        added = [n.agent for n in candidate if n.id not in current]
        feasible[label] = (roles, added)
    if not feasible:
        decision.engine = "本机规则"
        return "已达到节点、深度或重规划上限，保留差异提示，未追加核查。", "limited"
    metric = signal["metric_name"]
    hint = "成本核对" if metric in ("成本", "毛利", "毛利率") else "订单核对"
    fallback = next(k for k in ("同时核对", hint, *feasible) if k in feasible)
    context = {
        "loss_orders": "核对差异组时发现亏损订单。",
        "margin_gap": "分组毛利率低于其余订单加权毛利率，已达到核查线。成本与订单可并行核对。",
        "negative_profit": "分组毛利为负。可在同一批订单内核实成本与亏损分布。",
        "group_difference": "出现分组差异，指标为" + metric + "。",
    }
    action = await decision.choose(
        "你是二次规划员。根据本机已验证的信号选择必要核查。只允许原范围的只读操作。"
        "毛利率明显偏低或分组亏损时，若额度充足优先同时核对成本和订单，不推断原因。",
        context[signal["kind"]],
        {"追加": [*feasible, "不追加"]},
        {"追加": fallback},
    )
    choice = action["追加"]
    if choice == "不追加":
        return "规划器保留原计划，未追加核查。", "declined"
    roles, added = feasible[choice]
    reason = signal["summary"] + "增加" + "、".join(REGISTRY[k][0] for k in added) + "。"
    graph.extend(roles, reason, trigger, engine=decision.engine, signal=signal)
    return reason, "expanded"
