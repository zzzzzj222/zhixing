"""补全追问后仍走原来的检索、生成和引用校验。"""

import asyncio
import re
from copy import copy

from fastapi import HTTPException

from knowledge_qa.business.long_memory import RecallUse
from knowledge_qa.business.preferences import (
    CATALOG,
    SENSITIVE,
    SIGNALS,
    options_for,
    preference_request,
    select_signals,
)
from knowledge_qa.business.tasks.runner import suggest
from knowledge_qa.core.settings import Settings
from knowledge_qa.qa.memory import recall, resolve_reference, summarize
from knowledge_qa.qa.providers.deepseek import DeepSeekClient
from knowledge_qa.qa.service import REFUSAL, answer_question
from knowledge_qa.retrieval.embeddings.ollama import EmbeddingClient
from knowledge_qa.retrieval.reranking import Reranker
from knowledge_qa.schemas.conversation import (
    ContextState,
    Conversation,
    ConversationTurn,
)
from knowledge_qa.schemas.rag import AskRequest, AskResponse
from knowledge_qa.storage.metadata.sqlite import ConversationStore
from knowledge_qa.storage.vectors.chroma import VectorStore


def answer_in_conversation(
    body: AskRequest,
    conversation: Conversation,
    settings: Settings,
    embedder: EmbeddingClient,
    store: VectorStore,
    model: DeepSeekClient,
    conversations: ConversationStore,
    reranker: Reranker,
    *,
    preferences=None,
    notebook=None,
) -> AskResponse:
    """作用：结合会话历史补全追问，必要时请求澄清，否则执行检索问答，并保存本轮上下文和回答。
    参数：body 为本轮问答请求；conversation 为当前会话；settings 为配置；embedder 为编码器；
          store 为向量库；model 为上下文解析和答案生成客户端；conversations 为会话存储；reranker 为重排客户端。
    返回：AskResponse，包含答案、是否可回答、引用来源以及是否需要澄清。
    """
    if SENSITIVE.search(body.question):
        raise HTTPException(422, "请移除凭据后再提问。")
    # 每次请求一份独立的显示参数，模型客户端的 HTTP 连接可共享。
    model = copy(model)
    question, signals = preference_request(body.question)
    if not question and signals and preferences:
        # /ask 为同步工作线程。单独设置偏好时不请求检索或答案生成。
        chosen, decision = asyncio.run(suggest(settings, True, body.question, signals, circuit=model.circuit))
        return AskResponse(
            answer="请选择需要保存的偏好，本次没有更改问答范围。",
            answerable=False,
            sources=[],
            preferences_only=True,
            candidates=preferences.propose(chosen, "知识问答 · " + decision.engine),
        )
    question = question or body.question
    model.preference_options = options_for(signals)
    model.preference_text = body.question if signals else ""
    model.preference_choices = {}
    style = preferences.active("length").get("length") if preferences else None
    style_source = "已确认偏好" if style else ""
    for value, pattern in SIGNALS["length"].items():
        if re.search(pattern, question) and not re.search("不要|不用|别", question):
            style = value
            style_source = "本轮要求"
    model.answer_style = CATALOG["length"]["options"].get(style, "")
    previous, context, history = recall(conversation, question)
    prior_question = context.question
    model.topic = {k: previous[k] for k in ("focus", "unit", "negative") if previous.get(k)}
    question, clarify = resolve_reference(question, previous)
    model.note_use = None
    documents = store.documents()
    known_ids = {d.document_id for d in documents}
    context.selected_document_ids = body.document_ids
    if not documents:
        result = AskResponse(answer=REFUSAL, answerable=False, sources=[])
        resolved_question = ""
    else:
        # shortcut: 目录超过100份时要求选择范围；大知识库再增加目录检索。
        scoped = set(body.document_ids or context.document_ids)
        if clarify:
            context.clarification = clarify
            resolved = None
        elif len(documents) > 100 and not body.document_ids:
            context.clarification = "知识库文档较多，请先勾选本次要查询的文档。"
            resolved = None
        elif set(context.document_ids) - known_ids and not body.document_ids:
            context.clarification = "之前引用的文档已不在当前知识库，请重新选择文档或说明问题。"
            resolved = None
        else:
            # 确定候选目录：文档较少时全量传入，超出阈值时只取本次查询范围内的文档。
            catalog = documents if len(documents) <= 100 else [d for d in documents if d.document_id in scoped]
            # 结合会话历史与目录解析追问，得到补全后的问题和文档范围。
            resolved = model.resolve_context(question, context, history, catalog, body.document_ids)
            if resolved.question:
                resolved.question, ambiguity = resolve_reference(resolved.question, previous)
                if ambiguity:
                    resolved.question = ""
                    resolved.clarification = ambiguity
            # 用解析结果更新本轮上下文，并记录用户显式勾选的文档。
            context = ContextState(**resolved.model_dump())
            context.selected_document_ids = body.document_ids
        if resolved is not None and not context.clarification and len(context.document_ids) > body.top_k:
            context.clarification = f"本次涉及 {len(context.document_ids)} 份文档，超过 {body.top_k} 条证据的预算。请缩小文档范围或分批提问。"
        if context.clarification:
            # 保留上一次完整问题，用户回答澄清后继续。
            context.question = prior_question
            result = AskResponse(
                answer=context.clarification, answerable=False, sources=[], needs_clarification=True
            )
            resolved_question = ""
        else:
            # 取得补全后的问题
            resolved_question = context.question
            if notebook:
                model.note_use = RecallUse(notebook, notebook.recall(resolved_question))
            # 调用 answer_question() 检索并生成回答，调用 append() 保存原问题、补全后的问题、回答和上下文。
            result = answer_question(
                resolved_question,
                body.top_k,
                settings,
                embedder,
                store,
                model,
                reranker,
                document_ids=context.document_ids,
            )
    memory = summarize(question if signals else body.question, context, previous, conversation.turn_count + 1)
    display = {k: v for k, v in memory.items() if k not in ("topics", "context")}
    display.update(
        conditions=context.conditions,
        resolved_question=resolved_question,
        documents=[d.filename for d in documents if d.document_id in context.document_ids],
        selected=bool(body.document_ids),
        clarification=context.clarification,
        style=model.answer_style,
        version=conversation.version + 1,
    )
    if style_source:
        display["style_source"] = style_source
    if notebook:
        use = model.note_use or RecallUse(notebook, notebook.recall(question))
        if use.trace["hits"]:
            display["recall"] = use.trace
    result = result.model_copy(update={"memory": display})
    conversations.append(
        conversation,
        context,
        ConversationTurn(
            question=question if signals else body.question,
            resolved_question=resolved_question,
            response=result,
            memory=memory,
        ),
    )
    proposals = []
    if preferences and signals:
        proposals = preferences.propose(
            select_signals(signals, model.preference_choices), f"知识问答 · 第 {memory['turn']} 轮"
        )
    return result.model_copy(update={"memory": display, "candidates": proposals})
