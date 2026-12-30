"""录制动态编排示例。只发送模拟目标，调用次数受本轮节点与重规划上限约束。"""

import argparse
import asyncio
import json

from knowledge_qa.business.agents import collaborate
from knowledge_qa.business.evaluation import GOAL as YEAR
from knowledge_qa.business.evaluation import MAY
from knowledge_qa.core.settings import ROOT, Settings

GOAL = "按区域对比销售额和毛利率，排查异常并生成报告。"
SCENARIOS = {
    "report": (GOAL, "agent-demo.json", "human"),
    "may": (MAY, "agent-observation.json", "answer"),
    "year": (YEAR, "agent-year.json", "answer"),
}


def save(events, path=ROOT / "frontend/agent-demo.json", *, scenario="report"):
    """仅保存完整、符合示例条件的模拟记录。重录失败时继续使用随项目提供的回放。"""
    goal, _, last = SCENARIOS[scenario]
    plans = [e["graph"] for e in events if "graph" in e]
    found = {e["node"] for e in events if e["state"] == "done"}
    if (
        not plans
        or events[0].get("input") != goal
        or events[-1]["node"] != last
        or plans[0]["source"] != "DeepSeek"
        or any(e.get("notice") for e in events)
        or (scenario != "report" and plans[0]["count"] != 2)
        or (scenario == "year" and (len(plans) != 1 or not any(e.get("observation") for e in events)))
        or (scenario != "year" and (len(plans) < 2 or not plans[-1]["changes"]))
        or (scenario == "may" and not {"cost_check", "order_check", "risk"} <= found)
        or (scenario == "report" and "report" not in found)
    ):
        raise SystemExit("本轮未产生符合示例的完整 DeepSeek 轨迹，保留原有录制。")
    for event in events:
        if data := event.get("data"):
            if "metric" in data and not data.get("sample"):
                raise SystemExit("仅允许录制内置模拟订单。")
            data.pop("rows", None)
    payload = json.dumps(events, ensure_ascii=False, indent=2) + "\n"
    path.write_text(payload, encoding="utf-8")
    usage = events[-1]["usage"]
    print(
        f"已录制 {plans[0]['count']} → {plans[-1]['count']} 个智能体，"
        f"{usage['calls']} 次模型调用，{events[-1]['elapsed']} ms，{usage['tokens']} tokens。"
    )


async def record(scenario="report"):
    settings = Settings()
    if not settings.deepseek_api_key.get_secret_value():
        raise SystemExit("未配置 DeepSeek，保留原有录制。")
    goal, filename, _ = SCENARIOS[scenario]
    events = [event async for event in collaborate(settings, goal, use_model=True)]
    save(events, ROOT / "frontend" / filename, scenario=scenario)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--call-deepseek", action="store_true", required=True, help="同意发送模拟任务并调用 API"
    )
    parser.add_argument(
        "--scenario", choices=SCENARIOS, default="report", help="录制报告、5 月追查或全年对照"
    )
    asyncio.run(record(parser.parse_args().scenario))
