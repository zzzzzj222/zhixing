import sqlite3

import pytest

from knowledge_qa.core.settings import ROOT, Settings
from knowledge_qa.schemas.conversation import ContextState, ConversationTurn, ResolvedContext
from knowledge_qa.schemas.rag import AskResponse
from knowledge_qa.storage.metadata.sqlite import ConversationConflict, ConversationStore


def turn(question="期限？"):
    return ConversationTurn(question=question, resolved_question=question,
                            response=AskResponse(answer="没有依据", answerable=False, sources=[]))


def test_database_path_wal_persistence_and_isolation(tmp_path):
    assert Settings(_env_file=None).conversation_db == ROOT / "data/conversations.sqlite3"
    path = tmp_path / "nested/conversations.sqlite3"
    store = ConversationStore(path)
    first, second = store.create(), store.create()
    context = ContextState(question="上海的C级标准？", conditions=["C级", "上海"])
    store.append(first, context, turn())
    reopened = ConversationStore(path)
    assert reopened.get(first.conversation_id).context == context
    assert reopened.get(first.conversation_id).version == 1
    assert reopened.get(second.conversation_id).turns == []
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_concurrent_update_rolls_back_and_does_not_overwrite(tmp_path):
    store = ConversationStore(tmp_path / "sessions.sqlite3")
    original = store.create()
    stale = store.get(original.conversation_id)
    store.append(original, ContextState(question="上海？"), turn("上海？"))
    with pytest.raises(ConversationConflict):
        store.append(stale, ContextState(question="北京？"), turn("北京？"))
    saved = store.get(original.conversation_id)
    assert saved.context.question == "上海？"
    assert len(saved.turns) == saved.version == 1


def test_history_read_is_bounded_but_old_turns_remain_on_disk(tmp_path):
    store = ConversationStore(tmp_path / "sessions.sqlite3")
    conversation = store.create()
    for index in range(23):
        store.append(conversation, ContextState(question=str(index)), turn(str(index)))
        conversation = store.get(conversation.conversation_id)
    assert [t.question for t in conversation.turns] == [str(i) for i in range(3, 23)]
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT count(*) FROM conversation_turns").fetchone()[0] == 23


def test_old_schema_migrates_without_losing_turns_and_migration_is_repeatable(tmp_path):
    from uuid import uuid4

    path = tmp_path / 'legacy.sqlite3'
    cid = uuid4()
    with sqlite3.connect(path) as db:
        db.executescript('''CREATE TABLE conversations(id TEXT PRIMARY KEY, version INTEGER NOT NULL DEFAULT 0, context TEXT NOT NULL);
            CREATE TABLE conversation_turns(conversation_id TEXT NOT NULL REFERENCES conversations(id), version INTEGER NOT NULL,
            payload TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(conversation_id,version));''')
        db.execute('INSERT INTO conversations VALUES (?,1,?)', (str(cid), ContextState(question='旧问题').model_dump_json()))
        db.execute('INSERT INTO conversation_turns VALUES (?,1,?,?)', (str(cid), turn('旧问题').model_dump_json(), '2025-01-02 03:04:05'))
    store = ConversationStore(path)
    old = store.get(cid)
    assert old.turns[0].question == '旧问题' and not old.archived and old.version == 1
    assert old.created_at == old.updated_at == '2025-01-02T03:04:05.000Z'
    assert store.list()[0].title == '旧问题' and store.list()[0].turn_count == 1
    assert ConversationStore(path).get(cid) == old


def test_archive_restore_and_delete_invalidate_inflight_answers(tmp_path):
    store = ConversationStore(tmp_path / 'sessions.sqlite3')
    original = store.create()
    store.append(original, ContextState(question='第一问'), turn('第一问'))
    active = store.get(original.conversation_id)
    archived = store.set_archived(original.conversation_id, True)
    assert archived.archived and len(archived.turns) == 1
    assert store.list() == [] and store.list(archived=True)[0].title == '第一问'
    with pytest.raises(ConversationConflict):
        store.append(active, ContextState(), turn())
    restored = store.set_archived(original.conversation_id, False)
    assert not restored.archived and restored.turns == active.turns
    with pytest.raises(ConversationConflict):
        store.append(active, ContextState(), turn())
    assert store.delete(restored.conversation_id)
    with pytest.raises(ConversationConflict):
        store.append(restored, ContextState(), turn())
    assert store.get(restored.conversation_id) is None
    with sqlite3.connect(store.path) as db:
        assert db.execute('SELECT count(*) FROM conversation_turns').fetchone()[0] == 0


def test_bulk_delete_only_archived_is_atomic_and_deduplicates_ids(tmp_path):
    store = ConversationStore(tmp_path / 'sessions.sqlite3')
    first, second = store.create(), store.create()
    for conversation in [first, second]:
        store.append(conversation, ContextState(), turn())
    store.set_archived(first.conversation_id, True)
    assert not store.delete_archived([first.conversation_id, second.conversation_id])
    assert store.get(first.conversation_id).turns and store.get(second.conversation_id).turns
    store.set_archived(second.conversation_id, True)
    assert store.delete_archived([first.conversation_id, first.conversation_id, second.conversation_id])
    assert store.list(archived=True) == [] and store.list() == []


@pytest.mark.parametrize("values", [{}, {"question": "a", "clarification": "b"},
                                    {"question": "a", "document_ids": ["d", "d"]}])
def test_resolution_rejects_ambiguous_or_duplicate_structure(values):
    with pytest.raises(ValueError):
        ResolvedContext(**values)
