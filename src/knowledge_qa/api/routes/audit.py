"""智能审单中心。文件只在请求期间持有，人工结论由独立接口写入本地台账。"""

import json
from contextlib import aclosing
from hashlib import sha256
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, StreamingResponse

from knowledge_qa.business.audit.checks import Approval, Review
from knowledge_qa.business.audit.documents import (
    MAX_PAGES,
    SAMPLE,
    Kind,
    image_bytes,
    parse,
    read_pages,
)
from knowledge_qa.business.audit.store import AuditError
from knowledge_qa.business.audit.workflow import run_review
from knowledge_qa.business.tickets import Draft, TicketConflict

router = APIRouter(prefix="/business/audit", tags=["智能审单"])
NO_CACHE = {"Cache-Control": "no-store"}


def read_upload(request: Request, file: UploadFile):
    maximum = min(10 * 1024 * 1024, request.app.state.settings.max_upload_bytes)
    content = file.file.read(maximum + 1)
    if len(content) > maximum:
        raise HTTPException(413, f"文件不能超过 {maximum / 1024 / 1024:g} MiB，请压缩后上传。")
    if not content:
        raise HTTPException(422, "请上传非空单据。")
    return content


@router.get("/sample.pdf")
def sample():
    if not SAMPLE.is_file():
        raise HTTPException(404, "缺少模拟住宿发票。")
    return FileResponse(SAMPLE, media_type="application/pdf", filename=SAMPLE.name)


@router.get("/status")
def status(request: Request, response: Response):
    response.headers.update(NO_CACHE)
    settings = request.app.state.settings
    return {
        "ocr": request.app.state.ocr.status(),
        "model": settings.deepseek_model,
        "available": bool(settings.deepseek_api_key.get_secret_value()),
    }


@router.post("/parse")
def read(
    request: Request,
    response: Response,
    file: UploadFile,
    kind: Annotated[Kind, Form()] = "invoice",
    allow_ocr: Annotated[bool, Form()] = False,
    checkpoint_id: Annotated[str | None, Form(pattern=r"^[0-9a-f]{32}$")] = None,
):
    response.headers.update(NO_CACHE)
    if allow_ocr and request.headers.get("X-Audit-Confirm") != "ocr":
        raise HTTPException(400, "请明确确认发送扫描页至百度 OCR。")
    content = read_upload(request, file)
    if checkpoint_id:
        if allow_ocr:
            raise HTTPException(400, "恢复暂存时只在本机核对原件。请在恢复后单独确认 OCR。")
        saved = request.app.state.tasks.view("audit",checkpoint_id)
        if saved["digest"] != sha256(content).hexdigest() or saved["kind"] != kind:
            raise HTTPException(409,"文件或单据类型与暂存记录不一致，请重新选择原件。")
    return parse(file.filename or "", content, kind, request.app.state.ocr, allow_ocr)


@router.post("/preview")
def preview(request: Request, file: UploadFile, page: Annotated[int, Form(ge=1, le=MAX_PAGES)]):
    content = read_upload(request, file)
    read_pages(file.filename or "", content)
    return Response(image_bytes(content, page), media_type="image/jpeg", headers=NO_CACHE)


@router.post("/review")
async def review(request: Request, body: Review):
    state = request.app.state
    document = state.audit.documents.get(body.document_id)

    async def stream():
        events = run_review(state.settings, state.audit, document, body, circuit=state.model.circuit)
        async with aclosing(events):
            async for item in events:
                yield json.dumps(item, ensure_ascii=False) + "\n"

    return StreamingResponse(
        stream(), media_type="application/x-ndjson", headers={**NO_CACHE, "X-Accel-Buffering": "no"}
    )


@router.post("/checkpoints",status_code=201)
def checkpoint(request: Request, body: Review):
    if request.headers.get("X-Audit-Confirm")!="checkpoint":
        raise HTTPException(400,"请确认要暂存单据字段和核对条件。")
    state=request.app.state
    doc=state.audit.documents.get(body.document_id)
    item=uuid4().hex
    data=body.model_dump(exclude={"document_id","use_model"})
    data.update(kind=doc["kind"],digest=doc["digest"],sample=doc["sample"])
    state.tasks.save_view("audit",item,data)
    return {"id":item}


@router.post("/reviews/{run_id}/ticket",status_code=201)
def create_ticket(request:Request,run_id:str,body:Draft):
    if request.headers.get("X-Audit-Confirm")!="ticket":
        raise HTTPException(400,"请核对工单后确认提交。")
    key=f"audit:{run_id}"
    state=request.app.state
    if not state.tickets.receipt(key):
        state.audit.check_run(run_id)
    try:
        return state.tickets.create(body,key)
    except TicketConflict as exc:
        raise HTTPException(409,str(exc)) from None


def with_ticket(state,record):
    ticket=state.tickets.receipt("audit:"+record["run_id"])
    if ticket:
        record["ticket"]={"id":ticket.id,"status":ticket.status}
    return record


@router.post("/reviews/{run_id}/decision", status_code=201)
def decide(request: Request, response: Response, run_id: str, body: Approval):
    response.headers.update(NO_CACHE)
    return with_ticket(request.app.state,request.app.state.audit.decide(run_id, body.decision, body.note))


@router.get("/records")
def history(request: Request, response: Response, before: int = Query(2**63 - 1, ge=1, le=2**63 - 1)):
    response.headers.update(NO_CACHE)
    return request.app.state.audit.history(before)


@router.get("/records/{record_id}")
def detail(request: Request, response: Response, record_id: int):
    response.headers.update(NO_CACHE)
    if not 1 <= record_id < 2**63:
        raise AuditError("未找到这条审单记录。", 404)
    return with_ticket(request.app.state,request.app.state.audit.read(record_id))
