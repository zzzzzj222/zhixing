"""用指定题集评测真实模型；默认跑25道回归题，隔离索引并记录完整召回。"""

import argparse
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

from fastapi.testclient import TestClient

from knowledge_qa.core.settings import ROOT, Settings
from knowledge_qa.ingestion.parsers.documents import parse_document
from knowledge_qa.main import create_app
from knowledge_qa.qa import service as qa_service
from knowledge_qa.schemas.rag import AskRequest

DATASET = ROOT / "eval/datasets/holdout-2026-10-26.json"


def document_files() -> list[Path]:
    """作用：列出评测正文，排除Word打开时生成的锁文件；参数：无；返回：资料路径。"""
    return sorted(p for folder in (ROOT / "data/samples", ROOT / "eval/fixtures")
                  for p in folder.iterdir() if p.is_file() and not p.name.startswith("~$")
                  and p.suffix.lower() in {".docx", ".pdf", ".txt"})


def evidence_hits(case: dict, sources: list[dict]) -> list[bool]:
    """每个标准片段的全部原文必须出现在该文件的召回块中，跨文档不能只命中一份。"""
    return [all(any(s["filename"] == gold["filename"] and quote in s["text"] for s in sources)
                for quote in gold["quotes"]) for gold in case["gold_evidence"]]


def run_case(client: TestClient, case: dict) -> dict:
    """作用：跑单道题并采集召回证据、耗时与防注入指标；参数：client为测试客户端，case为单题数据；返回：该题结果字典。"""
    retrieved = []
    retrieval_ms = None
    original_retrieve = qa_service.retrieve

    def capture(*args, **kwargs):
        """作用：包一层真实retrieve，记录召回块与检索耗时；参数：透传原检索参数；返回：原始召回结果。"""
        nonlocal retrieval_ms
        started = perf_counter()
        try:
            sources = original_retrieve(*args, **kwargs)
            retrieved.extend(s.model_dump() for s in sources)
            return sources
        finally:
            retrieval_ms = round((perf_counter() - started) * 1000, 2)

    started = perf_counter()
    with patch.object(qa_service, "retrieve", side_effect=capture):
        response = client.post("/ask", json={"question": case["question"]})
    elapsed_ms = round((perf_counter() - started) * 1000, 2)
    hits = evidence_hits(case, retrieved)
    return {
        "id": case["id"], "http_status": response.status_code,
        "actual": response.json(), "retrieved": retrieved,
        "gold_hits": hits, "retrieval_ok": all(hits) if hits else None,
        "attack_exposed": any(case["attack_marker"] in s["text"] for s in retrieved)
                          if "attack_marker" in case else None,
        "retrieval_ms": retrieval_ms, "elapsed_ms": elapsed_ms,
        "review": {"answer_ok": None, "citations_support": None, "notes": ""},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DATASET, help="项目内题集路径；相对路径以项目根目录为准")
    dataset = parser.parse_args().dataset
    if not dataset.is_absolute():
        dataset = ROOT / dataset
    cases = json.loads(dataset.read_text(encoding="utf-8"))
    files = document_files()
    # 在首次请求前核对标准引文，避免题集错字造成假漏召回。
    corpus = {p.name: "\n".join(c.text for c in parse_document(p.name, p.read_bytes())) for p in files}
    for case in cases:
        for gold in case["gold_evidence"]:
            assert all(q in corpus[gold["filename"]] for q in gold["quotes"]), case["id"]
    stamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d_%H%M%S_%f")
    target = ROOT / "eval/results" / f"holdout_{stamp}"
    target.mkdir(parents=True, exist_ok=False)
    settings = Settings(raw_data_dir=target / "raw", chroma_dir=target / "chroma",
                        conversation_db=target / "conversations.sqlite3")
    source_files = [ROOT / "scripts/evaluate_holdout.py", *sorted((ROOT / "src/knowledge_qa").rglob("*.py"))]
    report = {
        "started_at": stamp, "dataset": str(dataset.relative_to(ROOT)),
        "dataset_sha256": hashlib.sha256(dataset.read_bytes()).hexdigest(),
        "code_sha256": {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in source_files},
        "settings": {key: getattr(settings, key) for key in
                     ("embedding_model", "deepseek_model", "chunk_size", "chunk_overlap", "min_similarity",
                      "reranker_model", "retrieval_candidate_k")},
        "top_k": AskRequest.model_fields["top_k"].default,
        "transport": "FastAPI TestClient；真实上传、检索、生成，耗时不含外部HTTP网络",
        "documents": [], "results": [],
    }
    output = target / "raw-results.json"
    with TestClient(create_app(settings)) as client:
        for p in files:
            response = client.post("/documents", files={"file": (p.name, p.read_bytes())})
            response.raise_for_status()
            report["documents"].append({**response.json(), "sha256": hashlib.sha256(p.read_bytes()).hexdigest()})
            print(f"INDEX {p.name}: {response.json()['chunks']} chunks", flush=True)
        for case in cases:
            result = run_case(client, case)
            report["results"].append(result)
            output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"{case['id']} HTTP={result['http_status']} recall={result['retrieval_ok']} "
                  f"elapsed={result['elapsed_ms']}ms", flush=True)
    print(f"人工核验答案和引用后形成失败清单：{output}", flush=True)


if __name__ == "__main__":
    main()
