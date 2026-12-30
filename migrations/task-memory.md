# 对话记忆与协作任务的增量升级

本机单用户、单进程使用。服务启动入口为 [main.py](../src/knowledge_qa/main.py)。默认会话库是 `data/conversations.sqlite3`，另两个文件与 `CONVERSATION_DB` 同目录。不同实例须分目录，指向同一目录的多个进程不能隔离用户，也可能将其他实例的执行误判为中断。

## 升级顺序

1. 核对服务的实际配置、进程及数据目录。确认三个库文件互不重合，先检查 `sqlite_schema`、`PRAGMA user_version`、完整性和外键。当前机制依据对象是否存在初始化，不使用迁移版本表。等待提交和运行结束，停写后备份三库。
2. [ConversationStore](../src/knowledge_qa/storage/metadata/sqlite.py) 初始化既有会话结构。新一轮的记忆摘要随消息 JSON 保存。旧消息缺少摘要时使用默认值，无需重写原始 JSON。
3. [TicketStore](../src/knowledge_qa/business/tickets.py) 在工单及事件表后创建 `ticket_receipts`。[AuditStore](../src/knowledge_qa/business/audit/store.py) 保留原有审单表和索引。
4. [Preferences](../src/knowledge_qa/business/preferences.py) 和 [TaskStore](../src/knowledge_qa/business/tasks/store.py) 在会话库内建立下表。使用 `CREATE ... IF NOT EXISTS`，写事务内不等待外部模型或 OCR。重复启动不重建旧表或回填业务数据。
5. 首次提供服务前，把上个进程遗留的 `running` 任务和执行标记为 `interrupted`。若 `submitting` 已有服务台回执，补齐工单号。没有回执时保留锁定的原稿，用户核对后可重试。没有自动重发模型、OCR 或工单请求。

| 对象 | 约束和用途 |
| --- | --- |
| `work_tasks`、`work_recent` | 任务主键、版本、状态、当前执行、最新快照及提交关联。索引按最后更新时间倒序。 |
| `work_runs` | 关联任务，每对任务与执行版本唯一。存本轮业务输入和执行状态。 |
| `work_events` | 执行标识和事件序号组成联合主键。删除任务时执行及事件按外键级联删除，独立工单不会随之删除。 |
| `work_views` | 模块和记录标识组成联合主键。可选保存分析条件或审单字段，包含文件指纹，不保存上传原件。 |
| `personal_preferences` | 每个偏好名一行，记录确认值、来源、版本及启用状态。删除后值和来源清空，保留递增版本，防止旧客户端误写。 |
| `ticket_receipts`（服务台库） | 提交编号是主键，工单号唯一并引用工单。手动草稿用 UUID，协作任务用任务标识和版本，审单用复核运行标识。旧工单无需生成虚构回执。 |

任务写入和服务台写入分属不同 SQLite 文件。先在任务库锁定确认内容，再在服务台库以单个事务写入工单、首条事件和回执，最后回写任务。崩溃恢复依赖回执核对。备份需覆盖整个目录下的三库，单独回退某一个文件可能破坏这种关联。

## 备份与隔离恢复

下例适用于三库都已存在的 macOS / Linux 开发实例。在根目录使用项目虚拟环境，保持三个库停止写入。SQLite 的在线备份 API 会读取已提交的 WAL 内容。例子要求新目录，不会覆盖已有备份。备份包含敏感内容，应仅放在受保护的本机目录。

```sh
umask 077
export DB_TARGET="runtime/backup-$(date +%Y%m%d-%H%M%S)"
.venv/bin/python - <<'PY'
from contextlib import closing
from pathlib import Path
import os
import sqlite3
from knowledge_qa.core.settings import Settings

main = Settings().conversation_db.resolve()
source = Path(os.environ.get("DB_SOURCE", main.parent)).resolve()
target = Path(os.environ["DB_TARGET"]).resolve()
names = (main.name, "service-desk.sqlite3", "document-audit.sqlite3")
paths = [source / name for name in names]
if len({p.resolve() for p in paths}) != 3 or not all(p.is_file() for p in paths):
    raise SystemExit("请核对源目录和三个库名")
target.mkdir(mode=0o700, parents=True, exist_ok=False)
for p in paths:
    with closing(sqlite3.connect(p.as_uri() + "?mode=ro", uri=True)) as db:
        with closing(sqlite3.connect(target / p.name)) as dest:
            db.backup(dest)
            if dest.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise SystemExit("完整性检查失败")
            if dest.execute("PRAGMA foreign_key_check").fetchall():
                raise SystemExit("外键异常")
            print(p.name, "OK")
PY
```

若升级后需要回退，先停止写入，另存当前三库并保留新产生的记录。将 `DB_SOURCE` 设为升级前的已核验备份目录，`DB_TARGET` 设为新的隔离目录，执行上面的 Python 部分。只对新副本使用对应版本的服务和 `CONVERSATION_DB`，并显式配置隔离的 `CHROMA_DIR` 和 `RAW_DATA_DIR`。核对版本差异、工单编号、OCR 计数和后续新增记录。未经单独授权不覆盖原库，不执行删表操作。旧版不能展示新的任务、偏好和回执。

## 验证

- 重启两次，检查原表定义、历史行、会话 JSON、工单版本、审单记录和 OCR 用量。三个库均应通过完整性和外键检查，新增对象与上表一致。
- 通过 `GET /business/tasks`、`GET /business/preferences`、`GET /business/views/analysis`、`GET /business/views/audit` 与工单、会话、审单接口核对读取。只在独立副本演练写入、重复确认、异常中断和恢复。
- 执行 `.venv/bin/python -m pytest -q tests/integration/test_memory_boundaries.py tests/integration/test_task_memory.py`。集成测试在隔离目录建立带历史问答、工单的旧库，重复启动后校验旧内容及新写入，并覆盖回执补链、并发冲突和跨任务隔离。
