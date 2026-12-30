"""经营协作的只读工具。模型只见指标名、核对类别，金额、明细和自定义分组名留在本机。"""

from decimal import Decimal

from .analytics import AnalysisError
from .planning import RANK, normalized
from .signals import DIMENSION_KEYS, bucket


def compare(metrics):
    if not metrics:
        raise AnalysisError("待核对的指标为空。")
    first = metrics[0]
    if len({m["metric"] for m in metrics}) != len(metrics) or any(
        m["rows"] != first["rows"]
        or m["group_by"] != first["group_by"]
        or m["filters"] != first["filters"]
        or m["context"]["dataset"] != first["context"]["dataset"]
        for m in metrics[1:]
    ):
        raise AnalysisError("分支的指标或范围无法对照，请核对数据和筛选条件。")


def focus(goal, metrics):
    """按用户指定的指标和方向排序，金额与比率均由本机聚合得到。"""
    match = RANK.search(normalized(goal))
    target = next((v for v in metrics if match and v["metric"] == match[1]), metrics[0])
    if target["group_by"] == "合计":
        return target, target["summary"]
    low = bool(
        match and match[0][-1] in "低少" or not match and any(t in goal for t in ("最低", "最少", "最小"))
    )
    extreme = (min if low else max)(g["value"] for g in target["groups"])
    labels = [g["label"] for g in target["groups"] if g["value"] == extreme]
    names = "、".join(labels[:5]) + ("等" if len(labels) > 5 else "")
    value = f"{extreme:,.2f}".removesuffix(".00")
    return target, f"{names}的{target['metric']}最{'低' if low else '高'}，为 {value} {target['unit']}。"


def diagnose(metrics):
    compare(metrics)
    target = next((m for m in metrics if m["metric"] == "毛利率"), metrics[0])
    groups = target["groups"]
    # 比率与客单价使用全体订单的加权口径。总量类用组均值，并提示差异不等于异常原因。
    baseline = (
        target["total"]
        if target["metric"] in ("毛利率", "客单价")
        else round(target["total"] / len(groups), 2)
    )
    high = target["metric"] == "成本"
    flagged = [g for g in groups if (g["value"] > baseline if high else g["value"] < baseline)]
    flagged.sort(key=lambda g: g["value"], reverse=high)
    desc = ("总体" if target["metric"] in ("毛利率", "客单价") else "组均") + target["metric"]
    summary = f"{desc} {baseline:,}{target['unit']}，{len(flagged)} 组{'高于' if high else '低于'}基准。"
    if flagged:
        summary += f"优先核对{flagged[0]['label']}（{flagged[0]['value']:,}{target['unit']}）。差异仅作线索。"
    return {
        "tool": "分组与基准对照",
        "summary": summary,
        "data": {
            "baseline": baseline,
            "metric_name": target["metric"],
            "flag_count": len(flagged),
            "high": high,
            "dimension": target["group_by"],
            "candidates": flagged[:5],
        },
    }


def verify_scope(agent, source, risk):
    """限定在同一筛选范围与出现差异的分组，仅输出统计值。"""
    if risk["dimension"] not in DIMENSION_KEYS or risk["dimension"] != source["group_by"]:
        raise AnalysisError("缺少可核对的分组。")
    labels = {g["label"] for g in risk["candidates"]}
    rows = [r for r in source["rows"] if bucket(r, risk["dimension"]) in labels]
    if not rows or len(rows) != sum(g["count"] for g in risk["candidates"]):
        raise AnalysisError("核查范围已变化，请重新核对订单。")
    if agent == "cost_check":
        sales = sum(Decimal(str(r["sales"])) for r in rows)
        cost = sum(Decimal(str(r["cost"])) for r in rows)
        summary = (
            f"复算 {len(rows)} 笔，收入 {sales:,.2f} 元，成本 {cost:,.2f} 元，毛利 {sales - cost:,.2f} 元。"
        )
        data = {"sales": float(sales), "cost": float(cost), "profit": float(sales - cost)}
    else:
        losses = sum(r["profit"] < 0 for r in rows)
        zeros = sum(r["sales"] == 0 for r in rows)
        summary = f"核对 {len(rows)} 笔，其中亏损 {losses} 笔，零销售额 {zeros} 笔。"
        data = {"losses": losses, "zero_sales": zeros}
    return {
        "tool": f"差异最大的 {len(labels)} 组 · 本机复算",
        "summary": summary,
        "data": {**data, "count": len(rows)},
    }


def report(metrics, findings, flagged):
    compare(metrics)
    root = metrics[0]
    lines = [
        f"按{root['group_by']}统计，共 {root['count']} 笔订单。"
        + ("、".join(root["filters"]) or "未另加筛选。")
    ]
    lines.extend(m["summary"] for m in metrics)
    lines.extend(findings)
    if flagged:
        lines.append("建议回查差异组的原始订单和成本记录，核实业务背景后再下结论。")
    return {
        "tool": "本机汇总 · 已校验指标",
        "summary": f"已整理 {len(metrics)} 项指标和 {len(findings)} 项核查结果。",
        "data": {"lines": lines},
    }


def analysis_review(goal, metrics, findings):
    compare(metrics)
    target, key = focus(goal, metrics)
    headline = findings[0] if findings and not RANK.search(normalized(goal)) else key
    summary = f"已核对 {target['count']} 笔订单。{headline}"
    detail = "\n".join([key, *(m["summary"] for m in metrics), *target["filters"], *findings])
    choices = ["核对订单明细与成本归集", "核对区域和部门口径", "核对统计时间范围"]
    return summary, f"{target['group_by']}{target['metric']}核查", detail, choices
