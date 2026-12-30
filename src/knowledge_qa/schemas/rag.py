"""API 与业务共享的输入输出，不包含数据库连接。"""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator


class TextUnit(BaseModel):
    """原始段落或父块的正文和可回溯位置。"""

    text: str
    location: str


class Chunk(BaseModel):
    # 文本块的正文内容。
    text: str
    # 文本在原文中的位置，例如页码、段落或字符范围。
    location: str
    # 文本块在文档中的序号，从 0 开始，默认值为 0。
    index: int = 0
    units: list[TextUnit] = Field(default_factory=list)
    heading: str = ""
    kind: Literal["text", "table", "article"] = "text"
    parent: TextUnit | None = None


class DocumentInfo(BaseModel):
    # 文档的唯一标识，用于关联原文件及其文本块。
    document_id: str
    # 上传文档的文件名。
    filename: str
    # 文档拆分后得到的文本块数量。
    chunks: int


class AskRequest(BaseModel):
    # 用户问题，必填，长度限制为 1～2000 个字符。
    question: str = Field(min_length=1, max_length=2000)
    # 最多检索的相关文本块数量，默认 5 条，允许范围为 1～8 条。
    top_k: int = Field(default=5, ge=1, le=8)
    conversation_id: UUID | None = None
    conversation_version: int | None = Field(None,ge=0,strict=True)
    document_ids: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(default_factory=list, max_length=16)

    # cls：当前模型类 AskRequest，由类方法机制自动传入。
    # value：通过字段基础校验的问题字符串，清理后作为字段最终值。
    @field_validator("question")
    @classmethod
    def strip_question(cls, value: str) -> str:
        """作用：去掉问题首尾空格，并拒绝只有空格的问题。
        参数：value 为待校验的问题字符串。
        返回：清理后的问题；空问题抛出 ValueError。
        """
        value = value.strip()
        if not value:
            raise ValueError("问题不能为空")
        return value


class Source(BaseModel):
    """作用：表示回答引用的单个来源，供前端展示与用户查证。
    属性：citation 为引用编号；chunk_id 为文本块标识；document_id 为文档标识；
          filename 为来源文件名；location 为原文位置；text 为命中原文；
          similarity 为相似度分数。
    返回：模型实例由检索结果构造，字段均为必填。
    """
    # 本次回答中的来源引用编号，从 1 开始。
    citation: int
    # 被引用文本块的唯一标识。
    chunk_id: str
    # 被引用文本块所属文档的唯一标识。
    document_id: str
    # 来源文档的文件名。
    filename: str
    # 引用内容在原文中的位置，方便查证。
    location: str
    # 检索命中的原文内容，作为回答的依据。
    text: str
    # 向量召回的余弦相似度；仅由 BM25 召回的块为 None，不混用关键词或重排分数。
    similarity: float | None
    # 本地 Cross-Encoder 重排分数，不是答案正确概率。
    rerank_score: float | None = None
    parent_id: str | None = None


class AskResponse(BaseModel):
    # 返回给用户的回答文本，也可能是无法回答时的提示。
    answer: str
    # 是否有足够依据回答问题，True 表示可以回答。
    answerable: bool
    # 回答引用的来源列表，无法回答时为空列表。
    sources: list[Source]
    needs_clarification: bool = False
    memory: dict | None = None
    preferences_only: bool = False
    candidates: list[dict] = Field(default_factory=list)
