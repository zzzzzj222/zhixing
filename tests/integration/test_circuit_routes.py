"""验证应用实例内的同步和异步调用共享熔断状态。使用隔离数据库，禁止真实外发。"""

import json

import httpx
import pytest
from pydantic import SecretStr

from knowledge_qa.business.audit.documents import SAMPLE
from knowledge_qa.qa.providers.deepseek import DeepSeekClient

ORIGINAL_RESOLVE = DeepSeekClient.resolve_context


@pytest.fixture(autouse=True)
def isolate(client, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("测试不允许连接真实 DeepSeek 服务")

    state = client.app.state
    state.settings.deepseek_api_key = SecretStr("fake-secret-for-tests")
    monkeypatch.setattr(state.model.client, "send", forbidden)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    now = [0.0]
    monkeypatch.setattr(state.model.circuit, "_clock", lambda: now[0])
    return now


def status(client):
    res = client.get("/health/deepseek").raise_for_status()
    assert res.headers["Cache-Control"] == "no-store"
    assert "fake-secret" not in res.text and "private-goal" not in res.text
    return res.json()


def events(response):
    return [json.loads(line) for line in response.raise_for_status().iter_lines()]


def test_dag_opens_circuit_sync_traffic_fails_fast_and_recovers(client, isolate, monkeypatch):
    calls = []

    async def timeout(self, request, **kwargs):
        calls.append(1)
        raise httpx.ReadTimeout("private-goal", request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", timeout)
    assert status(client)["state"] == "closed"
    data = {"goal": "D级员工去一类地区出差3天，帮我准备差旅申请。", "use_model": "true"}
    trace = events(client.post("/business/collaborate", data=data))
    assert len(calls) == 3
    review = next(e for e in trace if e["node"] == "review" and e["state"] == "done")
    assert not review["called"] and "熔断" in review["notice"] and "450" in review["summary"]
    assert review["usage"]["calls"] == 3
    assert status(client)["last_failure"] == "timeout"
    assert client.get("/health").json()["status"] == "ok"
    q = {"question": "按月统计销售额", "use_model": "true"}
    blocked = client.post("/business/analyze", data=q)
    assert blocked.status_code == 503 and blocked.headers["Retry-After"] == "30"
    assert "熔断" in blocked.json()["detail"]
    assert client.post("/business/analyze", data={"question": q["question"]}).json()["engine"] == "local"
    assert status(client)["blocked_total"] == 2
    isolate[0] += 30
    assert status(client)["state"] == "half_open"
    assert not status(client)["probe_in_flight"]

    def success(request, **kwargs):
        calls.append(1)
        assert status(client)["probe_in_flight"]
        content = json.dumps({"supported": True, "metric": "销售额", "group_by": "月份"})
        choice = {"finish_reason": "stop", "message": {"content": content}}
        return httpx.Response(200, request=request, json={"choices": [choice]})

    monkeypatch.setattr(client.app.state.model.client, "send", success)
    assert client.post("/business/analyze", data=q).raise_for_status().json()["engine"] == "deepseek"
    assert status(client)["state"] == "closed" and len(calls) == 4


def test_account_failure_falls_back_across_tasks_preferences_and_audit(client, monkeypatch):
    def refused(request, **kwargs):
        return httpx.Response(402, request=request, text="private-goal")

    monkeypatch.setattr(client.app.state.model.client, "send", refused)
    res = client.post("/business/analyze", data={"question": "按月统计销售额", "use_model": "true"})
    assert res.status_code == 503
    assert status(client)["state"] == "open"
    assert status(client)["last_failure"] == "http_402"
    task = (
        client.post(
            "/business/tasks",
            data={"goal": "帮研发技术类的新员工申领一台电脑。预算12500元", "use_model": "true"},
        )
        .raise_for_status()
        .json()
    )
    path = f"/business/tasks/{task['id']}"
    trace = events(client.get(f"{path}/runs/{task['run_id']}/events"))
    assert trace[-1]["node"] == "human" and "分管领导" in trace[-2]["summary"]
    assert trace[-1]["usage"]["calls"] == trace[-1]["usage"]["tokens"] == 0
    assert all("熔断" in e["notice"] and not e["called"] for e in trace if e["state"] == "done")
    assert client.get(path).json()["state"] == "ready"
    assert not client.get("/business/tickets").json()
    pref = (
        client.post("/business/tasks", data={"goal": "以后先说谁审批，再列材料。", "use_model": "true"})
        .raise_for_status()
        .json()
    )
    assert pref["only_preferences"] and "熔断" in pref["notice"] and not pref["tokens"]
    doc = (
        client.post("/business/audit/parse", files={"file": ("example.pdf", SAMPLE.read_bytes())})
        .raise_for_status()
        .json()
    )
    audit = events(
        client.post(
            "/business/audit/review",
            json={
                "document_id": doc["document_id"],
                "fields": doc["fields"],
                "category": "差旅住宿",
                "grade": "D级",
                "region": "一类地区",
                "nights": 2,
                "use_model": True,
            },
        )
    )
    assert audit[-1]["report"]["usage"]["calls"] == 0
    assert not audit[-1]["report"]["can_approve"]
    assert "熔断" in audit[-2]["notice"]
    assert status(client)["opened_total"] == 1


def test_invalid_output_does_not_close_probe_or_write_conversation(client, isolate, monkeypatch):
    model = client.app.state.model
    calls = []

    def invalid(request, **kwargs):
        calls.append(1)
        choice = {"finish_reason": "stop", "message": {"content": '{"supported":"invalid"}'}}
        return httpx.Response(200, request=request, json={"choices": [choice]})

    monkeypatch.setattr(model.client, "send", invalid)
    data = {"question": "按月统计销售额", "use_model": "true"}
    for _ in range(3):
        assert client.post("/business/analyze", data=data).status_code == 502
    assert status(client)["last_failure"] == "invalid_response"
    isolate[0] += 30
    assert client.post("/business/analyze", data=data).status_code == 502
    assert status(client)["opened_total"] == 2

    # conftest 用静态值替代问答，单独在这个请求中恢复真实的上下文解析入口。
    monkeypatch.setattr(DeepSeekClient, "resolve_context", ORIGINAL_RESOLVE)
    client.post(
        "/documents", files={"file": ("制度.txt", "报销期限为十个工作日。".encode())}
    ).raise_for_status()
    conv = client.post("/conversations").raise_for_status().json()["conversation_id"]
    res = client.post("/ask", json={"question": "报销期限？", "conversation_id": conv})
    assert res.status_code == 503 and res.headers["Retry-After"] == "30"
    assert client.get("/conversations/" + conv).json()["turns"] == []
    assert len(calls) == 4
