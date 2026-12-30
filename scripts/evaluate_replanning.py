"""执行标注场景对照评测。默认离线，--call-deepseek 会为两组模拟任务调用已配置的模型。"""

import argparse
import asyncio
import json

from knowledge_qa.business.evaluation import CASES, benchmark
from knowledge_qa.core.settings import Settings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--call-deepseek", action="store_true", help="允许发送内置模拟问题，产生 API 费用")
    parser.add_argument("--only", nargs="+", choices=[c.key for c in CASES])
    args = parser.parse_args()
    settings = Settings()
    if args.call_deepseek and not settings.deepseek_api_key.get_secret_value():
        raise SystemExit("未配置 DeepSeek 密钥。")
    cases = [c for c in CASES if not args.only or c.key in args.only]
    result = asyncio.run(benchmark(settings, cases, use_model=args.call_deepseek))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result["passed"] != result["total"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
