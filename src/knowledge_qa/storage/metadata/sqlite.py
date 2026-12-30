"""每次操作使用独立连接；模型调用期间不持有数据库事务。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import UUID, uuid4

from knowledge_qa.schemas.conversation import (
    ContextState,
    Conversation,
    ConversationSummary,
    ConversationTurn,
)


class ConversationConflict(Exception):
    pass


class ConversationStore:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY,
                    version INTEGER NOT NULL DEFAULT 0,
                    context TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS conversation_turns (
                    conversation_id TEXT NOT NULL REFERENCES conversations(id),
                    version INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (conversation_id, version)
                );
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(conversations)")}
            for name, definition in (("archived", "INTEGER NOT NULL DEFAULT 0"),
                                     ("created_at", "TEXT NOT NULL DEFAULT ''"),
                                     ("updated_at", "TEXT NOT NULL DEFAULT ''")):
                if name not in columns:
                    db.execute(f"ALTER TABLE conversations ADD COLUMN {name} {definition}")
            db.execute("""UPDATE conversations SET created_at = coalesce(
                (SELECT strftime('%Y-%m-%dT%H:%M:%fZ', min(created_at)) FROM conversation_turns WHERE conversation_id = conversations.id),
                strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) WHERE created_at = ''""")
            db.execute("""UPDATE conversations SET updated_at = coalesce(
                (SELECT strftime('%Y-%m-%dT%H:%M:%fZ', max(created_at)) FROM conversation_turns WHERE conversation_id = conversations.id),
                created_at) WHERE updated_at = ''""")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def create(self) -> Conversation:
        conversation = Conversation(conversation_id=uuid4())
        with closing(self.connect()) as db, db:
            db.execute("""INSERT INTO conversations (id, context, created_at, updated_at)
                          VALUES (?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))""",
                       (str(conversation.conversation_id), conversation.context.model_dump_json()))
        return self.get(conversation.conversation_id)

    def get(self, conversation_id: UUID, before: int | None = None) -> Conversation | None:
        with closing(self.connect()) as db, db:
            # 同一读事务中的状态和消息必须属于同一版本。
            db.execute("BEGIN")
            row = db.execute("SELECT version, context, archived, created_at, updated_at FROM conversations WHERE id = ?",
                             (str(conversation_id),)).fetchone()
            if row is None:
                return None
            count = db.execute("SELECT count(*) FROM conversation_turns WHERE conversation_id=?",
                               (str(conversation_id),)).fetchone()[0]
            turns = db.execute("""SELECT payload,version FROM conversation_turns WHERE conversation_id = ?
                                  AND version < ? ORDER BY version DESC LIMIT 21""",
                                  (str(conversation_id),before or 2**63-1)).fetchall()
        return Conversation(conversation_id=conversation_id, version=row[0],
                            context=ContextState.model_validate_json(row[1]),
                            archived=bool(row[2]), created_at=row[3], updated_at=row[4],
                            turn_count=count, older_before=turns[19][1] if len(turns)>20 else None,
                            turns=[ConversationTurn.model_validate_json(t[0]) for t in reversed(turns[:20])])

    def list(self, *, archived: bool = False) -> list[ConversationSummary]:
        """作用：按最近更新时间列出会话摘要；参数：archived 为归档筛选；返回：首问标题与轮数。"""
        with closing(self.connect()) as db:
            rows = db.execute("""SELECT c.id, c.archived, c.created_at, c.updated_at,
                (SELECT count(*) FROM conversation_turns WHERE conversation_id = c.id),
                (SELECT payload FROM conversation_turns WHERE conversation_id = c.id ORDER BY version LIMIT 1)
                FROM conversations c WHERE archived = ? ORDER BY updated_at DESC, c.rowid DESC""", (int(archived),)).fetchall()
        return [ConversationSummary(conversation_id=row[0], archived=bool(row[1]), created_at=row[2], updated_at=row[3],
                                    turn_count=row[4], title=json.loads(row[5])["question"][:60] if row[5] else "新会话")
                for row in rows]

    def set_archived(self, conversation_id: UUID, archived: bool) -> Conversation | None:
        """作用：归档/恢复并使在途旧版本问答失效；参数：会话ID和状态；返回：更新后的会话或空。"""
        with closing(self.connect()) as db, db:
            db.execute("""UPDATE conversations SET archived = ?, version = version + 1,
                          updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ? AND archived != ?""",
                       (int(archived), str(conversation_id), int(archived)))
        return self.get(conversation_id)

    def delete(self, conversation_id: UUID) -> bool:
        """作用：事务内删除会话和全部消息；参数：会话ID；返回：会话是否存在并被删除。"""
        with closing(self.connect()) as db, db:
            db.execute("DELETE FROM conversation_turns WHERE conversation_id = ?", (str(conversation_id),))
            return bool(db.execute("DELETE FROM conversations WHERE id = ?", (str(conversation_id),)).rowcount)

    def delete_archived(self, conversation_ids: list[UUID]) -> bool:
        """作用：校验全部仍为归档后一次删除，避免误删已恢复会话；参数：ID列表；返回：是否全部成功。"""
        ids = list(dict.fromkeys(str(value) for value in conversation_ids))
        if not ids:
            return False
        placeholders = ",".join("?" for _ in ids)
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            count = db.execute(f"SELECT count(*) FROM conversations WHERE archived = 1 AND id IN ({placeholders})", ids).fetchone()[0]
            if count != len(ids):
                return False
            db.execute(f"DELETE FROM conversation_turns WHERE conversation_id IN ({placeholders})", ids)
            db.execute(f"DELETE FROM conversations WHERE id IN ({placeholders})", ids)
        return True

    def append(self, conversation: Conversation, context: ContextState, turn: ConversationTurn) -> None:
        with closing(self.connect()) as db, db:
            changed = db.execute("""UPDATE conversations SET version = version + 1, context = ?,
                                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                                    WHERE id = ? AND version = ? AND archived = 0""",
                                 (context.model_dump_json(), str(conversation.conversation_id),
                                  conversation.version)).rowcount
            if not changed:
                raise ConversationConflict()
            db.execute("INSERT INTO conversation_turns (conversation_id, version, payload) VALUES (?, ?, ?)",
                       (str(conversation.conversation_id), conversation.version + 1, turn.model_dump_json()))
