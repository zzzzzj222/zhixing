"""本地 ONNX Cross-Encoder 重排；首次使用下载模型，之后复用本机缓存。"""

from threading import Lock

import numpy as np
import onnxruntime as ort
from huggingface_hub import hf_hub_download
from tokenizers import Tokenizer

from knowledge_qa.core.settings import Settings
from knowledge_qa.schemas.rag import Source


class Reranker:
    def __init__(self, settings: Settings):
        """保存模型配置，推迟加载，空库及工程测试不会下载模型。"""
        self.settings = settings
        self._session = None
        self._tokenizer = None
        self._lock = Lock()

    def _load(self):
        """加载同一固定版本的 BGE 权重和分词器；下载缓存由 Hugging Face 原子管理。"""
        options = {"repo_id": self.settings.reranker_model,
                   "revision": "280bcc27a84e0b898c251e06fddb25171bd9b101",
                   "cache_dir": str(self.settings.reranker_cache_dir / "bge-reranker-base")}
        model_path = hf_hub_download(filename="onnx/model_quantized.onnx", **options)
        tokenizer = Tokenizer.from_file(hf_hub_download(filename="tokenizer.json", **options))
        if tokenizer.get_vocab_size() != 250002:
            raise ValueError("BGE 重排模型与分词器词表不匹配")
        tokenizer.enable_truncation(max_length=512, stride=64)
        tokenizer.enable_padding(pad_id=1, pad_token="<pad>")
        session_options = ort.SessionOptions()
        session_options.intra_op_num_threads = 4
        session = ort.InferenceSession(model_path, sess_options=session_options, providers=["CPUExecutionProvider"])
        self._tokenizer, self._session = tokenizer, session

    def rank(self, question: str, sources: list[Source]) -> list[Source]:
        """联合编码完整问题与原文，按相关性重排；校验输出数量与数值，失败不静默降级。"""
        if not sources:
            return []
        try:
            with self._lock:
                if self._session is None:
                    self._load()
                encoded = self._tokenizer.encode_batch([(question, source.text) for source in sources])
                windows = [(i, window) for i, item in enumerate(encoded)
                           for window in [item, *getattr(item, "overflowing", [])]]
                best = np.full(len(sources), -np.inf)
                for offset in range(0, len(windows), 16):
                    batch = windows[offset:offset + 16]
                    inputs = {"input_ids": np.array([e.ids for _, e in batch], dtype=np.int64),
                              "attention_mask": np.array([e.attention_mask for _, e in batch], dtype=np.int64)}
                    logits = np.asarray(self._session.run(None, inputs)[0])
                    if logits.shape != (len(batch), 1) or not np.isfinite(logits).all():
                        raise ValueError("重排返回数量或数值无效")
                    for (index, _), logit in zip(batch, logits[:, 0], strict=True):
                        best[index] = max(best[index], logit)
                scores = (1 + np.tanh(best / 2)) / 2
                return [source.model_copy(update={"rerank_score": float(score)})
                        for source, score in sorted(zip(sources, scores, strict=True),
                                                    key=lambda pair: pair[1], reverse=True)]
        except Exception as exc:
            raise ValueError("本地 Reranker 加载或推理失败，请检查模型缓存及运行环境") from exc
