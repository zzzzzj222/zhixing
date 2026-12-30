"""直接使用 Ollama 本地 HTTP API，不在入库时调用云端生成模型。"""

import math

import httpx

from knowledge_qa.core.settings import Settings


class EmbeddingInputTooLong(ValueError):
    """Ollama 明确拒绝超长输入；其他网络或模型错误不触发切分。"""


class EmbeddingClient:
    def __init__(self, settings: Settings):
        """作用：保存本地向量模型连接配置，此时不联网。
        参数：settings 为应用配置，包含 Ollama 地址与 Embedding 模型名。
        返回：无。
        """
        self.settings = settings

    def embed(self, texts: list[str], *, query: bool = False) -> list[list[float]]:
        # Qwen3 检索任务只给问题加指令，文档保持原文。
        """作用：分批调用本机模型，将文本编码为向量。
        参数：texts 为文本列表；query=True 表示问题编码，添加 Qwen3 检索指令。
        返回：与 texts 一一对应的浮点向量列表；网络失败或无效输出时抛出异常。
        """
        if query:
            texts = [f"Instruct: Given a question, retrieve relevant passages that answer it\nQuery: {t}" for t in texts]
        vectors = []
        with httpx.Client(timeout=120, trust_env=False) as client:
            for offset in range(0, len(texts), 16):
                batch = texts[offset:offset + 16]
                response = client.post(
                    f"{self.settings.ollama_base_url.rstrip('/')}/api/embed",
                    json={"model": self.settings.embedding_model, "input": batch, "truncate": False},
                )
                if response.status_code == 400:
                    message = response.text.lower()
                    if "exceed" in message and any(word in message for word in ("context", "input length")):
                        raise EmbeddingInputTooLong("输入超过 Embedding 模型上下文上限")
                response.raise_for_status()
                result = response.json()["embeddings"]
                if len(result) != len(batch) or any(not v or not all(math.isfinite(x) for x in v) for v in result):
                    raise ValueError("Embedding 返回数量或数值无效")
                vectors.extend(result)
        return vectors
