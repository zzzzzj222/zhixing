"""会话状态只描述用户问题，不充当制度证据。"""

from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from knowledge_qa.schemas.rag import AskResponse

DocumentID = Annotated[str, Field(min_length=1, max_length=128)]


class ContextState(BaseModel):
    """多轮会话中携带的上下文状态。

    - question: 用户当前轮输入的原始问题。
    - document_ids: 本轮允许检索的文档范围。
    - selected_document_ids: 用户显式勾选的文档 ID 子集。
    - conditions: 追加的约束条件，用于缩小检索与答案范围。
    - clarification: 补充说明，用于在问题不完整时澄清意图。
    """

    model_config = ConfigDict(extra="forbid")
    # 当前轮用户问题，空字符串表示本轮未直接提问
    question: str = Field(default="", max_length=4000)
    # 允许检索的文档 ID 列表，不含重复项
    document_ids: list[DocumentID] = Field(default_factory=list, max_length=16)
    # 用户显式勾选的文档 ID，需为 document_ids 的子集语义
    selected_document_ids: list[DocumentID] = Field(default_factory=list, max_length=16)
    # 额外约束条件，例如时间范围、部门等
    conditions: list[Annotated[str, Field(min_length=1, max_length=300)]] = Field(default_factory=list, max_length=16)
    # 澄清文本，用于补充或修正意图
    clarification: str = Field(default="", max_length=1000)


class ResolvedContext(ContextState):
    @model_validator(mode="after")
    def require_question_or_clarification(self):
        """校验上下文可解析：必须且只能提供问题或澄清之一，且文档 ID 不重复。

        处理流程：
            1. 去除 question 与 clarification 两端空白，避免纯空格被视为有效内容。
            2. 校验两者有且仅有一个非空，否则上下文无法解析出明确意图。
            3. 校验 document_ids 内无重复 ID，保证检索范围语义唯一。

        Returns:
            ResolvedContext: 规范化（已去除空白）后的自身实例。

        Raises:
            ValueError: 两个字段同时为空或同时非空；document_ids 存在重复项。
        """
        self.question = self.question.strip()
        self.clarification = self.clarification.strip()
        if bool(self.question) == bool(self.clarification):
            raise ValueError("必须提供完整问题或澄清问题，不能同时提供")
        if len(set(self.document_ids)) != len(self.document_ids):
            raise ValueError("文档 ID 不能重复")
        return self


class ConversationTurn(BaseModel):
    """一轮对话记录，仅用于展示与追溯，不作为制度证据。

    - question: 用户本轮输入的原始问题，未做任何加工。
    - resolved_question: 结合上下文澄清后真正送入检索的问题。
    - response: 该轮检索与生成的完整应答结果。
    """

    # 用户原始输入问题
    question: str
    # 澄清后实际用于检索的问题
    resolved_question: str
    # 该轮的应答结果
    response: AskResponse
    # 从用户问题提取的主题和条件。旧记录没有摘要时仍可读取。
    memory: dict = Field(default_factory=dict)


class Conversation(BaseModel):
    """一次完整会话的聚合状态，仅用于多轮交互与追溯，不作为制度证据。

    - conversation_id: 会话唯一标识。
    - version: 会话版本号，每次状态变更递增，用于并发控制。
    - context: 当前轮携带的上下文状态，决定检索与答案范围。
    - turns: 历史对话轮次列表，按时间顺序保存。
    """

    # 会话唯一标识
    conversation_id: UUID
    # 会话版本号，用于乐观并发控制
    version: int = 0
    # 当前轮上下文状态
    context: ContextState = Field(default_factory=ContextState)
    # 历史对话轮次，按时间顺序排列
    turns: list[ConversationTurn] = Field(default_factory=list)
    older_before: int | None = None
    turn_count: int = 0
    archived: bool = False
    created_at: str = ""
    updated_at: str = ""


class ConversationSummary(BaseModel):
    conversation_id: UUID
    title: str
    archived: bool
    turn_count: int
    created_at: str
    updated_at: str


class ArchiveConversation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    archived: StrictBool


class DeleteArchivedConversations(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_ids: list[UUID] = Field(min_length=1, max_length=1000)
