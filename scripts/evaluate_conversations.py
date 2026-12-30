"""冻结并验收真实多轮问答；先 --freeze，再运行。标准答案仅用于审阅。"""

import argparse
import hashlib
import json
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

from fastapi.testclient import TestClient

from knowledge_qa.core.settings import ROOT, Settings
from knowledge_qa.main import create_app
from knowledge_qa.qa import service as qa_service
from knowledge_qa.qa.providers.deepseek import DeepSeekClient
from knowledge_qa.schemas.rag import AskRequest
from scripts.evaluate_holdout import evidence_hits

DATASET = ROOT / "eval/datasets/conversation-acceptance-v1.json"


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_dataset(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    corpus = {d["filename"]: d["text"] for d in data["documents"]}
    turns = [t for c in data["conversations"] for t in c["turns"]]
    assert len(corpus) == len(data["documents"]) and all(corpus.values())
    assert len({c["id"] for c in data["conversations"]}) == len(data["conversations"])
    assert len({t["id"] for t in turns}) == len(turns)
    for turn in turns:
        assert turn["question"].strip() and turn["expected"]["answer"]
        assert set(turn["selected_documents"]) <= corpus.keys()
        expected = turn["expected"]
        assert expected["document_names"] is None or set(expected["document_names"]) <= corpus.keys()
        for gold in expected["gold_evidence"]:
            assert gold["quotes"] and all(q in corpus[gold["filename"]] for q in gold["quotes"]), turn["id"]
    return data


def fingerprint(dataset: Path, settings: Settings) -> dict:
    paths = [
        Path(__file__),
        ROOT / "scripts/evaluate_holdout.py",
        *sorted((ROOT / "src/knowledge_qa").rglob("*.py")),
    ]
    return {
        "dataset": str(dataset.relative_to(ROOT)),
        "dataset_sha256": digest(dataset),
        "code_sha256": {str(p.relative_to(ROOT)): digest(p) for p in paths},
        "settings": {
            k: getattr(settings, k)
            for k in (
                "deepseek_model",
                "deepseek_base_url",
                "retrieval_mode",
                "embedding_model",
                "ollama_base_url",
                "chunk_size",
                "chunk_overlap",
                "min_similarity",
                "reranker_model",
                "retrieval_candidate_k",
            )
        },
        "top_k": AskRequest.model_fields["top_k"].default,
    }


def get_conversation(client: TestClient, conversation_id: str) -> dict:
    response = client.get(f"/conversations/{conversation_id}")
    response.raise_for_status()
    return response.json()


def run_turn(client: TestClient, turn: dict, conversation_id: str, document_ids: dict[str, str]) -> dict:
    before = get_conversation(client, conversation_id)
    trace = {"timings_ms": {}, "retrieved": [], "model_calls": []}

    def usage(response):
        # 只记录用量与请求结果，避免将请求头或其他账号信息写入报告。
        row = {"status": response.status_code}
        if response.is_success:
            response.read()
            counts = response.json().get("usage", {})
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                if isinstance(counts.get(key), int):
                    row[key] = counts[key]
        trace["model_calls"].append(row)

    original_resolve = DeepSeekClient.resolve_context
    original_plan = DeepSeekClient.plan_retrieval
    original_generate = DeepSeekClient.generate
    original_retrieve = qa_service.retrieve

    def measured(name, call):
        started = perf_counter()
        try:
            return call()
        finally:
            trace["timings_ms"][name] = round((perf_counter() - started) * 1000, 2)

    def resolve(model, question, context, turns, documents, selected):
        trace["context_input"] = {
            "question": question,
            "context": context.model_dump(),
            "history": [{"question": t.question} for t in turns[-6:]],
            "documents": [{"document_id": d.document_id, "filename": d.filename} for d in documents],
            "selected_document_ids": selected,
        }
        result = measured(
            "context", lambda: original_resolve(model, question, context, turns, documents, selected)
        )
        trace["resolved_context"] = result.model_dump()
        return result

    def plan(model, question):
        trace["planned_question"] = question
        result = measured("planning", lambda: original_plan(model, question))
        trace["queries"] = result.queries
        return result

    def retrieve(*args, **kwargs):
        trace["retrieval_question"] = args[0]
        trace["retrieval_document_ids"] = kwargs.get("document_ids", [])
        result = measured("retrieval_including_planning", lambda: original_retrieve(*args, **kwargs))
        trace["retrieved"] = [s.model_dump() for s in result]
        return result

    def generate(model, question, sources):
        result = measured("generation", lambda: original_generate(model, question, sources))
        trace["generated"] = result.model_dump()
        return result

    body = {
        "question": turn["question"],
        "conversation_id": conversation_id,
        "document_ids": [document_ids[name] for name in turn["selected_documents"]],
    }
    started = perf_counter()
    hooks = client.app.state.model.client.event_hooks
    with (
        patch.dict(hooks, {"response": [*hooks["response"], usage]}),
        patch.object(DeepSeekClient, "resolve_context", resolve),
        patch.object(DeepSeekClient, "plan_retrieval", plan),
        patch.object(DeepSeekClient, "generate", generate),
        patch.object(qa_service, "retrieve", retrieve),
    ):
        response = client.post("/ask", json=body)
    elapsed = round((perf_counter() - started) * 1000, 2)
    after = get_conversation(client, conversation_id)
    actual = response.json()
    committed = response.status_code == 200
    expected_names = turn["expected"]["document_names"]
    history = trace.get("context_input", {}).get("history", [])
    prior = [{"question": t["question"]} for t in before["turns"][-6:]]
    trace["history_trimmed"] = history != prior
    # 换话题、返回旧话题或主动澄清时允许更短历史。非空历史必须是本会话最近问题的连续后缀。
    checks = {
        "history_is_current_conversation": not history or history == prior[-len(history) :],
        "history_within_budget": len(history) <= 6 and sum(len(t["question"]) for t in history) <= 3600,
    }
    if committed:
        saved = after["turns"][-1]
        checks.update(
            {
                "one_turn_committed": after["version"] == before["version"] + 1,
                "request_and_response_saved": saved["question"] == body["question"]
                and saved["response"] == actual,
                "resolved_question_saved": saved["resolved_question"] == trace.get("retrieval_question", ""),
                "selection_saved": after["context"]["selected_document_ids"] == body["document_ids"],
                "retrieval_within_scope": not after["context"]["document_ids"]
                or {s["document_id"] for s in trace["retrieved"]} <= set(after["context"]["document_ids"]),
            }
        )
        if expected_names is not None:
            checks["expected_document_scope"] = set(after["context"]["document_ids"]) == {
                document_ids[n] for n in expected_names
            }
    else:
        checks["failure_did_not_commit"] = before == after
    hits = evidence_hits(turn["expected"], trace["retrieved"])
    return {
        "id": turn["id"],
        "request": body,
        "http_status": response.status_code,
        "actual": actual,
        "before": before,
        "after": after,
        "trace": trace,
        "elapsed_ms": elapsed,
        "gold_hits": hits,
        "retrieval_ok": all(hits) if hits else None,
        "structural_checks": checks,
        "review": {
            "context_ok": None,
            "answer_ok": None,
            "citations_support": None,
            "overall_ok": None,
            "notes": "",
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DATASET)
    parser.add_argument("--freeze", action="store_true", help="保存源码、题集和配置指纹后退出，不调用模型")
    parser.add_argument("--manifest", type=Path, help="本次回归的冻结文件路径，不覆盖历史记录")
    parser.add_argument("--fail-fast", action="store_true", help="首个 HTTP 错误即停止，保留已完成的输出")
    args = parser.parse_args()
    dataset = args.dataset if args.dataset.is_absolute() else ROOT / args.dataset
    data = load_dataset(dataset)
    settings = Settings()
    inputs = fingerprint(dataset, settings)
    freeze_path = args.manifest or dataset.with_suffix(".freeze.json")
    now = datetime.now(timezone(timedelta(hours=8)))
    if args.freeze:
        manifest = {"frozen_at": now.isoformat(), "inputs": inputs}
        with freeze_path.open("x", encoding="utf-8") as handle:
            json.dump(manifest, handle, ensure_ascii=False, indent=2)
        print(f"FROZEN {freeze_path} SHA256={inputs['dataset_sha256']}")
        return
    manifest = json.loads(freeze_path.read_text(encoding="utf-8"))
    if manifest["inputs"] != inputs:
        raise ValueError("题集、源码或配置与冻结记录不符；不发起真实评测")
    target = ROOT / "eval/results" / f"conversations_{now.strftime('%Y-%m-%d_%H%M%S_%f')}"
    target.mkdir(parents=True, exist_ok=False)
    settings = settings.model_copy(
        update={
            "raw_data_dir": target / "raw",
            "chroma_dir": target / "chroma",
            "conversation_db": target / "conversations.sqlite3",
        }
    )
    report = {
        "started_at": now.isoformat(),
        "frozen_manifest": manifest,
        "transport": "FastAPI TestClient；真实模型与SQLite；应用重建为同进程新建FastAPI，非后台进程重启",
        "documents": [],
        "conversations": [],
    }
    output = target / "raw-results.json"

    def save():
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    save()
    document_ids = {}
    with ExitStack() as stack:
        client = stack.enter_context(TestClient(create_app(settings)))
        for document in data["documents"]:
            content = document["text"].encode("utf-8")
            response = client.post("/documents", files={"file": (document["filename"], content)})
            response.raise_for_status()
            info = response.json()
            document_ids[document["filename"]] = info["document_id"]
            report["documents"].append({**info, "sha256": hashlib.sha256(content).hexdigest()})
            save()
            print(f"INDEX {info['filename']}: {info['chunks']} chunks", flush=True)
        for conversation in data["conversations"]:
            response = client.post("/conversations")
            response.raise_for_status()
            initial = response.json()
            cid = initial["conversation_id"]
            row = {
                "id": conversation["id"],
                "conversation_id": cid,
                "initial": initial,
                "new_conversation_empty": initial["version"] == 0
                and not initial["turns"]
                and not initial["context"]["question"],
                "turns": [],
            }
            report["conversations"].append(row)
            for turn in conversation["turns"]:
                restart = None
                if turn.get("restart_before"):
                    before = get_conversation(client, cid)
                    stack.close()
                    client = stack.enter_context(TestClient(create_app(settings)))
                    restored = get_conversation(client, cid)
                    restart = {"before": before, "restored": restored, "equal": before == restored}
                result = run_turn(client, turn, cid, document_ids)
                if restart is not None:
                    result["restart"] = restart
                row["turns"].append(result)
                save()
                if args.fail_fast and result["http_status"] != 200:
                    raise RuntimeError(f"{turn['id']} HTTP {result['http_status']}，结果已保留在 {output}")
                print(
                    f"{turn['id']} HTTP={result['http_status']} recall={result['retrieval_ok']} "
                    f"checks={all(result['structural_checks'].values())} elapsed={result['elapsed_ms']}ms",
                    flush=True,
                )
            row["final"] = get_conversation(client, cid)
            save()
        report["other_conversations_unchanged"] = {
            row["id"]: get_conversation(client, row["conversation_id"]) == row["final"]
            for row in report["conversations"]
        }
    report["frozen_inputs_unchanged"] = fingerprint(dataset, settings) == manifest["inputs"]
    save()
    print(f"REVIEW {output}", flush=True)


if __name__ == "__main__":
    main()
