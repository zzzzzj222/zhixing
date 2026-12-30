"""本地服务台接口，分流建议与工单提交分离。"""

import sqlite3
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Path, Request

from knowledge_qa.business.tickets import (
    Draft,
    Inquiry,
    Suggestion,
    Ticket,
    TicketConflict,
    Transition,
    triage,
)

router = APIRouter(prefix="/business", tags=["企业服务台"])


@router.post("/triage")
def suggest(body: Inquiry) -> Suggestion:
    return triage(body.question)


@router.post("/tickets", status_code=201)
def create_ticket(request: Request, body: Draft, idempotency_key: Annotated[UUID | None, Header()] = None) -> Ticket:
    try:
        key = f"manual:{idempotency_key.hex}" if idempotency_key else None
        return request.app.state.tickets.create(body,key)
    except TicketConflict as exc:
        raise HTTPException(409,str(exc)) from None
    except sqlite3.Error as exc:
        raise HTTPException(503, "工单提交失败，请稍后重试。") from exc


@router.get("/tickets")
def list_tickets(request: Request) -> list[Ticket]:
    try:
        return request.app.state.tickets.list()
    except sqlite3.Error as exc:
        raise HTTPException(503, "暂时无法读取工单，请稍后刷新。") from exc


@router.post("/tickets/{ticket_id}/transition")
def transition(request: Request, body: Transition, ticket_id: str = Path(pattern=r"^SD-[0-9]{6,18}$")) -> Ticket:
    try:
        ticket = request.app.state.tickets.transition(ticket_id, body)
    except TicketConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except sqlite3.Error as exc:
        raise HTTPException(503, "工单处理记录保存失败，请稍后重试。") from exc
    if ticket is None:
        raise HTTPException(404, "未找到该工单，请刷新列表。")
    return ticket
