"""协作运行的逐行 JSON 事件流，不记录输入或业务行。"""

import json
from contextlib import aclosing

from fastapi import APIRouter, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse

from knowledge_qa.business.agents import collaborate
from knowledge_qa.business.analytics import MAX_BYTES
from knowledge_qa.business.evaluation import benchmark
from knowledge_qa.business.long_memory import split_note

router = APIRouter(prefix="/business", tags=["智能体协作"])


@router.get("/agent-model")
async def model_state(request: Request):
    settings = request.app.state.settings
    return {"model": settings.deepseek_model, "available": bool(settings.deepseek_api_key.get_secret_value())}


@router.post("/agent-evaluation")
async def agent_evaluation(request: Request):
    """只用内置模拟订单和本机规则。评测不访问任务记录，也不共享在线模型的熔断状态。"""
    report = await benchmark(request.app.state.settings)
    return JSONResponse(report, headers={"Cache-Control": "no-store"})


@router.post("/collaborate")
async def run(request: Request, goal: str = Form(..., max_length=500), use_model: bool = Form(False),
              file: UploadFile | None = None):
    if not goal.strip():
        raise HTTPException(422, "请输入协作任务。")
    if "记住" in goal and split_note(goal.strip())[1]:
        raise HTTPException(422, "请在连续协作任务中逐条确认记忆。")
    content = None
    if file:
        if not (file.filename or "").lower().endswith(".csv"):
            raise HTTPException(422, "请使用 CSV 订单表。")
        limit = min(MAX_BYTES, request.app.state.settings.max_upload_bytes)
        content = await file.read(limit + 1)
        if len(content) > limit:
            raise HTTPException(413, "订单表过大，请拆分文件。")

    async def stream():
        state = request.app.state
        events = collaborate(state.settings, goal.strip(), content, use_model, circuit=state.model.circuit)
        async with aclosing(events):
            async for event in events:
                yield json.dumps(event, ensure_ascii=False) + "\n"

    return StreamingResponse(stream(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
