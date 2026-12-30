# 本机审单库

服务启动时，`src/knowledge_qa/main.py` 在 `CONVERSATION_DB` 同目录初始化 `document-audit.sqlite3`。默认目录为 `data/`。启动前检查会话、工单、审单三个路径互不重合。应用只适合本机单用户、单进程，每个实例要使用自己的目录。

## 结构与兼容性

`src/knowledge_qa/business/audit/store.py` 的 `AuditStore` 延用服务台的启动初始化方式。新库使用 WAL 和一个短写事务，先建三张表，再建审单唯一索引。所有建表和建索引语句使用 `IF NOT EXISTS`。本次没有旧数据回填，也不修改会话或工单表。

| 表 | 内容 | 写入时机 |
| --- | --- | --- |
| `ocr_usage` | 北京时间自然月、尝试次数 | 每次外发前，按上限原子递增。网络失败和无效结果也占本机额度。 |
| `ocr_cache` | 文件摘要、接口和页码组成的键，以及提取结果 | 仅缓存成功识别的文字。发票保留选定字段，通用接口可能保留整页文字。 |
| `audit_records` | 运行标识、文件摘要、单据类型及编号、核对证据、字段修订和人工意见 | 仅明确确认通过或退回时。每个运行标识只能处理一次。 |

两个部分唯一索引 `audit_accepted_file` 和 `audit_accepted_number` 分别约束已通过记录的文件摘要、同类单据编号。重复请求和并发冲突返回 HTTP 409。退回记录不阻止修订后重审。审批前的单据数据和报告各保留最多 64 个，进程内有效期一小时。重启后未确认报告失效。

用户明确暂存时，会话库 `work_views` 独立保存人工核对字段和原件摘要。过期后需重选原件并重新审单。由审单生成的工单按运行标识在服务台库关联。三个库的备份与恢复见[增量升级说明](task-memory.md)。

本机库包含敏感文本，未做应用层加密或自动清除。请限制目录访问，使用模拟或已获准的资料。知识库检索不会读这些表。

## 校验与备份

`uv run --locked --extra dev python -m pytest -q tests/integration/test_document_audit.py` 在临时库覆盖重复初始化、用量上限、缓存复用、并发冲突和库隔离。下列命令以只读方式打开实际配置的审单库，验证表、索引和完整性，并在同目录创建新的带时间戳备份。备份也含敏感文本。

```sh
.venv/bin/python - <<'PY'
import sqlite3
from contextlib import closing
from datetime import datetime
from knowledge_qa.core.settings import Settings
path = Settings().conversation_db.with_name("document-audit.sqlite3")
backup = path.with_name("audit-backup-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".sqlite3")
with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as db:
    assert db.execute("pragma integrity_check").fetchall() == [("ok",)]
    assert not db.execute("pragma foreign_key_check").fetchall()
    assert {r[0] for r in db.execute("select name from sqlite_master where type='table'")} >= {"ocr_usage","ocr_cache","audit_records"}
    assert {r[1] for r in db.execute("pragma index_list(audit_records)") if r[2] and r[4]} >= {"audit_accepted_file","audit_accepted_number"}
    backup.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(backup)) as out:
        db.backup(out)
        assert out.execute("pragma integrity_check").fetchall() == [("ok",)]
    print("ok",backup.name)
PY
```

回退代码只需停服并保留此独立库和同名 WAL、SHM 文件。旧版应用不会访问它。恢复备份前先停服，核实备份时间及之后新增的人工记录和额度变化。取得针对恢复的授权后，将当前库及其附属文件完整另存，再把已校验备份复制到空出的原路径。重启核对记录与月计数，确认云端剩余额度之前可设置 `BAIDU_OCR_MONTHLY_LIMIT=0`。
