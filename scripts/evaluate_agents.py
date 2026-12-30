"""用隔离工作台评测动态执行图。默认仅用规则，显式 --call-deepseek 才提交模拟目标。"""

import argparse
import json
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient

from knowledge_qa.core.settings import Settings
from knowledge_qa.main import create_app


@dataclass(frozen=True)
class Case:
    id: str
    goal: str
    state: str
    roles: tuple[str, ...]
    follow: str = ""
    reuse: int = 0


CASES = [
    Case("policy", "差旅报销期限是多少天？", "answered", ("policy",)),
    Case("metric", "按区域找出毛利率最低的区域", "answered", ("metric",)),
    Case(
        "application", "研发技术类新员工入职，申领一台12500元的电脑。", "ready", ("policy", "guide", "review")
    ),
    Case("missing", "帮研发技术类的新员工申领一台电脑。", "needs_input", ("policy", "guide", "review")),
    Case("service", "电脑坏了请报修，帮我准备工单。", "ready", ("policy", "service", "review")),
    Case("increment", "各部门的销售额与毛利", "ready", ("metric",) * 3 + ("review",), "再加一个订单数", 2),
    Case(
        "report",
        "按部门对比销售额、毛利和订单数，生成简报。",
        "ready",
        ("metric",) * 3 + ("report", "review"),
    ),
    Case(
        "diagnose",
        "按区域对比销售额和毛利率，排查异常并生成报告。",
        "ready",
        ("metric",) * 2 + ("risk", "report", "review"),
    ),
    Case(
        "ceiling",
        "按区域统计销售额、毛利率、成本、订单数，排查异常并生成报告。",
        "ready",
        ("metric",) * 4 + ("risk", "report", "review"),
    ),
]


def execute(client, text, use_model, previous=None):
    body = {"goal": text, "use_model": str(use_model).lower()}
    if previous:
        body.update(task_id=previous["id"], version=previous["version"])
    job = client.post("/business/tasks", data=body).raise_for_status().json()
    url = "/business/tasks/" + job["id"]
    events = client.get(f"{url}/runs/{job['run_id']}/events").raise_for_status()
    result = client.get(url).raise_for_status().json()
    if result["events"] != [json.loads(line) for line in events.iter_lines()]:
        raise RuntimeError("持久化事件与流式结果不一致")
    return result


def evaluate(client, case, use_model):
    task = execute(client, case.goal, use_model)
    runs = [task]
    if case.follow and task["state"] == "ready":
        task = execute(client, case.follow, use_model, task)
        runs.append(task)
    events = task["events"]
    graph = task["snapshot"].get("plan", {})
    nodes = graph.get("nodes", [])
    done = {e["node"]: e for e in events if e["state"] == "done"}
    metrics = {e["data"]["metric"]: e["data"] for e in done.values() if e.get("agent") == "metric"}
    roles = [node["agent"] for node in nodes if node["agent"] not in ("cost_check", "order_check")]
    started = {e["node"]: e["seq"] for e in events if e["state"] == "running"}
    usage = [r["snapshot"].get("usage", {}) for r in runs]
    reuse = sum(bool(e.get("reused")) for e in done.values())
    checks = {
        "终态": task["state"] == case.state,
        "分工": sorted(roles) == sorted(case.roles),
        "前置依赖": all(
            n["id"] in done
            and n["id"] in started
            and all(done[d]["seq"] < started[n["id"]] for d in n["depends_on"])
            for n in nodes
            if n["id"] in done
        ),
        "执行完整": all(n["id"] in done for n in nodes),
        "读写边界": ("human" in started or any(e["node"] == "human" for e in events))
        == (case.state != "answered"),
        "检查点": reuse == case.reuse,
        "行数据": all("rows" not in e.get("data", {}) for e in events),
        "预算": all(
            u.get("peak", 0) <= client.app.state.settings.agent_max_parallel
            and u.get("tokens", 0) <= client.app.state.settings.agent_token_budget
            for u in usage
        )
        and graph.get("count", 0) <= client.app.state.settings.agent_max_nodes,
    }
    if case.id == "policy":
        checks["制度证据"] = "15个工作日" in done.get("answer", {}).get("summary", "") and bool(
            done.get("left", {}).get("data", {}).get("sources")
        )
    if case.id == "metric":
        checks["最低值"] = "华东最低" in done.get("answer", {}).get("summary", "")
    if case.id == "application":
        checks["审批路径"] = "分管领导" in done.get("review", {}).get("summary", "")
    if "销售额" in metrics:
        checks["销售额"] = metrics["销售额"]["total"] == 1357560
    if "毛利率" in metrics:
        checks["毛利率"] = metrics["毛利率"]["total"] == 29.95
    if case.id == "diagnose":
        checks["真实信号"] = done.get("risk", {}).get("data", {}).get("flag_count") == 2 and "replan" in done
    if case.id == "ceiling" and client.app.state.settings.agent_max_nodes == 8:
        checks["不超额"] = not graph.get("changes") and graph.get("count") == 8
    return {
        "case": case.id,
        "passed": all(checks.values()),
        "failures": [k for k, v in checks.items() if not v],
        "turns": len(runs),
        "state": task["state"],
        "source": graph.get("source"),
        "start_nodes": done.get("plan", {}).get("graph", {}).get("count"),
        "nodes": graph.get("count"),
        "changes": len(graph.get("changes", [])),
        "reused": reuse,
        "peak": max(u.get("peak", 0) for u in usage),
        "calls": sum(u.get("calls", 0) for u in usage),
        "tokens": sum(u.get("tokens", 0) for u in usage),
        "estimated": sum(u.get("estimated", 0) for u in usage),
        "elapsed_ms": sum(r["events"][-1].get("elapsed", 0) for r in runs),
        "fallbacks": sum(bool(e.get("notice")) for r in runs for e in r["events"]),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--call-deepseek", action="store_true", help="允许调用已配置的 DeepSeek API，按实际用量计费"
    )
    parser.add_argument("--only", choices=[c.id for c in CASES], nargs="+")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="agent-eval-") as tmp:
        path = Path(tmp)
        settings = Settings(
            conversation_db=path / "test.db",
            raw_data_dir=path / "raw",
            chroma_dir=path / "chroma",
            retrieval_mode="lexical",
        )
        if args.call_deepseek and not settings.deepseek_api_key.get_secret_value():
            raise SystemExit("未配置 DeepSeek 密钥。")
        with TestClient(create_app(settings)) as client:
            scores = [
                evaluate(client, c, args.call_deepseek) for c in CASES if not args.only or c.id in args.only
            ]
            if client.get("/business/tickets").raise_for_status().json():
                raise RuntimeError("评测中出现未经确认的工单")
        result = {
            "mode": settings.deepseek_model if args.call_deepseek else "rules",
            "passed": sum(s["passed"] for s in scores),
            "total": len(scores),
            "calls": sum(s["calls"] for s in scores),
            "tokens": sum(s["tokens"] for s in scores),
            "cases": scores,
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if result["passed"] != result["total"]:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
