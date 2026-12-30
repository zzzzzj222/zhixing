"""本地服务台。咨询阶段只读示例原文，提交后按事件顺序追踪处理进度。"""

import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from knowledge_qa.core.settings import ROOT
from knowledge_qa.ingestion.parsers.documents import parse_document

Department = Literal["综合服务台", "IT", "行政", "人事", "财务"]
Status = Literal["待处理", "处理中", "已解决"]
NEXT_STATUS = {"待处理": "处理中", "处理中": "已解决", "已解决": "待处理"}


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Inquiry(Input):
    question: str = Field(min_length=1, max_length=4000)


class Draft(Input):
    title: str = Field(min_length=1, max_length=120)
    department: Department
    description: str = Field(min_length=1, max_length=4000)


class Transition(Input):
    status: Status
    version: int = Field(strict=True, ge=1)
    note: str = Field(min_length=1, max_length=1000)


class Event(BaseModel):
    status: Status
    note: str
    created_at: str


class Ticket(Draft):
    id: str
    status: Status
    version: int
    created_at: str
    updated_at: str
    events: list[Event]


class Evidence(BaseModel):
    filename: str
    location: str
    text: str


class Suggestion(BaseModel):
    title: str
    department: Department
    answer: str
    sources: list[Evidence]


# 每个主题下必须同时命中事项和诉求。锚点仅用于查找，返回的内容直接截自原文。
_EQUIPMENT = "设备申领制度.docx"
_EXPENSES = "费用报销办理流程.docx"
_TRAVEL = "差旅报销制度.docx"
_DEVICES = "电脑|主机|设备|显示器|笔记本|打印机|键盘|鼠标"
_RULES = (
    (_DEVICES, "离职|归还|交还|退还|交回|还给", "行政", _EQUIPMENT, ("应在最后工作日前", "人力资源部凭行政部")),
    (_DEVICES, "谁审批|谁签批|审批权限", "行政", _EQUIPMENT, ("单次申领金额超过10000元",)),
    (_DEVICES, "新员工|刚入职|新入职|申领标准|申请标准|申请条件|配发|配电脑", "行政", _EQUIPMENT, ("新员工入职，且岗位配置标准内尚无对应设备", "填写《设备申领单》")),
    (_DEVICES, "丢失|遗失|被盗|丢了", "行政", _EQUIPMENT, ("发现后立即报告行政部",)),
    (_DEVICES, "报修|故障|坏了|维修|不开机|无法开机|开不了机|黑屏|损坏", "行政",
     _EQUIPMENT, ("应在发现故障后", "行政部在收到报修后")),
    (_DEVICES, "申请|申领|领用|如何领|怎么领", "行政", _EQUIPMENT, ("填写《设备申领单》",)),
    ("发票|票据", "丢失|丢了|遗失|找不到", "财务", _EXPENSES, ("票据丢失的处理分",)),
    ("报销", "退回|驳回", "财务", _EXPENSES, ("报销单在任一节点被退回",)),
    ("报销", "不齐|不全|补齐|补交|补充|缺少|缺了", "财务", "新员工资料指引.txt", ("报销材料不全时",)),
    ("报销", "付款|支付|到账|打款", "财务", _EXPENSES, ("时限：每月 25 日至 28 日",)),
    ("境外|国外|出国|港澳台", "报销|借款核销", "财务", _TRAVEL, ("境外差旅结束后",)),
    ("差旅|出差", "借款.*核销|核销.*借款", "财务", _TRAVEL, ("10个工作日内办理报销核销手续",)),
    ("差旅|出差", "报销.*(期限|几天|多久|时间|时限|过期|逾期|多少天)|(几天|多久|何时|多少天).*报销", "财务",
     _TRAVEL, ("15个工作日内提交报销申请",)),
    ("出差", "申请|事前审批", "财务", _TRAVEL, ("员工出差前应在公司办公系统",)),
    ("报销", "窗口|申报时间|提交时间|几号|哪天|何时提交|什么时候提交", "财务", _EXPENSES, ("时限：每月 1 日至 10 日",)),
    ("职级", "变动|变更|调整|更新|维护|同步", "人事", _TRAVEL, ("人力资源部负责维护并公布",)),
)
_ROUTING = (
    ("网络|密码|登录|账号|帐号|邮箱|无法访问|系统故障|软件|权限|vpn|wi-?fi", "IT"),
    ("报销|发票|借款|费用|打款|差旅|出差|付款", "财务"),
    (_DEVICES + "|报修|办公用品|门禁|工位|会议室", "行政"),
    ("入职|离职|请假|考勤|职级|薪酬|工资|年假|社保|公积金|人事|薪资", "人事"),
)


@lru_cache(maxsize=6)
def _read_sample(filename: str, content: bytes) -> tuple[Evidence, ...]:
    return tuple(
        Evidence(filename=filename, location=" · ".join(filter(None, (chunk.heading, unit.location))), text=line)
        for chunk in parse_document(filename, content)
        for unit in chunk.units
        for line in unit.text.splitlines() if line
    )


def triage(question: str) -> Suggestion:
    title = " ".join(question.split())[:60]
    normalized = re.sub(r"\s+", "", question.lower())
    department = next((team for pattern, team in _ROUTING if re.search(pattern, normalized)), "综合服务台")
    for topic, intent, team, filename, anchors in _RULES:
        if department == "IT":
            break
        if not re.search(topic, normalized) or not re.search(intent, normalized):
            continue
        department = team
        try:
            units = _read_sample(filename, (ROOT / "data/samples" / filename).read_bytes())
        except (OSError, ValueError):
            break
        matches = [[unit for unit in units if anchor in unit.text] for anchor in anchors]
        if any(len(group) != 1 for group in matches):
            break
        sources = [group[0] for group in matches]
        excerpts = [re.sub(r"^(?:（\d+）|时限：|提交申请。)+", "", source.text).removesuffix("审批权限如下：").rstrip("；。")
                    for source in sources]
        return Suggestion(title=title, department=department, sources=sources,
                          answer="根据模拟制度，" + "。".join(excerpts) + "。")
    return Suggestion(title=title, department=department, sources=[],
                      answer=f"示例制度中未找到足够依据。建议核对问题描述后，提交给{department}人工处理。")


class TicketConflict(Exception):
    """版本过期或目标状态不是允许的下一步。"""


class TicketStore:
    """工单内容与处理记录分开保存。最新事件的版本和状态即工单当前值。"""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS tickets (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                department TEXT NOT NULL,
                description TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS ticket_events (
                ticket_id INTEGER NOT NULL REFERENCES tickets(id),
                version INTEGER NOT NULL CHECK (version >= 1),
                status TEXT NOT NULL CHECK (status IN ('待处理', '处理中', '已解决')),
                note TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (ticket_id, version)
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS ticket_receipts (
                request_id TEXT PRIMARY KEY,
                ticket_id INTEGER NOT NULL UNIQUE REFERENCES tickets(id)
            )""")

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=5)
        db.execute("PRAGMA foreign_keys=ON")
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _record(db: sqlite3.Connection, number: int, version: int, status: Status, note: str) -> Ticket:
        now = datetime.now(UTC).isoformat(timespec="microseconds")
        db.execute("""INSERT INTO ticket_events (ticket_id,version,status,note,created_at)
                      VALUES (?,?,?,?,?)""", (number, version, status, note, now))
        return TicketStore._read(db, number)[0]

    @staticmethod
    def _read(db: sqlite3.Connection, number: int | None = None) -> list[Ticket]:
        # 同一次查询读取全部事件，避免列表中的状态与轨迹来自不同快照。
        sql = """SELECT t.*, e.version, e.status, e.note, e.created_at
                 FROM tickets t JOIN ticket_events e ON t.id = e.ticket_id"""
        if number is not None:
            sql += " WHERE t.id = ?"
        rows = db.execute(sql + " ORDER BY t.id, e.version", () if number is None else (number,))
        tickets = {}
        for row in rows:
            event = Event(status=row["status"], note=row["note"], created_at=row["created_at"])
            key = row["id"]
            if key not in tickets:
                tickets[key] = Ticket(id=f"SD-{key:06d}", title=row["title"], department=row["department"],
                                      description=row["description"], status=event.status, version=row["version"],
                                      created_at=event.created_at, updated_at=event.created_at, events=[])
            ticket = tickets[key]
            ticket.status, ticket.version, ticket.updated_at = event.status, row["version"], event.created_at
            ticket.events.append(event)
        return sorted(tickets.values(), key=lambda t: (t.updated_at, t.id), reverse=True)

    def list(self) -> list[Ticket]:
        with closing(self.connect()) as db:
            return self._read(db)

    def receipt(self, request_id: str) -> Ticket | None:
        with closing(self.connect()) as db:
            row = db.execute("SELECT ticket_id FROM ticket_receipts WHERE request_id=?", (request_id,)).fetchone()
            return self._read(db, row[0])[0] if row else None

    def create(self, draft: Draft, request_id: str | None = None) -> Ticket:
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if request_id:
                row = db.execute("SELECT ticket_id FROM ticket_receipts WHERE request_id=?", (request_id,)).fetchone()
                if row:
                    ticket = self._read(db, row[0])[0]
                    if any(getattr(ticket, key) != value for key, value in draft.model_dump().items()):
                        raise TicketConflict("该次确认已创建工单，内容与本次不同。请先核对原工单。")
                    return ticket
            created = db.execute("INSERT INTO tickets (title,department,description) VALUES (?,?,?)",
                                 (draft.title, draft.department, draft.description))
            if request_id:
                db.execute("INSERT INTO ticket_receipts VALUES (?,?)", (request_id, created.lastrowid))
            return self._record(db, created.lastrowid, 1, "待处理", "已提交工单")

    def transition(self, ticket_id: str, change: Transition) -> Ticket | None:
        number = int(ticket_id.removeprefix("SD-"))
        if ticket_id != f"SD-{number:06d}":
            return None
        with closing(self.connect()) as db, db:
            # 先取得写锁，再读取最新事件。并发提交相同版本时只有一条可以写入。
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("""SELECT version, status FROM ticket_events
                                    WHERE ticket_id=? ORDER BY version DESC LIMIT 1""", (number,)).fetchone()
            if current is None:
                return None
            if change.version != current["version"]:
                raise TicketConflict("该工单已更新，请刷新后重新操作。")
            if change.status != NEXT_STATUS[current["status"]]:
                raise TicketConflict("当前状态不支持此操作，请按顺序处理工单。")
            return self._record(db, number, change.version + 1, change.status, change.note)
