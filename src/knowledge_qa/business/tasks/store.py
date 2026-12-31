"""本机任务账本。会话库共享连接路径，写事务不跨模型调用。"""

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from uuid import uuid4

from fastapi import HTTPException

from knowledge_qa.business.tickets import Draft

CONFLICT = "任务已更新，请重新载入后核对当前条件。"


def dump(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def now():
    return datetime.now(UTC).isoformat(timespec="microseconds")


def check_version(item, version):
    if item["version"] != version:
        raise HTTPException(409, CONFLICT)


class TaskStore:
    """启动时初始化新增表。单进程退出时尚在运行的节点不自动重发。"""

    def __init__(self, path):
        self.path = path
        with self.connect() as db:
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS work_tasks(
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, route TEXT NOT NULL, version INTEGER NOT NULL,
                    state TEXT NOT NULL, snapshot TEXT NOT NULL, run_id TEXT NOT NULL,
                    ticket TEXT, submission TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS work_recent ON work_tasks(updated_at DESC);
                CREATE TABLE IF NOT EXISTS work_runs(
                    id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES work_tasks(id) ON DELETE CASCADE,
                    version INTEGER NOT NULL, message TEXT NOT NULL, operation TEXT NOT NULL, status TEXT NOT NULL,
                    snapshot TEXT NOT NULL, started_at TEXT NOT NULL, UNIQUE(task_id,version)
                );
                CREATE TABLE IF NOT EXISTS work_events(
                    run_id TEXT NOT NULL REFERENCES work_runs(id) ON DELETE CASCADE, seq INTEGER NOT NULL,
                    payload TEXT NOT NULL, PRIMARY KEY(run_id,seq)
                );
                CREATE TABLE IF NOT EXISTS work_views(
                    area TEXT NOT NULL, item TEXT NOT NULL, payload TEXT NOT NULL, updated_at TEXT NOT NULL,
                    PRIMARY KEY(area,item)
                );
                COMMIT;
            """)
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE work_tasks SET state='interrupted' WHERE state='running'")
            db.execute("UPDATE work_runs SET status='interrupted' WHERE status='running'")

    @contextmanager
    def connect(self, write=False):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    @staticmethod
    def _task(db, task_id):
        row = db.execute("SELECT * FROM work_tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "找不到这项任务。")
        task = dict(row)
        task["snapshot"] = json.loads(task["snapshot"])
        if task["submission"]:
            task["submission"] = json.loads(task["submission"])
        return task

    def recent(self):
        with self.connect() as db:
            return [
                dict(r)
                for r in db.execute("""SELECT id,title,route,version,state,updated_at,ticket
                FROM work_tasks ORDER BY updated_at DESC LIMIT 100""")
            ]

    def get(self, task_id, detail=False):
        with self.connect() as db:
            task = self._task(db, task_id)
            if detail:
                task["runs"] = [
                    dict(row)
                    for row in db.execute(
                        """
                    SELECT id,version,message,operation,status,started_at,
                      (SELECT json_extract(payload,'$.summary') FROM work_events
                       WHERE run_id=work_runs.id AND json_extract(payload,'$.node') IN ('review','answer','run')
                          AND json_extract(payload,'$.state') IN ('done','error')
                       ORDER BY seq DESC LIMIT 1) AS summary
                    FROM work_runs WHERE task_id=? ORDER BY version""",
                        (task_id,),
                    )
                ]
                task["events"] = self._events(db, task["run_id"])
            return task

    @staticmethod
    def _events(db, run_id, after=0):
        return [
            json.loads(r[0])
            for r in db.execute(
                "SELECT payload FROM work_events WHERE run_id=? AND seq>? ORDER BY seq", (run_id, after)
            )
        ]

    def execution(self, task_id, run_id, after=0):
        with self.connect() as db:
            row = db.execute("SELECT * FROM work_runs WHERE task_id=? AND id=?", (task_id, run_id)).fetchone()
            if not row:
                raise HTTPException(404, "这次执行已不存在。")
            return {
                **dict(row),
                "snapshot": json.loads(row["snapshot"]),
                "events": self._events(db, run_id, after),
            }

    def start(self, previous, snapshot, message, operation):
        id_ = previous["id"] if previous else uuid4().hex
        run_id = uuid4().hex
        version = previous["version"] + 1 if previous else 1
        timestamp = now()
        with self.connect(True) as db:
            if previous:
                old = self._task(db, id_)
                check_version(old, previous["version"])
                if old["state"] in ("running", "submitting", "done", "cancelled"):
                    raise HTTPException(409, "当前状态不能继续，请核对所选任务。")
                db.execute(
                    """UPDATE work_tasks SET version=?,snapshot=?,run_id=?,state='running',
                    updated_at=? WHERE id=?""",
                    (version, dump(snapshot), run_id, timestamp, id_),
                )
            else:
                db.execute(
                    """INSERT INTO work_tasks(id,title,route,version,state,snapshot,run_id,created_at,updated_at)
                    VALUES (?,?,?,1,'running',?,?,?,?)""",
                    (id_, message[:64], snapshot["route"], dump(snapshot), run_id, timestamp, timestamp),
                )
            db.execute(
                "INSERT INTO work_runs VALUES (?,?,?,?,?,'running',?,?)",
                (run_id, id_, version, message, operation, dump(snapshot), timestamp),
            )
            return self._task(db, id_)

    def record(self, task, event, result_state=None):
        """在同一个事务写快照、进度和终态。运行标识与版本同时匹配才接受结果。"""
        with self.connect(True) as db:
            run_id = task["run_id"]
            snapshot = task["snapshot"]
            state = result_state or "running"
            changed = db.execute(
                """UPDATE work_tasks SET route=?,state=?,snapshot=?,updated_at=?
                WHERE id=? AND run_id=? AND version=? AND state='running'""",
                (snapshot["route"], state, dump(snapshot), now(), task["id"], run_id, task["version"]),
            ).rowcount
            if not changed:
                return False
            status = "success" if state in ("needs_input", "ready", "preview", "answered") else state
            db.execute(
                "UPDATE work_runs SET status=?,snapshot=? WHERE id=?", (status, dump(snapshot), run_id)
            )
            seq = db.execute(
                "SELECT COALESCE(MAX(seq),0)+1 FROM work_events WHERE run_id=?", (run_id,)
            ).fetchone()[0]
            persisted = {**event, "run": run_id, "seq": seq, "version": task["version"]}
            db.execute("INSERT INTO work_events VALUES(?,?,?)", (run_id, seq, dump(persisted)))
            return True

    def stop(self, task_id, version, state):
        with self.connect(True) as db:
            old = self._task(db, task_id)
            check_version(old, version)
            if old["state"] in ("done", "cancelled", "submitting") or (
                state == "paused" and old["state"] != "running"
            ):
                raise HTTPException(409, "任务状态已变化，请刷新。")
            db.execute(
                "UPDATE work_tasks SET state=?,version=version+1,updated_at=? WHERE id=?",
                (state, now(), task_id),
            )
            db.execute(
                "UPDATE work_runs SET status=? WHERE id=? AND status='running'", (state, old["run_id"])
            )
            return self._task(db, task_id)

    def remove(self, task_id, version):
        with self.connect(True) as db:
            task = self._task(db, task_id)
            check_version(task, version)
            if task["state"] in ("running", "submitting"):
                raise HTTPException(409, "请等待运行结束或暂停后再删除。")
            runs = [r[0] for r in db.execute("SELECT id FROM work_runs WHERE task_id=?", (task_id,))]
            db.execute("DELETE FROM work_tasks WHERE id=?", (task_id,))
            return runs

    def reserve_submission(self, task_id, version, draft: Draft):
        """冻结用户确认的内容。确认期间不接受新条件，失败后仅允许重试同一版本、同一草稿。"""
        with self.connect(True) as db:
            task = self._task(db, task_id)
            check_version(task, version)
            if task["state"] not in ("ready", "done", "submitting"):
                raise HTTPException(409, "仅已复核的正式草稿可以提交。")
            recorded = task["submission"]
            if recorded and recorded != draft.model_dump():
                raise HTTPException(409, "本次确认的内容已锁定，请先查看提交结果。")
            if not recorded:
                db.execute(
                    """UPDATE work_tasks SET submission=?,state='submitting',updated_at=? WHERE id=?""",
                    (draft.model_dump_json(), now(), task_id),
                )
            return f"task:{task_id}:{version}"

    def link(self, task_id, version, ticket_id):
        with self.connect(True) as db:
            db.execute(
                """UPDATE work_tasks SET ticket=?,state='done',updated_at=?
                 WHERE id=? AND version=? AND state='submitting'""",
                (ticket_id, now(), task_id, version),
            )

    def reconcile(self, tickets):
        with self.connect() as db:
            rows = db.execute("SELECT id,version FROM work_tasks WHERE state='submitting'").fetchall()
        for task_id, version in rows:
            receipt = tickets.receipt(f"task:{task_id}:{version}")
            if receipt:
                self.link(task_id, version, receipt.id)

    def save_view(self, area, item, payload):
        """仅由业务端传入经过筛选的可恢复字段。"""
        with self.connect(True) as db:
            db.execute(
                "INSERT OR REPLACE INTO work_views VALUES(?,?,?,?)", (area, item, dump(payload), now())
            )

    def views(self, area):
        with self.connect() as db:
            return [
                {"id": r["item"], "updated_at": r["updated_at"], **json.loads(r["payload"])}
                for r in db.execute(
                    "SELECT * FROM work_views WHERE area=? ORDER BY updated_at DESC LIMIT 50", (area,)
                )
            ]

    def view(self, area, item):
        with self.connect() as db:
            row = db.execute(
                "SELECT payload FROM work_views WHERE area=? AND item=?", (area, item)
            ).fetchone()
            if not row:
                raise HTTPException(404, "这条暂存记录已不存在，请刷新。")
            return json.loads(row[0])

    def forget_view(self, area, item):
        with self.connect(True) as db:
            db.execute("DELETE FROM work_views WHERE area=? AND item=?", (area, item))
