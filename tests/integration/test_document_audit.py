"""审单流用本机临时库，默认拒绝模型或 OCR 外发。"""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
from urllib.parse import parse_qs

import httpx
import pytest
from PIL import Image
from pydantic import SecretStr
from pypdf import PdfReader, PdfWriter

from knowledge_qa.business.audit import ocr, workflow
from knowledge_qa.business.audit.documents import SAMPLE, fields_from_text
from knowledge_qa.business.audit.ocr import extract
from knowledge_qa.business.audit.store import AuditError, AuditStore
from knowledge_qa.business.guides import PolicyUnavailable

API = "/business/audit"
DOC = SAMPLE.read_bytes()


@pytest.fixture(autouse=True)
def no_cloud(monkeypatch, client):
    def reject(*args, **kwargs):
        pytest.fail("测试不应接触云端服务")

    async def reject_model(*args, **kwargs):
        pytest.fail("测试不应访问真实模型")

    monkeypatch.setattr(httpx.Client, "post", conditional_post(httpx.Client.post, reject))
    monkeypatch.setattr(httpx.AsyncClient, "send", reject_model)
    client.app.state.settings.baidu_ocr_api_key = SecretStr("")
    client.app.state.settings.baidu_ocr_monthly_limit = 100


def conditional_post(original, fake):
    def send(client, url, **kwargs):
        if isinstance(client, httpx.Client) and str(url).startswith("https:"):
            return fake(url, **kwargs)
        return original(client, url, **kwargs)

    return send


def mock_cloud(client, monkeypatch, result):
    calls = []

    def fake(url, **kwargs):
        calls.append((url, kwargs))
        if isinstance(result, Exception):
            raise result
        return httpx.Response(200, json=result, request=httpx.Request("POST", url))

    client.app.state.settings.baidu_ocr_api_key = SecretStr("fake-iam")
    monkeypatch.setattr(httpx.Client, "post", conditional_post(httpx.Client.post, fake))
    return calls


def image(color="white"):
    out = BytesIO()
    Image.new("RGB", (300, 150), color).save(out, "PNG")
    return out.getvalue()


def upload(client, data=DOC, *, name="test.pdf", kind="invoice", allow=False, confirm=True):
    return client.post(
        API + "/parse",
        files={"file": (name, data)},
        headers={"X-Audit-Confirm": "ocr"} if confirm else {},
        data={"kind": kind, "allow_ocr": str(allow).lower()},
    )


def prepare(client):
    doc = upload(client).raise_for_status().json()
    return {
        "document_id": doc["document_id"],
        "fields": doc["fields"],
        "category": "差旅住宿",
        "grade": "D级",
        "region": "一类地区",
        "nights": 2,
        "use_model": False,
    }


def events(client, body):
    res = client.post(API + "/review", json=body).raise_for_status()
    assert "application/x-ndjson" in res.headers["content-type"]
    return [json.loads(line) for line in res.iter_lines()]


def choose(client, step, decision="通过", note=""):
    return client.post(f"{API}/reviews/{step['run_id']}/decision", json={"decision": decision, "note": note})


def test_workspace_and_real_pdf(client):
    html = client.get("/").text
    assert 'href="#audit"' in html and 'id="au-map"' in html and "audit.js?v=" in html
    assert client.get(API + "/sample.pdf").content == DOC
    data = upload(client, allow=True).json()
    assert data["sample"] and data["lodging"] and data["nights"] == 2
    assert data["methods"] == ["PDF 文本"]
    assert data["fields"]["number"] == "26000000000000008126"
    assert data["fields"]["net"] == "1000.00"
    assert data["fields"]["tax"] == "60.00"
    assert data["fields"]["claim"] == "1060.00"
    assert "知行" in data["fields"]["buyer"]
    assert data["fields"]["date"] == "2026-06-18"
    assert data["ocr"]["used"] == 0
    assert client.get("/documents").json() == []
    assert client.get(API + "/records").json() == []


def test_full_flow_and_repeat_handoff(client):
    body = prepare(client)
    steps = events(client, body)
    assert [e["node"] for e in steps[:5]] == ["parse", "parse", "policy", "amount", "duplicate"]
    assert {e["node"] for e in steps[5:8]} == {"policy", "amount", "duplicate"}
    assert all(e["state"] == "done" for e in steps[5:8])
    assert steps[-1]["state"] == "waiting"
    assert steps[-1]["report"]["issues"] == ["申请金额超出住宿标准 160.00 元。"]
    policy = next(e for e in steps if e["node"] == "policy" and e["state"] == "done")
    assert "450" in policy["sources"][1]["text"] and "主办方" in policy["sources"][2]["text"]
    assert choose(client, steps[-1]).status_code == 409
    assert choose(client, steps[-1], "退回", " ").status_code == 422
    result = choose(client, steps[-1], "退回", "请更正").raise_for_status().json()
    assert result["decision"] == "退回" and result["report"]["steps"]["amount"]["issues"] == []
    assert choose(client, steps[-1], "退回", "再次退回").status_code == 409
    body["fields"]["claim"] = "900"
    ok = events(client, body)[-1]
    assert ok["report"]["can_approve"]
    accepted = choose(client, ok).raise_for_status().json()
    assert "待人工确认" not in str(accepted)
    assert accepted["report"]["original"]["claim"] == "1060.00"
    assert accepted["report"]["steps"]["parse"]["edits"] == ["claim"]
    assert client.get(API + "/records/2").json() == accepted
    assert len(client.get(API + "/records").json()) == 2
    assert client.get(API + "/records?before=2").json()[0]["decision"] == "退回"
    assert client.get(API + "/records/999").status_code == 404
    assert client.get(API + "/records/999999999999999999999").status_code == 404
    body["fields"]["number"] = "88888888888888888888"
    assert "重复" in events(client, body)[-1]["report"]["summary"]
    assert client.get("/business/tickets").json() == []


def test_approval_race_and_isolation(client, tmp_path):
    a = prepare(client)
    a["grade"] = "B级"
    b = dict(a, document_id=upload(client, DOC + b"\n").json()["document_id"])
    ready = [events(client, item)[-1] for item in (a, b)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        states = list(pool.map(lambda item: choose(client, item).status_code, ready))
    assert sorted(states) == [201, 409]
    store = client.app.state.audit
    assert AuditStore(store.path).history(1000) == store.history(1000)
    assert len(store.history(1000)) == 1
    assert AuditStore(tmp_path / "other" / "document-audit.sqlite3").history(1000) == []
    with closing(store.connect()) as db:
        assert db.execute("pragma integrity_check").fetchone()[0] == "ok"
        assert len(db.execute("pragma index_list(audit_records)").fetchall()) == 3
        assert db.execute("pragma foreign_key_check").fetchall() == []


@pytest.mark.parametrize(
    "field,value,text",
    [
        ("net", "1000.01", "0.01"),
        ("date", "2025-02-29", "日期"),
        ("tax", "", "税额"),
        ("number", "12345678", "发票代码"),
        ("number", "1", "20 位"),
        ("buyer", "", "购买方"),
        ("claim", "1060.01", "0.01"),
        ("date", "2999-01-01", "晚于"),
    ],
)
def test_checks(client, field, value, text):
    body = prepare(client)
    body["fields"][field] = value
    assert text in str(events(client, body)[-1]["report"]["issues"])


@pytest.mark.parametrize("amount", ["nan", "1.000", "1,06", "-30", "1e9", "1.231,100", 1.03])
def test_invalid_money(client, amount):
    body = prepare(client)
    body["fields"]["claim"] = amount
    assert client.post(API + "/review", json=body).status_code == 422


def test_stale_docs_and_changed_policy(client, monkeypatch):
    body = prepare(client)
    body.update(category="差旅住宿", grade="")
    assert "员工职级" in events(client, body)[-1]["report"]["summary"]
    body["category"] = "培训费"
    assert "住宿" in events(client, body)[-1]["report"]["summary"]

    def changed(*args):
        raise PolicyUnavailable

    monkeypatch.setattr(workflow, "policy_checks", changed)
    assert events(client, body)[-1]["state"] == "error"
    body["document_id"] = "0" * 32
    assert client.post(API + "/review", json=body).status_code == 410
    assert choose(client, {"run_id": "000"}).status_code == 410
    assert client.get(API + "/records").json() == []


def test_mixed_document_and_cache(client, monkeypatch):
    output = BytesIO()
    pdf = PdfWriter()
    pdf.add_page(PdfReader(BytesIO(DOC)).pages[0])
    pdf.add_blank_page(300, 200)
    pdf.write(output)
    calls = mock_cloud(client, monkeypatch, {"words_result": [{"words": "费用明细"}]})
    data = output.getvalue()
    info = upload(client, data, kind="expense").json()
    assert info["methods"] == ["PDF 文本", "待补录"] and info["missing"] == [2]
    preview = client.post(API + "/preview", files={"file": ("a.pdf", data)}, data={"page": "2"})
    assert preview.headers["content-type"] == "image/jpeg"
    assert client.post(API + "/preview", files={"file": ("a.pdf", data)}, data={"page": "3"}).status_code == 422
    assert not calls
    assert upload(client, data, kind="expense", allow=True, confirm=False).status_code == 400
    assert not calls
    info = upload(client, data, kind="expense", allow=True).json()
    assert info["methods"] == ["PDF 文本", "百度 OCR"] and info["pages"][1] == "费用明细"
    assert calls[0][0].endswith("/general_basic")
    assert calls[0][1]["headers"]["Authorization"] == "Bearer fake-iam"
    assert set(parse_qs(calls[0][1]["content"])) == {"image"}
    assert upload(client, data, kind="expense").json()["methods"] == ["PDF 文本", "OCR 缓存"]
    assert upload(client, data, kind="invoice").json()["missing"] == [2]
    assert len(calls) == 1
    assert client.app.state.audit.usage() == 1


def test_baidu_vat_and_concurrent_cache(client, monkeypatch):
    vat = {
        "InvoiceNum": "99999999",
        "InvoiceNumDigit": "00121212121212121212",
        "InvoiceDate": "2026年1月8日",
        "PurchaserName": "模拟购方",
        "SellerName": "模拟销方",
        "TotalAmount": "19.91",
        "TotalTax": "0.09",
        "AmountInFiguers": "20.00",
        "CommodityName": [{"word": "纸张"}],
        "SellerBank": "omit-me",
    }
    calls = mock_cloud(client, monkeypatch, {"words_result": vat})
    picture = image()
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(
                lambda i: upload(client, picture, name=f"{i}.png", allow=True).raise_for_status().json(), range(4)
            )
        )
    assert len(calls) == 1 and calls[0][0].endswith("/vat_invoice")
    assert results[0]["fields"]["number"] == vat["InvoiceNumDigit"]
    assert results[0]["fields"]["item"] == "纸张"
    assert results[0]["fields"]["total"] == "20.00"
    assert results[0]["fields"]["date"] == "2026-01-08"
    assert "omit-me" not in results[0]["pages"][0]
    assert sum(r["methods"] == ["百度 OCR"] for r in results) == 1
    assert client.get(API + "/status").json()["ocr"]["used"] == 1
    assert "fake-iam" not in client.get(API + "/status").text


@pytest.mark.parametrize(
    "problem", [httpx.ReadTimeout("fake-iam"), {"error_code": 17, "error_msg": "fake-iam"}, {}, None]
)
def test_errors_never_retry_and_consume_cap(client, monkeypatch, problem):
    client.app.state.settings.baidu_ocr_monthly_limit = 1
    data = image()
    assert upload(client, data, name="x.png", allow=True).status_code == 503
    assert client.app.state.audit.usage() == 0
    calls = mock_cloud(client, monkeypatch, problem)
    failure = upload(client, data, name="x.png", allow=True)
    assert failure.status_code in {429, 502} and "fake-iam" not in failure.text
    assert upload(client, data, name="x.png", allow=True).status_code == 429
    assert upload(client, data, name="x.png").json()["methods"] == ["待补录"]
    assert len(calls) == 1 and client.app.state.audit.usage() == 1


def test_atomic_meter(client, monkeypatch):
    from knowledge_qa.business.audit import store

    ledger = client.app.state.audit

    def reserve(_):
        try:
            ledger.reserve(4)
            return True
        except AuditError:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(reserve, range(16))) == 4
    assert ledger.usage() == 4
    monkeypatch.setattr(store, "month", lambda: "3000-01")
    assert ledger.usage() == 0
    with pytest.raises(AuditError):
        ledger.reserve(0)


def test_manual_receipt_and_contract(client):
    cases = [
        (
            "expense",
            "报销单编号：BX2026008\n申请日期：2026-01-03\n申请人：员工甲\n所属部门：研发部\n票据合计：1,370.60\n报销金额：1370.60",
        ),
        (
            "contract",
            "合同编号：HT-202608\n签订日期：2026.01.03\n甲方：示例科技\n乙方：示例服务\n合同总金额：1370.6\n付款计划合计：1370.60",
        ),
    ]
    for kind, text in cases:
        doc = upload(client, image(), name="img.png", kind=kind).json()
        fields = fields_from_text(kind, text)
        body = {"document_id": doc["document_id"], "fields": fields, "category": "办公费"}
        result = events(client, body)
        assert result[-1]["report"]["can_approve"]
        if kind == "contract":
            assert "暂无合同专用制度" in str(result)
        fields["net"] = "1370.59"
        assert "0.01" in events(client, body)[-1]["report"]["summary"]


def test_reject_bad_content(client):
    for file, data in (
        ("empty.png", b""),
        ("x.pdf", b"abc"),
        ("x.png", image()[:15]),
        ("x.jpg", DOC),
        ("x.html", DOC),
    ):
        assert upload(client, data, name=file).status_code == 422
    with pytest.raises(AuditError):
        fields_from_text("invoice", "发票号码：12345678\n发票号码：23456789")
    assert fields_from_text("invoice", "价税合计：100万元")["total"] == ""
    blank = PdfWriter()
    for i in range(13):
        blank.add_blank_page(200, 200)
    out = BytesIO()
    blank.write(out)
    assert upload(client, out.getvalue()).status_code == 422
    locked = PdfWriter()
    locked.add_blank_page(200, 200)
    locked.encrypt("example")
    out = BytesIO()
    locked.write(out)
    assert upload(client, out.getvalue()).status_code == 422
    assert upload(client, b"x" * (10 * 1024 * 1024 + 1)).status_code == 413


def test_model_data_boundary_and_fallback(client, monkeypatch):
    async def model(self, request, *args, **kwargs):
        sent.append(json.loads(request.content))
        choice = {"依据": "审批路径"} if len(sent) == 1 else {"下一步": "直接通过"}
        result = {
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(choice)}}],
            "usage": {"total_tokens": 60},
        }
        return httpx.Response(200, json=result, request=request)

    sent = []
    monkeypatch.setattr(httpx.AsyncClient, "send", model)
    client.app.state.settings.deepseek_api_key = SecretStr("fake")
    body = prepare(client)
    body.update(use_model=True)
    body["fields"]["buyer"] = "private buyer"
    result = events(client, body)
    assert len(sent) == 2
    for value in ("private buyer", body["fields"]["number"], "1060.00", "模拟酒店"):
        assert value not in json.dumps(sent, ensure_ascii=False)
    policy = next(e for e in result if e["node"] == "policy" and e["state"] == "done")
    assert "审批路径" in policy["tool"] and policy["tokens"] == 60
    assert result[-2]["engine"] == "本地规则" and result[-2]["notice"]
    assert not result[-1]["report"]["can_approve"]


def test_baidu_line_items_join_rows_and_check_prices(client, monkeypatch):
    vat = {
        "InvoiceNum": "26111111111111112222",
        "InvoiceDate": "2026-1-10",
        "PurchaserName": "演示买方",
        "SellerName": "演示供应商",
        "TotalAmount": "60.00",
        "TotalTax": "0",
        "AmountInFiguers": "60",
        "CommodityName": [{"row": 1, "word": "纸张"}, {"row": 2, "word": "文具"}],
        "CommodityNum": [{"row": 1, "word": "1"}, {"row": 2, "word": "2"}],
        "CommodityPrice": [{"row": 2, "word": "20"}, {"row": 1, "word": "19"}],
        "CommodityAmount": [{"row": 1, "word": "20"}, {"row": 2, "word": "40"}],
    }
    calls = mock_cloud(client, monkeypatch, {"words_result": vat})
    doc = upload(client, image(), name="scan.png", allow=True).json()
    assert len(calls) == 1
    assert doc["items"][0]["price"] == "19" and doc["items"][1]["qty"] == "2"
    result = events(client, {"document_id": doc["document_id"], "fields": doc["fields"], "category": "办公费"})
    assert "第 1 项" in result[-1]["report"]["summary"]
    assert "第 2 项" not in str(result[-1]["report"]["issues"])


def test_general_ocr_reuses_result_across_document_types(client, monkeypatch):
    calls = mock_cloud(client, monkeypatch, {"words_result": [{"words": "演示"}]})
    doc = image()
    upload(client, doc, name="scan.png", kind="expense", allow=True).raise_for_status()
    result = upload(client, doc, name="copy.png", kind="contract", allow=True).json()
    assert result["methods"] == ["OCR 缓存"] and len(calls) == 1


def test_ocr_paces_uncached_pages_without_delaying_cache_hits(client, monkeypatch):
    now = 10.0
    waits = []

    def advance(delay):
        nonlocal now
        waits.append(delay)
        now += delay

    monkeypatch.setattr(ocr, "monotonic", lambda: now)
    monkeypatch.setattr(ocr, "sleep", advance)
    calls = mock_cloud(client, monkeypatch, {"words_result": [{"words": "报销金额：25.00"}]})
    pdf = PdfWriter()
    for _ in range(3):
        pdf.add_blank_page(300, 200)
    out = BytesIO()
    pdf.write(out)
    data = out.getvalue()
    res = upload(client, data, kind="expense", allow=True).raise_for_status().json()
    assert res["methods"] == ["百度 OCR"] * 3
    assert waits == pytest.approx([0.6, 0.6])
    assert upload(client, data, kind="expense", allow=True).json()["methods"] == ["OCR 缓存"] * 3
    assert len(calls) == 3 and len(waits) == 2
    now += 1
    upload(client, image(), name="new.png", kind="expense", allow=True).raise_for_status()
    assert len(calls) == 4 and len(waits) == 2
    assert client.app.state.audit.usage() == 4


def test_rate_limited_scan_stops_at_first_page_and_keeps_manual_option(client, monkeypatch):
    calls = mock_cloud(client, monkeypatch, {"error_code": 18, "error_msg": "private-provider-message"})
    pdf = PdfWriter()
    pdf.add_blank_page(300, 200)
    pdf.add_blank_page(300, 200)
    out = BytesIO()
    pdf.write(out)
    result = upload(client, out.getvalue(), kind="expense", allow=True)
    assert result.status_code == 429 and "免费资源" in result.text and "18" in result.text
    assert "private-provider-message" not in result.text
    manual = upload(client, out.getvalue(), kind="expense").raise_for_status().json()
    assert manual["missing"] == [1, 2] and manual["ocr"]["used"] == 1 and len(calls) == 1


@pytest.mark.parametrize("code, hint", [(4, "集群"), (17, "当日"), ("18", "每秒"), (19, "总额度"), (6, "授权")])
def test_ocr_error_code_is_actionable_but_does_not_reveal_provider_text(code, hint):
    with pytest.raises(AuditError) as err:
        extract("expense", {"error_code": code, "error_msg": "private-provider-message"})
    assert err.value.status == (502 if code == 6 else 429)
    assert hint in str(err.value) and str(code) in str(err.value)
    assert "private-provider-message" not in str(err.value)


@pytest.mark.parametrize("code", [282000, "unknown-sensitive-string", "900090000", "１２３"])
def test_unknown_ocr_error_only_includes_short_numeric_codes(code):
    with pytest.raises(AuditError) as err:
        extract("invoice", {"error_code": code, "error_msg": "provider-secret", "log_id": "secret-id"})
    message = str(err.value)
    assert (str(code) in message) == (code == 282000)
    assert "secret" not in message


def test_dynamic_audit_risk_addition_and_mandatory_evidence(client):
    body = prepare(client)
    flagged = events(client, body)
    assert flagged[-1]["report"]["plan"]["version"] == 2
    assert flagged[0]["graph"]["runtime"] == flagged[-1]["report"]["plan"]["runtime"] == "langgraph"
    assert [s["node"] for s in flagged[8:]] == ["priority", "priority", "review", "review", "human"]
    assert flagged[9]["order"] == ["policy"] and not flagged[-1]["report"]["can_approve"]
    body["fields"]["claim"] = "900.00"
    clean = events(client, body)
    assert clean[-1]["report"]["plan"]["count"] == 5
    assert clean[-1]["report"]["can_approve"] and not any(e["node"] == "priority" for e in clean)
    assert choose(client, clean[-1]).status_code == 201
    body["fields"]["claim"] = "1200.00"
    repeat = events(client, body)
    assert repeat[9]["order"][0] == "duplicate"
    assert "重复" in repeat[-1]["report"]["action"]
    assert not repeat[-1]["report"]["can_approve"] and choose(client, repeat[-1]).status_code == 409


def test_audit_limits_never_drop_required_checks_or_approve_issues(client):
    settings = client.app.state.settings
    settings.agent_max_nodes = 5
    settings.agent_max_parallel = 1
    settings.agent_token_budget = 0
    body = prepare(client)
    body["use_model"] = True
    settings.deepseek_api_key = SecretStr("test")
    report = events(client, body)[-1]["report"]
    assert report["plan"]["count"] == 5 and "预算" in report["plan"]["reason"]
    assert not report["can_approve"] and "160.00" in report["summary"]
    assert report["usage"]["peak"] == 1 and report["usage"]["calls"] == 0
    settings.agent_max_nodes = 4
    failed = events(client, body)
    assert failed[-1]["state"] == "error" and not any(e["node"] == "human" for e in failed)
