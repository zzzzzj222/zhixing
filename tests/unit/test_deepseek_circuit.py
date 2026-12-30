"""用可控时钟验证熔断器。测试不访问外部服务，也不等待真实冷却窗口。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import httpx
import pytest

from knowledge_qa.business.decision import Decision
from knowledge_qa.business.planning import Budget, Limits
from knowledge_qa.core.deepseek_circuit import CircuitOpen, DeepSeekCircuit
from knowledge_qa.core.settings import Settings
from knowledge_qa.qa.providers.deepseek import DeepSeekClient, DeepSeekRejected


class Clock:
    now = 100.0

    def __call__(self):
        return self.now


def config(**kwargs):
    kwargs.setdefault("deepseek_api_key", "test-only")
    return Settings(_env_file=None, **kwargs)


def fail(circuit, exc):
    with pytest.raises(type(exc)), circuit.attempt():
        raise exc


def reject(circuit, status, after=""):
    request = httpx.Request("POST", "https://example.invalid")
    with pytest.raises(httpx.HTTPStatusError), circuit.attempt():
        httpx.Response(status, request=request, headers={"Retry-After": after}).raise_for_status()


def test_closed_failure_reset_backoff_and_multiple_probes():
    clock = Clock()
    circuit = DeepSeekCircuit(config(deepseek_circuit_failures=2, deepseek_circuit_successes=2), clock=clock)
    fail(circuit, httpx.ReadTimeout("network"))
    with circuit.attempt():
        pass
    assert circuit.snapshot()["consecutive_failures"] == 0
    fail(circuit, httpx.ConnectError("network"))
    assert circuit.snapshot()["state"] == "closed"
    reject(circuit, 503)
    assert circuit.snapshot()["state"] == "open"
    clock.now += 29.9
    with pytest.raises(CircuitOpen) as caught, circuit.attempt():
        pytest.fail("冷却期不应放行请求")
    assert caught.value.retry_after == 1
    clock.now = 130
    assert circuit.snapshot()["state"] == "half_open"
    with circuit.attempt():
        assert circuit.snapshot()["probe_in_flight"]
    assert circuit.snapshot()["probe_successes"] == 1
    fail(circuit, TimeoutError())
    assert circuit.snapshot()["retry_after_seconds"] == 30
    assert circuit.snapshot()["opened_total"] == 2
    clock.now += 30
    for target in ("half_open", "closed"):
        with circuit.attempt():
            pass
        assert circuit.snapshot()["state"] == target
    assert circuit.snapshot()["consecutive_failures"] == 0
    assert circuit.snapshot()["probe_successes"] == 0


@pytest.mark.parametrize("status", [401, 402, 403])
def test_account_errors_open_immediately_but_ordinary_4xx_do_not(status):
    circuit = DeepSeekCircuit(config())
    for code in (400, 404, 413, 422):
        reject(circuit, code)
    assert circuit.snapshot()["failure_total"] == 0
    reject(circuit, status)
    assert circuit.snapshot()["state"] == "open"
    assert circuit.snapshot()["last_failure"] == f"http_{status}"


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504])
def test_transient_http_errors_count(status):
    circuit = DeepSeekCircuit(config())
    reject(circuit, status, "not-a-date")
    assert circuit.snapshot()["consecutive_failures"] == 1
    assert circuit.snapshot()["state"] == "closed"


def test_retry_after_is_bounded_and_uses_monotonic_deadline(monkeypatch):
    clock = Clock()
    monkeypatch.setattr("knowledge_qa.core.deepseek_circuit.time.time", lambda: 0.0)
    for value, expected in [("3", 30), ("999999", 3600), ("Thu, 01 Jan 1970 00:02:00 GMT", 120)]:
        circuit = DeepSeekCircuit(config(), clock=clock)
        reject(circuit, 429, value)
        assert circuit.snapshot()["retry_after_seconds"] == expected
        clock.now += expected
        assert circuit.snapshot()["state"] == "half_open"


def test_old_success_and_late_failure_cannot_overwrite_new_generation():
    clock = Clock()
    circuit = DeepSeekCircuit(config(deepseek_circuit_failures=1), clock=clock)
    with pytest.raises(ValueError), circuit.attempt() as old:
        with circuit.attempt():
            fail(circuit, TimeoutError())
        assert circuit.snapshot()["state"] == "open"
        clock.now += 31
        with circuit.attempt():
            pass
        assert not circuit.can_retry(old)
        raise ValueError("旧请求迟到")
    assert circuit.snapshot()["state"] == "closed"
    assert circuit.snapshot()["opened_total"] == 1


def test_thread_race_admits_one_probe():
    clock = Clock()
    circuit = DeepSeekCircuit(config(deepseek_circuit_failures=1), clock=clock)
    fail(circuit, TimeoutError())
    clock.now += 31
    ready = Barrier(12, timeout=5)
    release = Event()

    def compete():
        try:
            with circuit.attempt():
                ready.wait()
                assert release.wait(timeout=5)
                return True
        except CircuitOpen:
            ready.wait()
            return False

    with ThreadPoolExecutor(max_workers=12) as pool:
        jobs = [pool.submit(compete) for _ in range(12)]
        release.set()
        assert sum(job.result() for job in jobs) == 1
    assert circuit.snapshot()["blocked_total"] == 11
    assert circuit.snapshot()["state"] == "closed"


def test_cancelled_probe_releases_slot_and_blocked_requests_consume_no_budget(monkeypatch):
    async def run():
        clock = Clock()
        settings = config(deepseek_circuit_failures=1)
        circuit = DeepSeekCircuit(settings, clock=clock)
        fail(circuit, TimeoutError())
        clock.now += 30
        entered = asyncio.Event()
        calls = []

        async def wait(self, request, **kwargs):
            calls.append(1)
            entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(httpx.AsyncClient, "send", wait)
        budget = Budget(Limits())
        args = ("角色", "输入", {"选择": ["A", "B"]}, {"选择": "A"})
        probe = Decision(settings, True, budget, circuit=circuit)
        job = asyncio.create_task(probe.choose(*args))
        await asyncio.wait_for(entered.wait(), timeout=3)
        others = [Decision(settings, True, budget, circuit=circuit) for _ in range(8)]
        assert await asyncio.gather(*(d.choose(*args) for d in others)) == [args[-1]] * len(others)
        assert all(not d.called and "半开" in d.notice for d in others)
        assert budget.calls == 1 and not budget.spent and len(calls) == 1
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert not budget.reserved and budget.estimated == budget.spent > 0
        assert circuit.snapshot()["failure_total"] == 1
        assert not circuit.snapshot()["probe_in_flight"]
        with circuit.attempt():
            pass
        assert circuit.snapshot()["state"] == "closed"

    asyncio.run(run())


def test_local_only_missing_key_and_budget_limit_leave_probe_available(monkeypatch):
    clock = Clock()
    settings = config(deepseek_circuit_failures=1)
    circuit = DeepSeekCircuit(settings, clock=clock)
    fail(circuit, TimeoutError())
    clock.now += 30
    before = circuit.snapshot()
    assert before["state"] == "half_open"

    async def forbidden(*args, **kwargs):
        pytest.fail("本地处理不应请求模型")

    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    fallback = {"选择": "A"}
    for decision in (
        Decision(settings, False, circuit=circuit),
        Decision(config(deepseek_api_key=""), True, circuit=circuit),
        Decision(settings, True, Budget(Limits(tokens=0)), circuit=circuit),
    ):
        assert asyncio.run(decision.choose("角色", "输入", {"选择": ["A", "B"]}, fallback)) == fallback
        assert not decision.called and decision.tokens == 0
        assert circuit.snapshot() == before


def test_retry_does_not_take_probe_if_another_request_opens_during_backoff(monkeypatch):
    clock = Clock()
    model = DeepSeekClient(config())
    model.circuit = DeepSeekCircuit(model.settings, clock=clock)
    calls = []

    def send(request, **kwargs):
        calls.append(1)
        return httpx.Response(503, request=request)

    def during_backoff(seconds):
        reject(model.circuit, 402)
        clock.now += 30

    monkeypatch.setattr(model.client, "send", send)
    monkeypatch.setattr("knowledge_qa.qa.providers.deepseek.time.sleep", during_backoff)
    try:
        with pytest.raises(DeepSeekRejected) as caught:
            model.plan_retrieval("出差")
        assert caught.value.status_code == 503 and len(calls) == 1
        assert model.circuit.snapshot()["state"] == "half_open"
        assert not model.circuit.snapshot()["probe_in_flight"]
    finally:
        model.client.close()


def test_sync_retries_stop_when_open_and_half_open_has_no_retries(monkeypatch):
    settings = config(deepseek_circuit_failures=2)
    clock = Clock()
    model = DeepSeekClient(settings)
    model.circuit = DeepSeekCircuit(settings, clock=clock)
    responses = iter([503, 503, 503, 200])
    sleeps = []

    def send(request, **kwargs):
        return httpx.Response(
            next(responses),
            request=request,
            json={"choices": [{"finish_reason": "stop", "message": {"content": '{"queries":["出差"]}'}}]},
        )

    monkeypatch.setattr(model.client, "send", send)
    monkeypatch.setattr("knowledge_qa.qa.providers.deepseek.time.sleep", sleeps.append)
    try:
        with pytest.raises(DeepSeekRejected):
            model.plan_retrieval("出差")
        with pytest.raises(CircuitOpen):
            model.plan_retrieval("出差")
        clock.now += 30
        with pytest.raises(DeepSeekRejected):
            model.plan_retrieval("出差")
        assert model.circuit.snapshot()["opened_total"] == 2
        clock.now += 30
        assert model.plan_retrieval("出差").queries == ["出差"]
        assert sleeps == [0.5]
        assert model.circuit.snapshot()["state"] == "closed"
    finally:
        model.client.close()
