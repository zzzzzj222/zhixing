"""真实 API 冒烟评测：先启动服务并上传 data/samples 的最新资料；会消耗 DeepSeek API 额度。"""

import argparse
import json
import re
from pathlib import Path

import httpx


def case_passes(case: dict, actual: dict) -> bool:
    """作用：核对答案与指定来源，避免引用编号或较大数字冒充预期金额；参数：题目、API 响应；返回：是否通过。"""
    if actual["answerable"] != case["answerable"]:
        return False
    if not case["answerable"]:
        return actual["sources"] == []
    answer = re.sub(r"\[\d+\]", "", actual["answer"])
    evidence = "\n".join(s["text"] for s in actual["sources"] if s["filename"] == case["source_filename"])
    for term in case["expected_terms"]:
        pattern = re.escape(term)
        if re.fullmatch(r"\d+(?:\.\d+)?", term):
            pattern = rf"(?<![\d.]){pattern}(?![\d.])"
        if not re.search(pattern, answer) or not re.search(pattern, evidence):
            return False
    return bool(evidence)


def main() -> None:
    """作用：调用固定题并保存结果；参数：从命令行读取 --url；返回：无，失败时非零退出。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="已启动的本机 API 地址")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    dataset = json.loads((root / "eval/datasets/smoke.json").read_text(encoding="utf-8"))
    results = []
    with httpx.Client(base_url=args.url, timeout=180, trust_env=False) as client:
        for case in dataset:
            response = client.post("/ask", json={"question": case["question"]})
            response.raise_for_status()
            actual = response.json()
            passed = case_passes(case, actual)
            results.append({"case": case, "passed": passed, "actual": actual})
            print(f"{'PASS' if passed else 'FAIL'} {case['question']}")
    target = root / "eval/results/latest.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    assert all(r["passed"] for r in results), f"部分问题未通过，详见 {target}"


if __name__ == "__main__":
    main()
