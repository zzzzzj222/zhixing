"""个人事实与经验。仅明确确认的内容可跨会话召回。"""

import re
from uuid import UUID

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response

from knowledge_qa.business.long_memory import Note, SaveNote, split_note
from knowledge_qa.business.planning import METRICS

router = APIRouter(prefix="/business/memories", tags=["个人记忆"])


@router.get("")
def list_notes(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.notebook.items()


@router.post("", status_code=201)
def create_note(request: Request, body: SaveNote):
    return request.app.state.notebook.save(body)


@router.put("/{key}")
def edit_note(request: Request, key: str, body: SaveNote):
    return request.app.state.notebook.save(body, key)


@router.delete("/{key}", status_code=204)
def remove_note(request: Request, key: str, version: int = Query(ge=1)):
    request.app.state.notebook.forget(key, version)


@router.delete("/candidates/{candidate}", status_code=204)
def skip_candidate(request: Request, candidate: str):
    request.app.state.notebook.skip(candidate)


@router.post("/tasks/{task_id}/{run_id}")
def task_experience(request: Request, task_id: str, run_id: str):
    """只从已执行的节点提取做法，不复制原始任务、数据、金额和审批结果。"""
    app = request.app.state
    run = app.tasks.execution(task_id, run_id)
    snap = run["snapshot"]
    if run["status"] != "success" or snap.get("trial") is not None or snap.get("missing"):
        raise HTTPException(409, "请先完成本轮任务并确认试算。")
    done = [e for e in run["events"] if e["state"] == "done"]
    roles = {e.get("agent") for e in done}
    route = snap["route"]
    if route == "经营分析":
        metrics = [m for m in snap.get("metrics", []) if METRICS.fullmatch(m)]
        group = (snap.get("analysis") or {}).get("group_by")
        dimension = "按" + group + "分组" if group in {"月份", "区域", "部门"} else "确认分组口径"
        text = "经营分析时，先确认订单范围，" + dimension + "后核对" + ("、".join(metrics) or "核心指标")
        if any(e["node"] in {"risk", "order_check"} for e in done):
            text += "，并单独核查异常订单"
    elif "guide" in roles:
        text = f"办理{route}时，先核对制度，再检查所需材料与审批路径，提交前人工复核"
    else:
        text = "服务咨询时，先确认问题类别与适用范围，核对办理渠道与所需材料"
    return app.notebook.propose(
        Note(kind="experience", title=route + "经验", text=text + "。"), f"协作 · 第 {snap['turn']} 轮"
    )


@router.post("/conversations/{conversation_id}/{version}")
def question_fact(request: Request, conversation_id: UUID, version: int = Path(ge=1, lt=2**63 - 1)):
    """用户主动从旧提问中提取，只读取该版用户原话，不读取模型结论。"""
    app = request.app.state
    chat = app.conversations.get(conversation_id, before=version + 1)
    if not chat or not chat.turns or (chat.turns[-1].response.memory or {}).get("version") != version:
        raise HTTPException(404, "找不到这轮提问，请刷新会话。")
    question = chat.turns[-1].question
    if re.search(r"假如|如果|假设|转述|代问|同事说|例如|这次|[「“《]", question):
        return []
    for clause in re.split(r"[，,。；;\n]", question):
        _, note = split_note(clause.strip())
        if note and note.kind == "fact":
            return app.notebook.propose(
                note, f"知识问答 · 第 {chat.turns[-1].memory.get('turn', version)} 轮"
            )
    return []
