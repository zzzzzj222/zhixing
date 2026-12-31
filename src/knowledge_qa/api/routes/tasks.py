"""协作的状态与执行分离。事件流可以随时重新连接，读取和回放不触发工具。"""

import asyncio
import sqlite3
from hashlib import sha256
from typing import Literal

from fastapi import APIRouter, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from knowledge_qa.business.analytics import (
    MAX_BYTES,
    SAMPLE,
    AnalysisError,
    Context,
    analyze_plan,
)
from knowledge_qa.business.intents import Clarify
from knowledge_qa.business.long_memory import split_note
from knowledge_qa.business.preferences import (
    SENSITIVE,
    PreferenceChange,
    preference_request,
)
from knowledge_qa.business.tasks.context import policy_version, prepare
from knowledge_qa.business.tasks.runner import suggest
from knowledge_qa.business.tasks.store import check_version, dump
from knowledge_qa.business.tickets import Draft, TicketConflict

router = APIRouter(prefix="/business", tags=["连续任务与个人偏好"])


@router.get("/preferences")
def preferences(request: Request):
    return request.app.state.preferences.catalog()


@router.put("/preferences/{key}")
def configure(request: Request, key: str, body: PreferenceChange):
    return request.app.state.preferences.change(key, body)


@router.delete("/preferences/candidates/{candidate}", status_code=204)
def ignore(request: Request, candidate: str):
    request.app.state.preferences.discard(candidate)


async def csv_bytes(file, state):
    if file is None:
        return None
    if not (file.filename or "").lower().endswith(".csv"):
        raise HTTPException(422, "请使用 CSV 订单表。")
    limit = min(MAX_BYTES, state.settings.max_upload_bytes)
    value = await file.read(limit + 1)
    if len(value) > limit or not value:
        raise HTTPException(422, "订单表为空或过大。")
    return value


@router.get("/tasks")
def tasks(request: Request):
    return request.app.state.tasks.recent()


@router.post("/tasks", status_code=202)
async def advance(
    request: Request,
    goal: str = Form("", max_length=500),
    use_model: bool = Form(False),
    task_id: str | None = Form(None, pattern=r"^[0-9a-f]{32}$"),
    version: int | None = Form(None, ge=1),
    operation: Literal["message", "preview", "apply", "discard", "resume"] = Form("message"),
    file: UploadFile | None = None,
):
    app = request.app.state
    text = goal.strip()
    if SENSITIVE.search(text):
        raise HTTPException(422, "输入中疑似包含凭据，请移除后重试。")
    previous = await asyncio.to_thread(app.tasks.get, task_id, True) if task_id else None
    if previous:
        check_version(previous, version)
    elif version is not None:
        raise HTTPException(422, "请指定要继续的任务。")
    notes = []
    if operation in {"message", "preview"}:
        text, note = split_note(text)
        if note:
            notes = app.notebook.propose(note, "智能体协作")
            if not text:
                return {
                    "candidates": notes, "only_preferences": True, "tokens": 0,
                    "notice": "确认后才会在其他会话中召回。" if notes else "已保存相同内容。",
                }
    message, signals = preference_request(text)
    if not message and signals and operation == "message":
        chosen, decision = await suggest(app.settings, use_model, text, signals, circuit=app.model.circuit)
        proposals = app.preferences.propose(chosen, "协作偏好 · " + decision.engine)
        return {
            "candidates": proposals + notes,
            "only_preferences": True,
            "notice": decision.notice,
            "tokens": decision.tokens,
        }
    content = await csv_bytes(file, app)
    try:
        snapshot, op = await asyncio.to_thread(
            prepare, message, previous, operation, use_model, content, app.preferences
        )
    except Clarify as question:
        await question.suggest(app.settings, use_model, message, circuit=app.model.circuit)
        return JSONResponse(
            {"detail": str(question), "clarification": question.info},
            status_code=question.status,
            headers={"Cache-Control": "no-store"},
        )
    except AnalysisError as exc:
        raise HTTPException(422, str(exc)) from None
    stored = message or {"apply": "采用试算", "discard": "保留原方案", "resume": "继续执行"}[op]
    snapshot.pop("checkpoint", None)
    snapshot.pop("recall", None)
    hits = await asyncio.to_thread(app.notebook.recall, snapshot["route"] + " " + snapshot["goal"])
    if hits:
        snapshot["recall"] = {"hits": hits, "nodes": {}}
    task = app.tasks.start(previous, snapshot, stored, op)
    if notes:
        app.runner.remember_candidates(task["run_id"], notes)
    app.runner.launch(task, previous, op, text, signals, content)
    return task


@router.get("/tasks/{task_id}")
def task(request: Request, task_id: str):
    app = request.app.state
    state = app.tasks.get(task_id, True)
    state["candidates"] = app.runner.proposals(state["run_id"])
    if state["ticket"]:
        current = app.tickets.receipt(f"task:{task_id}:{state['version']}")
        state["ticket_status"] = current.status if current else None
    return state


@router.get("/tasks/{task_id}/runs/{run_id}")
def replay(request: Request, task_id: str, run_id: str):
    return request.app.state.tasks.execution(task_id, run_id)


@router.get("/tasks/{task_id}/runs/{run_id}/events")
async def events(request: Request, task_id: str, run_id: str, after: int = Query(0, ge=0)):
    app = request.app.state
    first = await asyncio.to_thread(app.tasks.execution, task_id, run_id, after)

    async def stream():
        data = first
        cursor = after
        while True:
            for event in data["events"]:
                yield dump(event) + "\n"
                cursor = event["seq"]
            if data["status"] != "running":
                return
            if await request.is_disconnected():
                return
            await asyncio.sleep(0.12)
            try:
                data = await asyncio.to_thread(app.tasks.execution, task_id, run_id, cursor)
            except HTTPException:
                return

    return StreamingResponse(
        stream(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


class Control(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=1, strict=True)
    action: Literal["pause", "cancel"]


@router.post("/tasks/{task_id}/control")
async def control(request: Request, task_id: str, body: Control):
    app = request.app.state
    updated = await asyncio.to_thread(
        app.tasks.stop, task_id, body.version, "paused" if body.action == "pause" else "cancelled"
    )
    app.runner.stop(updated["run_id"])
    return updated


@router.delete("/tasks/{task_id}", status_code=204)
async def remove(request: Request, task_id: str, version: int = Query(..., ge=1)):
    await request.app.state.runner.forget(task_id, version)


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=1, strict=True)
    draft: Draft


@router.post("/tasks/{task_id}/ticket", status_code=201)
def submit(request: Request, task_id: str, body: Submission):
    app = request.app.state
    if request.headers.get("X-Task-Confirm") != "ticket":
        raise HTTPException(400, "需要人工确认当前版草稿。")
    try:
        current = app.tasks.get(task_id)
        check_version(current, body.version)
        snap = current["snapshot"]
        if (
            current["state"] == "ready"
            and snap.get("policy")
            and policy_version(current["route"]) != snap["policy"]
        ):
            raise HTTPException(409, "制度已变化，请重新复核后提交。")
        token = app.tasks.reserve_submission(task_id, body.version, body.draft)
        ticket = app.tickets.create(body.draft, token)
        app.tasks.link(task_id, body.version, ticket.id)
        return ticket
    except TicketConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except (OSError, sqlite3.Error):
        raise HTTPException(503, "提交结果待核对。请重新载入任务，使用原稿重试。") from None


@router.get("/views/{area}")
def views(request: Request, area: Literal["analysis", "audit"]):
    return request.app.state.tasks.views(area)


@router.delete("/views/{area}/{item}", status_code=204)
def forget_view(request: Request, area: Literal["analysis", "audit"], item: str):
    request.app.state.tasks.forget_view(area, item)


@router.post("/analysis/restore")
async def restore_analysis(
    request: Request, context: str = Form(..., max_length=2048), file: UploadFile | None = None
):
    app = request.app.state
    data = await csv_bytes(file, app)
    try:
        plan = Context.model_validate_json(context)
        raw = data if data is not None else SAMPLE.read_bytes()
        if sha256(raw).hexdigest() != plan.dataset:
            raise HTTPException(409, "订单表与历史条件不匹配。请重新选择原 CSV，或清空条件。")
        return await asyncio.to_thread(analyze_plan, raw, plan, sample=data is None)
    except (AnalysisError, ValueError):
        raise HTTPException(422, "当前表格或已保存的分析条件无效。请重新分析。") from None
