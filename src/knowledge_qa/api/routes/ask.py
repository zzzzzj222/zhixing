import sqlite3
from uuid import UUID

import httpx
from fastapi import APIRouter, HTTPException, Query, Request

from knowledge_qa.business.long_memory import split_note
from knowledge_qa.qa.conversation import answer_in_conversation
from knowledge_qa.qa.providers.deepseek import DeepSeekRejected, MissingAPIKey
from knowledge_qa.qa.service import answer_question
from knowledge_qa.retrieval.opensearch import KeywordSearchError
from knowledge_qa.schemas.conversation import (
    ArchiveConversation,
    Conversation,
    ConversationSummary,
    DeleteArchivedConversations,
)
from knowledge_qa.schemas.rag import AskRequest, AskResponse
from knowledge_qa.storage.metadata.sqlite import ConversationConflict

router = APIRouter(tags=["qa"])

# 这三种拒绝都可以由用户自己处理；其余状态码走通用提示并带上原状态码。
REJECTED_MESSAGES = {
    401: "DeepSeek 密钥无效，请更新 DEEPSEEK_API_KEY 并重启服务",
    402: "DeepSeek 账户余额不足，请充值后重试",
    429: "DeepSeek 请求过于频繁，请稍后重试",
}


@router.post("/conversations", response_model=Conversation, status_code=201)
def create_conversation(request: Request):
    try:
        return request.app.state.conversations.create()
    except sqlite3.Error as exc:
        raise HTTPException(503, "会话数据库暂时不可用，请稍后重试") from exc


@router.get("/conversations/{conversation_id}", response_model=Conversation)
def get_conversation(conversation_id: UUID, request: Request, before: int | None = Query(None,ge=1,le=2**63-1)):
    try:
        conversation = request.app.state.conversations.get(conversation_id,before)
    except sqlite3.Error as exc:
        raise HTTPException(503, "会话数据库暂时不可用，请稍后重试") from exc
    if conversation is None:
        raise HTTPException(404, "会话不存在，请新建会话")
    return conversation


@router.get("/conversations", response_model=list[ConversationSummary])
def list_conversations(request: Request, archived: bool = False):
    try:
        return request.app.state.conversations.list(archived=archived)
    except sqlite3.Error as exc:
        raise HTTPException(503, "会话列表暂时不可用，请稍后重试") from exc


@router.patch("/conversations/{conversation_id}", response_model=Conversation)
def archive_conversation(conversation_id: UUID, body: ArchiveConversation, request: Request):
    try:
        conversation = request.app.state.conversations.set_archived(conversation_id, body.archived)
    except sqlite3.Error as exc:
        raise HTTPException(503, "会话状态保存失败，请稍后重试") from exc
    if conversation is None:
        raise HTTPException(404, "会话不存在，请刷新列表")
    return conversation


@router.delete("/conversations/{conversation_id}", status_code=204)
def delete_conversation(conversation_id: UUID, request: Request):
    try:
        deleted = request.app.state.conversations.delete(conversation_id)
    except sqlite3.Error as exc:
        raise HTTPException(503, "会话删除失败，请稍后重试") from exc
    if not deleted:
        raise HTTPException(404, "会话不存在，请刷新列表")


@router.post("/conversations/archived/delete", status_code=204)
def delete_archived_conversations(body: DeleteArchivedConversations, request: Request):
    try:
        deleted = request.app.state.conversations.delete_archived(body.conversation_ids)
    except sqlite3.Error as exc:
        raise HTTPException(503, "归档会话删除失败，请稍后重试") from exc
    if not deleted:
        raise HTTPException(409, "所选会话已被删除或恢复，未删除任何会话，请刷新列表")


@router.post("/ask", response_model=AskResponse)
def ask(body: AskRequest, request: Request):
    """作用：处理 POST /ask，将问题交给问答服务。
    参数：body 为经过校验的问题与 top_k；request 用于取得配置、存储和模型客户端。
    返回：带引用的回答；配置缺失或上游失败返回可处理的 HTTP 错误。
    """
    state = request.app.state
    try:
        conversation = None
        if body.conversation_id is not None:
            conversation = state.conversations.get(body.conversation_id)
            if conversation is None:
                raise HTTPException(404, "会话不存在，请新建会话")
            if conversation.archived:
                raise HTTPException(409, "会话已归档，请恢复后继续提问")
            if body.conversation_version is not None and conversation.version!=body.conversation_version:
                raise ConversationConflict()
        if body.document_ids and not set(body.document_ids) <= {d.document_id for d in state.store.documents()}:
            raise HTTPException(422, "选定文档不在当前知识库中，请刷新文档列表")
        question, note = split_note(body.question.strip())
        candidates = []
        if note:
            if question and not conversation:
                raise HTTPException(422, "请在会话中同时提交记忆和问题。")
            candidates = state.notebook.propose(note, "知识问答")
            if not question:
                return AskResponse(answer="确认后才会在其他会话中召回。" if candidates else "已保存相同内容。",
                                   answerable=False, sources=[], preferences_only=True, candidates=candidates)
            body = body.model_copy(update={"question": question})
        if conversation is not None:
            result = answer_in_conversation(body, conversation, state.settings, state.embedder,
                                          state.store, state.model, state.conversations, state.reranker,
                                          preferences=state.preferences, notebook=state.notebook)
            if note and result.memory is not None:
                result.memory["display_question"] = question
            result.candidates.extend(candidates)
            return result
        scope = {"document_ids": list(dict.fromkeys(body.document_ids))} if body.document_ids else {}
        if len(scope.get("document_ids", [])) > body.top_k:
            raise HTTPException(422, "选定文档数超过证据预算，请缩小范围或分批提问")
        return answer_question(body.question, body.top_k, state.settings, state.embedder, state.store, state.model,
                               state.reranker, **scope)
    except ConversationConflict as exc:
        raise HTTPException(409, "此会话刚收到另一条消息，请刷新会话后重试") from exc
    except sqlite3.Error as exc:
        raise HTTPException(503, "会话保存失败，未返回本轮回答；请稍后重试") from exc
    except MissingAPIKey as exc:
        raise HTTPException(503, "未配置 DEEPSEEK_API_KEY，请设置环境变量并重启服务") from exc
    except DeepSeekRejected as exc:
        raise HTTPException(503, REJECTED_MESSAGES.get(
            exc.status_code, f"DeepSeek 返回 HTTP {exc.status_code}，请稍后重试或查看服务日志")) from exc
    except KeywordSearchError as exc:
        raise HTTPException(503, str(exc)) from exc
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
        raise HTTPException(502, "Embedding、Reranker 或 DeepSeek 调用失败，或模型响应不符合约定；未返回无依据答案") from exc
