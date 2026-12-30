"""审单独立账本。OCR 调用先计数，人工确认与去重在同一个写事务里完成。"""

import json
import sqlite3
from collections import OrderedDict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from time import monotonic
from uuid import uuid4

CST = timezone(timedelta(hours=8))


class AuditError(Exception):
    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


def month():
    return datetime.now(CST).strftime("%Y-%m")


def identity(fields):
    # 普通票号可跨发票代码复用，数电票用完整 20 位号码。
    number = fields["number"].upper().replace(" ", "")
    code = fields["code"] if len(number) != 20 else ""
    return f"{code}:{number}" if number else ""


class Pending:
    """单进程临时区。只保存提取内容和待确认报告，不保存上传文件。"""

    def __init__(self):
        self.lock = Lock()
        self.items = OrderedDict()

    def add(self, value):
        with self.lock:
            now = monotonic()
            while self.items and (len(self.items) >= 64 or next(iter(self.items.values()))[0] <= now):
                self.items.popitem(last=False)
            key = uuid4().hex
            self.items[key] = (now + 3600, value)
            return key

    def get(self, key):
        with self.lock:
            expiry, value = self.items.get(key, (0, None))
            if monotonic() >= expiry:
                self.items.pop(key, None)
                raise AuditError("本次审单已过期或服务已重启，请重新加载单据。", 410)
            return value


class AuditStore:
    def __init__(self, path: Path):
        self.path = path
        self.documents = Pending()
        self.reports = Pending()
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS ocr_usage(
                    month TEXT PRIMARY KEY,
                    attempts INTEGER NOT NULL CHECK(attempts >= 0)
                );
                CREATE TABLE IF NOT EXISTS ocr_cache(
                    cache_key TEXT PRIMARY KEY,
                    result TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit_records(
                    id INTEGER PRIMARY KEY,
                    run_id TEXT NOT NULL UNIQUE,
                    digest TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    identity TEXT NOT NULL,
                    decision TEXT NOT NULL CHECK(decision IN ('通过','退回')),
                    note TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    report TEXT NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS audit_accepted_file
                    ON audit_records(digest) WHERE decision='通过';
                CREATE UNIQUE INDEX IF NOT EXISTS audit_accepted_number
                    ON audit_records(kind, identity) WHERE decision='通过' AND identity!='';
                COMMIT;
            """)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def usage(self):
        with closing(self.connect()) as db:
            row = db.execute("SELECT attempts FROM ocr_usage WHERE month=?", (month(),)).fetchone()
        return row[0] if row else 0

    def reserve(self, limit):
        if not limit:
            raise AuditError("本机未启用 OCR 用量，请手动填写。", 429)
        with closing(self.connect()) as db, db:
            cursor = db.execute(
                """
                INSERT INTO ocr_usage(month,attempts) VALUES(?,1)
                ON CONFLICT(month) DO UPDATE SET attempts=attempts+1 WHERE attempts < ?
            """,
                (month(), limit),
            )
            if not cursor.rowcount:
                raise AuditError("本月 OCR 已达本机上限，未向百度发起请求。请手动填写。", 429)

    def cached(self, key):
        with closing(self.connect()) as db:
            row = db.execute("SELECT result FROM ocr_cache WHERE cache_key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def cache(self, key, value):
        with closing(self.connect()) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO ocr_cache VALUES (?,?)", (key, json.dumps(value, ensure_ascii=False))
            )

    def previous(self, doc, fields):
        number = identity(fields)
        with closing(self.connect()) as db:
            row = db.execute(
                """
                SELECT id FROM audit_records WHERE decision='通过' AND
                (digest=? OR (kind=? AND identity=? AND identity!='')) LIMIT 1
            """,
                (doc["digest"], doc["kind"], number),
            ).fetchone()
        return row[0] if row else None

    def decide(self, run_id, decision, note):
        report = self.reports.get(run_id)
        if decision == "通过" and not report["can_approve"]:
            raise AuditError("仍有待处理的风险，请更正后重新审单或退回。", 409)
        if decision == "退回" and not note:
            raise AuditError("请写明退回原因。")
        try:
            with closing(self.connect()) as db, db:
                # 两个窗口即使同时完成复核，唯一索引也只允许其中一个入账。
                cursor = db.execute(
                    """
                    INSERT INTO audit_records(run_id,digest,kind,identity,decision,note,created_at,report)
                    VALUES(?,?,?,?,?,?,?,?)
                """,
                    (
                        run_id,
                        report["digest"],
                        report["kind"],
                        identity(report["fields"]),
                        decision,
                        note,
                        datetime.now(CST).isoformat(timespec="seconds"),
                        json.dumps(report, ensure_ascii=False),
                    ),
                )
                record_id = cursor.lastrowid
        except sqlite3.IntegrityError:
            raise AuditError("该报告已处理，或相同单据已通过。请查看审单记录。", 409) from None
        return self.read(record_id)

    def read(self, record_id):
        with closing(self.connect()) as db:
            row = db.execute(
                """SELECT id,run_id,decision,note,created_at,report FROM audit_records
                                WHERE id=?""",
                (record_id,),
            ).fetchone()
        if row is None:
            raise AuditError("未找到这条审单记录。", 404)
        return {**dict(row), "report": json.loads(row["report"])}

    def check_run(self, run_id):
        with closing(self.connect()) as db:
            if db.execute("SELECT 1 FROM audit_records WHERE run_id=?", (run_id,)).fetchone():
                return
        self.reports.get(run_id)

    def history(self, before: int):
        with closing(self.connect()) as db:
            rows = db.execute(
                """
                SELECT id,kind,decision,created_at,json_extract(report,'$.fields.number') AS number,
                       json_extract(report,'$.fields.claim') AS amount, json_extract(report,'$.sample') AS sample
                FROM audit_records WHERE id<? ORDER BY id DESC LIMIT 20
            """,
                (before,),
            ).fetchall()
            return [dict(row) for row in rows]
