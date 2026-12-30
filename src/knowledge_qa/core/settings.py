"""环境变量优先于项目根目录 .env；路径不依赖启动时的工作目录。"""

from pathlib import Path
from typing import Literal

from pydantic import Field, HttpUrl, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_AGENT_TOKEN_BUDGET = 32_000


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", env_file_encoding="utf-8", extra="ignore")

    deepseek_api_key: SecretStr = SecretStr("")  # DeepSeek 密钥，默认未配置；SecretStr 在常规打印时隐藏密钥。
    deepseek_base_url: str = "https://api.deepseek.com"  # DeepSeek API 基础地址，调用时拼接接口路径。
    deepseek_model: str = "deepseek-flash"  # 生成问答结果时使用的 DeepSeek 模型名。
    deepseek_circuit_failures: int = Field(default=3, ge=1, le=100)
    deepseek_circuit_cooldown: float = Field(default=30, gt=0, le=3600)
    deepseek_circuit_successes: int = Field(default=1, ge=1, le=10)

    # 每次协作的执行上限，含调度智能体，不含人工操作。
    agent_max_nodes: int = Field(default=8, ge=2, le=16)
    agent_max_parallel: int = Field(default=4, ge=1, le=8)
    agent_max_depth: int = Field(default=5, ge=1, le=10)
    agent_max_replans: int = Field(default=2, ge=0, le=2)
    agent_margin_gap_pp: float = Field(default=5, gt=0, le=100, multiple_of=0.01)
    agent_node_timeout: float = Field(default=40, gt=0, le=180)
    agent_run_timeout: float = Field(default=120, gt=0, le=600)
    agent_token_budget: int = Field(default=DEFAULT_AGENT_TOKEN_BUDGET, ge=0, le=200_000)

    baidu_ocr_api_key: SecretStr = SecretStr("")
    baidu_ocr_monthly_limit: int = Field(default=100, ge=0, le=1000)

    retrieval_mode: Literal["lexical", "hybrid"] = "lexical"  # 仅 hybrid 使用旧模型及 OpenSearch。
    ollama_base_url: str = "http://127.0.0.1:11434"  # 本机 Ollama 服务地址，用于调用向量模型。
    embedding_model: str = "qwen3-embedding:0.6b"  # 将文档块和用户问题转换为向量的模型名。
    reranker_model: Literal["Xenova/bge-reranker-base"] = "Xenova/bge-reranker-base"
    reranker_cache_dir: Path = Path("runtime/models/reranker")
    retrieval_candidate_k: int = Field(default=20, ge=8, le=100)
    opensearch_url: HttpUrl = HttpUrl("http://127.0.0.1:9200")
    opensearch_username: str = ""
    opensearch_password: SecretStr = SecretStr("")
    raw_data_dir: Path = Path("data/raw")  # 上传原文的保存目录；相对路径会转为项目根目录下的绝对路径。
    chroma_dir: Path = Path("runtime/chroma")  # Chroma 数据持久化目录；相对路径同样基于项目根目录。
    conversation_db: Path = Path("data/conversations.sqlite3")
    chunk_size: int = Field(default=600, ge=50, le=2000)  # 结构块目标字符数；完整段落可超过目标。
    chunk_overlap: int = Field(default=100, ge=0)  # 兼容旧配置及校验；结构切块不使用字符重叠。
    min_similarity: float = Field(default=0.47, ge=-1, le=1)  # 仅过滤向量召回；BM25 分数与余弦相似度不能混用。
    max_upload_bytes: int = Field(default=10 * 1024 * 1024, gt=0)  # 单个上传文件的大小上限，默认 10 MiB；gt 要求大于 0 字节。

    @model_validator(mode="after")
    def validate_paths_and_overlap(self):
        """作用：校验重叠长度，并将相对目录转为项目绝对路径。
        参数：无额外参数；使用当前 Settings 的路径及分块配置。
        返回：校验后的当前配置；无效重叠长度抛出 ValueError。
        """
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError("CHUNK_OVERLAP 必须小于 CHUNK_SIZE")
        for name in ("raw_data_dir", "chroma_dir", "conversation_db", "reranker_cache_dir"):
            path = getattr(self, name)
            if not path.is_absolute():
                setattr(self, name, ROOT / path)
        return self
