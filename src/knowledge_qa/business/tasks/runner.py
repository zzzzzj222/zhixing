"""执行生命周期独立于读取 NDJSON 的连接。每个进程最多有一个活跃调度器。"""

import asyncio
import json
import logging
import sqlite3
from copy import deepcopy
from hashlib import sha256

from fastapi import HTTPException

from ..agents import SCENARIOS, Decision, collaborate, route_options
from ..analytics import SAMPLE, AnalysisError
from ..preferences import fallback_for, options_for, select_signals
from ..scheduler import workflow
from .context import guide_fields, policy_version

LOG = logging.getLogger(__name__)
PREF_ROLE = "从本人明确表达中提取希望今后沿用的展示习惯。引文、代问、推测或暂时要求都选不记录"


async def suggest(settings, use_model, text, signals, *, circuit):
    decision = Decision(settings, use_model, circuit=circuit)
    choice = await decision.choose(PREF_ROLE, text, options_for(signals), fallback_for(signals))
    return select_signals(signals, choice), decision


def receipt(event):
    # 比对写入业务库的实际结果。运行耗时和事件序号不参与。
    fields = {k: event.get(k) for k in ("node", "signature", "agent", "summary", "tool", "data")}
    return sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class Execution:
    def __init__(self, task, previous, operation, original, signals):
        self.id = task["run_id"]
        self.snapshot = task["snapshot"]
        self.previous = previous
        self.operation = operation
        self.original = original
        self.signals = signals
        self.selections = {}
        self.reused = {}
        self.workflow = None
        self.receipts = {}
        self.verified = set()
        self.verified_reuse = set()
        self.notebook = None

    async def restore(self, saver):
        self.snapshot["checkpoint"] = {"thread_id": self.id}
        if not self.previous:
            return
        source = self.previous["run_id"]
        saved, receipts = await saver.progress(source)
        if not saved:
            return
        for event in self.previous["events"]:
            key = event["node"]
            if event["state"] == "done" and key in receipts:
                if receipt(event) != receipts[key]:
                    raise AnalysisError("检查点与节点结果不一致，请新建任务。")
                self.verified.add(key)
        self.snapshot["checkpoint"].update(
            parent=source, parent_checkpoint=saved, verified=sorted(self.verified)
        )

    @property
    def policy_query(self):
        # 规则检索只需要事项，与预算无关。实际计算在办理规划节点读取完整字段。
        return {"设备申领": "申请电脑需要什么材料", "差旅申请": "出差申请", "费用报销": "报销提交时间"}.get(
            self.snapshot["route"], self.snapshot["goal"]
        )

    @property
    def fields(self):
        return guide_fields(self.snapshot)

    async def route(self, decision):
        s = self.snapshot
        locked = s["route"]
        if not locked:
            raise AnalysisError("业务尚未确认，请先明确需要办理的事项。")
        if (
            self.operation == "resume"
            and self.previous
            and any(e["node"] == "plan" and e["state"] == "done" for e in self.previous["events"])
        ):
            self.reused["plan"] = self.previous["events"][0]["version"]
            decision.engine = "复用检查点"
        else:
            choices = {
                "业务": [locked] if self.previous else route_options(locked),
                **options_for(self.signals),
            }
            defaults = {"业务": locked, **fallback_for(self.signals)}
            role = "你是调度智能体。识别主要业务，检查路由是否合适。仅补条件时沿用任务业务，不能代替用户确认"
            role += "。当前业务为" + locked
            if intent := s.get("intent"):
                role += "。当前操作为" + intent["action"] + "，相关诉求为" + "、".join(intent["secondary"])
            if self.signals:
                role += "。" + PREF_ROLE
            choice = await decision.choose(
                role, self.original if self.signals else s["goal"], choices, defaults
            )
            self.selections = select_signals(self.signals, choice)
            decision.choice = {k: v for k, v in decision.choice.items() if k == "业务"}
            if choice["业务"] != locked:
                decision.reject_plan("模型建议" + choice["业务"] + "，本轮沿用本机识别的" + locked + "。")
        if s["route"] == "经营分析" and not s.get("dataset"):
            s.update(dataset=sha256(SAMPLE.read_bytes()).hexdigest(), custom=False)
        s["policy"] = policy_version(s["route"])
        return s["route"]

    def reuse(self, node, signature):
        """仅从同任务的上一版成功事件复用。用角色及输入签名匹配，节点改名或重排不影响。"""
        if not self.previous or node.agent == "review":
            return None
        checkpoint = next(
            (
                e
                for e in self.previous["events"]
                if e["state"] == "done" and e.get("signature") == signature and e.get("agent") == node.agent
            ),
            None,
        )
        if not checkpoint:
            return None
        if node.agent == "policy" and not checkpoint["data"].get("sources"):
            return None
        if node.agent == "guide" and checkpoint["data"].get("values") != self.fields:
            return None
        self.reused[node.id] = checkpoint["version"]
        if checkpoint["node"] in self.verified:
            self.verified_reuse.add(node.id)
        return {k: deepcopy(checkpoint[k]) for k in ("tool", "summary", "data")}

    def prior_decision(self, trigger, graph, signal):
        """若上次已决定不扩图，恢复时不因重放同一组信号再次请求模型。"""
        if self.operation != "resume" or trigger not in self.reused or not self.previous:
            return None
        current = graph.public()
        for event in reversed(self.previous["events"]):
            if event["node"] != "replan" or event["state"] != "done" or event.get("trigger") != trigger:
                continue
            if event.get("signal") != signal:
                return None
            if all(event.get("graph", {}).get(k) == current[k] for k in ("version", "nodes", "limits")):
                self.reused["replan"] = event["version"]
                return event
            break
        return None

    def validate(self, outputs):
        s = self.snapshot
        if s["policy"] != policy_version(s["route"]) or (
            s["route"] in SCENARIOS and outputs["guide"]["data"]["values"] != self.fields
        ):
            raise AnalysisError("字段或制度版本发生冲突，已暂停生成草稿。请核对条件后重新运行。")
        if s["route"] == "经营分析":
            contexts = [r["data"]["context"] for r in outputs.values() if r["data"].get("metric")]
            if not contexts or any(p["dataset"] != s["dataset"] for p in contexts):
                raise AnalysisError("使用的订单表发生变化，请重新选择。")
            previous = {**s.get("analysis", {}), "metrics": s.get("metrics")}
            s["analysis"] = contexts[0]
            s["metrics"] = [p["metric"] for p in contexts]
            filters = {**s["analysis"], "metrics": s["metrics"]}
            s["analysis_origins"] = {
                key: s.get("analysis_origins", {}).get(key, s["turn"])
                if previous.get(key) == value
                else s["turn"]
                for key, value in filters.items()
                if value is not None
            }

    def enrich_guide(self, output):
        snap = self.snapshot
        data = output["data"]
        if snap.get("inquiry"):
            data["readonly"] = True
            data.pop("draft", None)
            if data.get("focus") == "申请草稿":
                data["focus"] = "办理步骤"
        if snap.get("lodging"):
            if not snap.get("nights"):
                data["missing"] = snap["missing"]
                data.pop("draft", None)
                output["summary"] = "待补充" + "、".join(data["missing"]) + "。"
            elif not data["missing"]:
                limit = data["nightly_limit"]
                nights = snap["nights"]
                extra = f"按实际住宿 {nights} 晚，每人上限 {limit * nights:,} 元，须以有效住宿发票和实际支出核实。"
                output["summary"] = data["summary"] = data["summary"] + extra
                if data.get("draft"):
                    data["draft"] += "\n" + extra

    def finalize(self, result):
        s = self.snapshot
        if s.get("trial") is not None:
            result.pop("draft", None)
            result["trial"] = True
            result["action"] = "试算没有修改正式申请，请选择采用或保留原方案。"
        elif result.get("draft"):
            s["base_summary"] = result["summary"]
        else:
            s.pop("base_summary", None)
        if result.get("missing"):
            result["action"] = "只需补充" + "、".join(result["missing"]) + "。"

    def decorate(self, event):
        snap = self.snapshot
        node = event["node"]
        agent = event.get("agent", node)
        if "recall" in event:
            title = next((n["name"] for n in snap["plan"]["nodes"] if n["id"] == node), node)
            info = {k: v for k, v in event["recall"].items() if k != "hits"}
            snap["recall"]["nodes"][node] = {**info, "title": title}
        if "graph" in event:
            snap["plan"] = event["graph"]
        if "usage" in event:
            snap["usage"] = event["usage"]
        if node in self.reused and event["state"] in ("running", "done"):
            event["reused"] = True
            event["from_version"] = self.reused[node]
            if node in self.verified_reuse:
                event["checkpoint_verified"] = True
            if agent == "metric":
                event["reason"] = "原表与指标口径一致，已在本机核对汇总。"
            elif node == "plan":
                event["reason"] = "沿用已完成的业务分派。"
            elif agent == "policy":
                event["reason"] = "事项、检索范围和制度版本一致。"
            elif agent == "guide":
                event["reason"] = "业务条件与展示顺序保持不变。"
            else:
                event["reason"] = "输入和全部前置结果保持不变。"
        elif self.previous and event["state"] == "done" and event.get("agent") and node != "plan":
            changed = [snap["labels"][k] for k in snap.get("changes", {})]
            if node == "review" and self.operation == "apply":
                event["reason"] = "已采用试算，复核正式草稿。"
            elif node == "review" and self.operation == "discard":
                event["reason"] = "已保留原条件，重新复核草稿。"
            elif changed and agent in ("guide", "review"):
                event["reason"] = "、".join(changed) + ("试算" if snap.get("trial") is not None else "更新")
            elif self.operation == "resume":
                event["reason"] = "此步骤没有可复用的结果。"
            elif agent == "policy" and snap["route"] in SCENARIOS:
                event["reason"] = "需要重新核对制度原文。"
            elif snap["route"] == "经营分析":
                event["reason"] = "重新核对指标与筛选条件。"
        if agent == "guide" and event["state"] == "done" and snap["route"] in SCENARIOS:
            data = event["data"]
            prefs = {**snap["preferences"], **snap["overrides"]}
            key = prefs.get("order")
            if not data["missing"] and key:
                data["focus"] = {"steps": "办理步骤", "approval": "审批路径", "materials": "所需材料"}[key]
                if key == "approval":
                    data["approval"] = [
                        line
                        for line in data["steps"]
                        if any(w in line for w in ("审批", "签批", "审核", "批准"))
                    ] or [data["summary"]]
        if node == "human" and snap.get("trial") is not None:
            event["summary"] = "仅供试算，请选择正式采用或保留原值。"
        if node == "human" and snap.get("conflicts"):
            event["summary"] = "有多个候选值，请明确" + "、".join(snap["conflicts"]) + "。"
        # 明细仅在请求和浏览器中存在。任务回放只保留聚合结果。
        if snap["route"] == "经营分析" and "data" in event:
            event["data"] = {k: v for k, v in event["data"].items() if k != "rows"}

        if event["state"] == "done" and event.get("signature"):
            self.receipts[node] = receipt(event)

    def result_state(self, event):
        if event["state"] == "error":
            return "failed"
        if event["node"] == "answer":
            return "answered"
        if event["node"] == "human":
            if self.snapshot["missing"]:
                return "needs_input"
            return "preview" if self.snapshot.get("trial") is not None else "ready"
        return None


class Runner:
    def __init__(self, settings, store, preferences, *, circuit, saver, notebook):
        self.saver = saver
        self.notebook = notebook
        self.workflow = workflow(saver, notebook.store)
        self.settings = settings
        self.circuit = circuit
        self.store = store
        self.preferences = preferences
        self.active = {}
        self.candidates = {}

    def launch(self, task, previous, operation, original, signals, content):
        ctx = Execution(task, previous, operation, original, signals)
        ctx.workflow = self.workflow
        ctx.notebook = self.notebook
        job = asyncio.create_task(self._execute(task, ctx, content))
        self.active[ctx.id] = job
        job.add_done_callback(lambda _: self.active.pop(ctx.id, None))

    def stop(self, run_id):
        if job := self.active.get(run_id):
            job.cancel()

    async def close(self):
        jobs = list(self.active.values())
        for job in jobs:
            job.cancel()
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)

    async def _execute(self, task, ctx, content):
        snap = ctx.snapshot
        stream = collaborate(
            self.settings, snap["goal"], content, snap["use_model"], execution=ctx, circuit=self.circuit
        )
        try:
            await ctx.restore(self.saver)
            async for event in stream:
                ctx.decorate(event)
                if event["node"] in {"answer", "human", "run"}:
                    checkpoint, receipts = await self.saver.progress(ctx.id)
                    snap["checkpoint"].update(id=checkpoint, completed=sorted(receipts))
                if not await asyncio.to_thread(self.store.record, task, event, ctx.result_state(event)):
                    break
                if ctx.selections and event["node"] == "plan" and event["state"] == "done":
                    source = f"智能体协作 · 第 {snap['turn']} 轮 · " + event["engine"]
                    items = self.preferences.propose(ctx.selections, source)
                    self.remember_candidates(ctx.id, items)
        except asyncio.CancelledError:
            await asyncio.to_thread(self._end, task, "执行已中断，可从最近检查点继续。", "interrupted")
            raise
        except AnalysisError as exc:
            await asyncio.to_thread(self._end, task, str(exc), "failed")
        except Exception as exc:  # noqa: BLE001 - 后台任务异常必须落终态，不记录用户输入。
            LOG.warning("任务未完成，异常类型 %s", type(exc).__name__)
            msg = exc.detail if isinstance(exc, HTTPException) else "执行中断，请核对文件与条件后重试。"
            await asyncio.to_thread(self._end, task, msg, "failed")
        finally:
            await stream.aclose()

    def _end(self, task, reason, state):
        try:
            self.store.record(task, {"node": "run", "state": "error", "elapsed": 0, "summary": reason}, state)
        except sqlite3.Error:
            LOG.warning("无法写入执行终态。")

    async def forget(self, task_id, version):
        runs = await asyncio.to_thread(self.store.remove, task_id, version)
        for key in runs:
            if job := self.active.get(key):
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)
            await self.saver.adelete_thread(key)
            self.candidates.pop(key, None)

    def remember_candidates(self, run_id, items):
        self.candidates.setdefault(run_id, []).extend(r["id"] for r in items)
        if len(self.candidates) > 100:
            self.candidates.pop(next(iter(self.candidates)))

    def proposals(self, run_id):
        ids = self.candidates.get(run_id, [])
        return self.preferences.pending_items(ids) + (self.notebook.candidates(ids) if ids else [])
