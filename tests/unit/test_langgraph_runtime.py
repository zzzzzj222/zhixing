"""只使用测试工具，验证 LangGraph 在扩图、并发与中断时的实际行为。"""

import asyncio
from contextlib import aclosing

import pytest
from langgraph.config import get_config
from langgraph.runtime import get_runtime
from langsmith import tracing_context
from langsmith.run_helpers import get_tracing_context

from knowledge_qa.business.analytics import AnalysisError
from knowledge_qa.business.planning import Budget, Limits, Node, Plan, validate
from knowledge_qa.business.scheduler import schedule


def make_plan(*nodes, parallel=2, depth=5):
    limits = Limits(parallel=parallel, depth=depth, node_timeout=2, timeout=4)
    return Plan(validate(nodes, limits), "test", "", limits)


def stream(plan, worker, budget=None):
    end = asyncio.get_running_loop().time() + plan.limits.timeout
    return schedule(plan, worker, budget or Budget(plan.limits), end)


def test_concurrent_invocations_isolate_langgraph_futures_and_trace_settings():
    async def check():
        barrier = asyncio.Barrier(2)
        tasks = set()

        async def run(label):
            plan = make_plan(Node("left", "policy"))

            async def worker(node):
                assert get_config()["metadata"]["langgraph_node"] == node.id
                tasks.add(get_runtime().execution_info.task_id)
                assert get_tracing_context()["enabled"] is False
                await barrier.wait()
                return label

            with tracing_context(enabled="local"):
                values = []
                async for _, value in stream(plan, worker):
                    assert get_tracing_context()["enabled"] == "local"
                    values.append(value)
                return values

        assert await asyncio.gather(run("A"), run("B")) == [[None, "A"], [None, "B"]]
        assert len(tasks) == 2

    asyncio.run(check())


@pytest.mark.parametrize("parallel", [1, 2])
def test_two_expansions_join_once_and_do_not_block_on_an_independent_sibling(parallel):
    async def check():
        plan = make_plan(
            Node("left", "metric", metric="毛利率"),
            Node("right", "metric", metric="销售额"),
            Node("report", "report", ("left", "right")),
            Node("review", "review", ("report",)),
            parallel=parallel,
            depth=6,
        )
        budget = Budget(plan.limits)
        release = asyncio.Event()
        calls = []
        committed = set()

        async def worker(node):
            assert set(node.deps) <= committed
            calls.append(node.id)
            if node.id == "right" and parallel == 2:
                await release.wait()
            if node.id == "cost_check":
                release.set()
            return node.id

        async for node, value in stream(plan, worker, budget):
            if value is None:
                continue
            if value == "left":
                plan.extend(["order_check"], "发现差异", value)
            if value == "order_check":
                plan.extend(["cost_check"], "发现亏损", value)
            committed.add(node.id)

        assert sorted(calls) == sorted(n.id for n in plan.nodes)
        assert calls[-3:] == ["risk", "report", "review"]
        assert plan.revision == 3 and budget.peak == parallel

    asyncio.run(check())


@pytest.mark.parametrize(
    ("error", "message"), [(AnalysisError("工具失败"), "工具失败"), (asyncio.CancelledError(), "节点已中断")]
)
def test_first_failure_stops_queued_work_before_another_request(error, message):
    async def check():
        plan = make_plan(Node("first", "policy"), Node("queued", "guide"), parallel=1)
        calls, events = [], []

        async def worker(node):
            calls.append(node.id)
            raise error

        with pytest.raises(AnalysisError, match=message):
            async for node, _ in stream(plan, worker):
                events.append(node.id)
        assert calls == events == ["first"]

    asyncio.run(check())


def test_closing_at_start_does_not_run_the_worker():
    async def check():
        async def worker(node):
            pytest.fail("开始事件未确认，不能调用工具")

        plan = make_plan(Node("first", "policy"))
        async with aclosing(stream(plan, worker)) as events:
            assert await anext(events) == (plan.nodes[0], None)

    asyncio.run(check())


def test_closing_at_completion_cancels_peers_without_unlocking_children():
    async def check():
        plan = make_plan(Node("slow", "policy"), Node("fast", "guide"), Node("child", "review", ("fast",)))
        started = asyncio.Event()
        cancelled = asyncio.Event()
        calls = []

        async def worker(node):
            calls.append(node.id)
            if node.id == "slow":
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
            await started.wait()
            return node.id

        async with aclosing(stream(plan, worker)) as events:
            async for _, value in events:
                if value == "fast":
                    break
        assert cancelled.is_set() and calls == ["slow", "fast"]

    asyncio.run(check())


def test_error_in_new_branch_stops_an_unrelated_worker_and_prevents_review():
    async def check():
        plan = make_plan(
            Node("left", "metric", metric="毛利率"),
            Node("right", "metric", metric="销售额"),
            Node("review", "review", ("left", "right")),
        )
        started = asyncio.Event()
        stopped = asyncio.Event()
        calls = []

        async def worker(node):
            calls.append(node.id)
            if node.id == "right":
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    stopped.set()
            if node.id == "cost_check":
                await started.wait()
                raise AnalysisError("核查失败")
            return node.id

        with pytest.raises(AnalysisError, match="核查失败"):
            async for _, value in stream(plan, worker):
                if value == "left":
                    plan.extend(["cost_check"], "发现差异", value)
        assert stopped.is_set() and calls == ["left", "right", "cost_check"]

    asyncio.run(check())
