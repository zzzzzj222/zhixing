"""用 LangGraph Functional API 执行已校验的协作和审单计划。"""

import asyncio
from contextlib import aclosing, asynccontextmanager
from functools import cache

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.config import get_stream_writer
from langgraph.constants import END
from langgraph.errors import NodeCancelledError
from langgraph.func import entrypoint, task
from langgraph.runtime import Runtime
from langsmith import tracing_context

from .analytics import AnalysisError


@asynccontextmanager
async def deadline(end, node_timeout, name):
    remaining = end - asyncio.get_running_loop().time()
    if remaining <= 0:
        raise AnalysisError("本轮协作已超时，请从最近检查点继续。")
    try:
        async with asyncio.timeout(min(remaining, node_timeout)):
            yield
    except TimeoutError as exc:
        subject = "本轮协作" if remaining <= node_timeout else name
        raise AnalysisError(f"{subject}超时，请从最近检查点继续。") from exc


def graph_snapshot(plan):
    """新执行附带编排引擎标识。只读历史和录制数据保留原样。"""
    return {**plan.public(), "runtime": "langgraph"}


class _Run:
    """一次调用的本机上下文，业务输入和结果不进入 LangGraph 的消息流。"""

    def __init__(self, plan, worker, budget, end):
        self.nodes = {n.id: n for n in plan.nodes}
        self.limits = plan.limits
        self.worker = worker
        self.budget = budget
        self.end = end
        self.slots = asyncio.Semaphore(plan.limits.parallel)
        self.active = 0
        self.failed = False
        self.pending = {}
        self.receipts = {}

    async def publish(self, node, output):
        # 只发送 ID。等消费方完成事件记录、检查点写入和可能的重规划。
        ack = asyncio.get_running_loop().create_future()
        self.pending[node.id] = (node, output, ack)
        get_stream_writer()(node.id)
        return await ack

    async def execute(self, node):
        # 等待依赖的 LangGraph 任务不占业务并发名额，单并发时也能完成汇合。
        async with self.slots:
            if self.failed:
                return []
            self.active += 1
            self.budget.peak = max(self.budget.peak, self.active)
            try:
                await self.publish(node, None)
                if self.failed:
                    return []
                async with deadline(self.end, self.limits.node_timeout, node.title):
                    output = await self.worker(node)
                return await self.publish(node, output)
            except (Exception, asyncio.CancelledError):
                # LangGraph 收到异常并取消其他任务之前，不能让排队者发起下一次请求。
                self.failed = True
                raise
            finally:
                self.active -= 1


class TaskSaver(AsyncSqliteSaver):
    """故障详情只在业务层处理，检查点保留通用错误标识。"""

    async def aput_writes(self, config, writes, task_id, task_path=""):
        safe = [(k, "failed" if k == "__error__" or isinstance(v, BaseException) else v) for k, v in writes]
        await super().aput_writes(config, safe, task_id, task_path)

    async def progress(self, thread_id):
        state = await self.aget_tuple({"configurable": {"thread_id": thread_id}})
        if not state:
            return None, {}
        completed = state.checkpoint["channel_values"].get(END, {})
        # Functional API 的未完成执行把已经返回的工作单元保存在 pending_writes。
        receipts = dict(completed.get("receipts", {})) if isinstance(completed, dict) else {}
        for _, _, result in state.pending_writes or ():
            if isinstance(result, dict) and result.get("receipt"):
                receipts[result["node"]] = result["receipt"]
        return state.checkpoint["id"], receipts


async def _execute_plan(keys: list[str], runtime: Runtime[_Run]):
    run = runtime.context

    @cache
    def invoke(key):
        # 同一轮中，每个 ID 只创建一个 LangGraph Future，供所有下游共享。
        @task(name=key)
        async def execute():
            node = run.nodes[key]
            while node.deps:
                await asyncio.gather(*(invoke(d) for d in node.deps))
                if node == run.nodes[key]:
                    break
                # 上游触发扩图时，等待新版计划中新增的直接依赖。
                node = run.nodes[key]
            added = await run.execute(node)
            return {"added": added, "node": key, "receipt": run.receipts.get(key)}

        return execute()

    async def branch(key):
        added = (await invoke(key))["added"]
        if added:
            await asyncio.gather(*(branch(k) for k in added))

    async with deadline(run.end, run.limits.timeout, "本轮协作"):
        try:
            await asyncio.gather(*(branch(k) for k in keys))
        except NodeCancelledError as exc:
            # 工具自身取消由 LangGraph 转为节点错误。外部暂停仍向上传递 CancelledError。
            raise AnalysisError("执行节点已中断，请从最近检查点继续。") from exc

    return {"receipts": dict(run.receipts)}


def workflow(checkpointer=None, store=None):
    return entrypoint(context_schema=_Run, checkpointer=checkpointer, store=store)(_execute_plan)


execute_plan = workflow()


async def schedule(plan, worker, budget, end, *, execution=None):
    """将 LangGraph 自定义事件转成已有的 (节点, 结果或 None) 事件流。"""
    run = _Run(plan, worker, budget, end)
    graph, config = execute_plan, None
    if execution and execution.workflow:
        graph = execution.workflow
        run.receipts = execution.receipts
        config = {"configurable": {"thread_id": execution.id}}
    events = graph.astream(list(run.nodes), config=config, context=run, stream_mode="custom")
    async with aclosing(events):
        while True:
            # 禁止环境变量隐式开启云端追踪。上下文不能跨 yield 泄漏到调用方。
            with tracing_context(enabled=False, parent=False):
                key = await anext(events, None)
            if key is None:
                return
            node, output, ack = run.pending.pop(key)
            yield node, output
            added = []
            if output is not None:
                added = [n.id for n in plan.nodes if n.id not in run.nodes]
                run.nodes.update((n.id, n) for n in plan.nodes)
            if not ack.done():
                ack.set_result(added)
