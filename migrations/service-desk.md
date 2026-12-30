# 本地服务台工单库

工单只用于本机单用户演示。FastAPI 在启动时根据 `CONVERSATION_DB` 所在目录创建独立文件 `service-desk.sqlite3`，默认位于 `data/`。不同实例如需隔离数据，请分别使用不同目录。旧版的会话数据库、上传目录和检索索引不受此次建表影响。

## 初始化

`src/knowledge_qa/business/tickets.py` 中的 `TicketStore` 沿用 SQLite 启动初始化方式。启用 WAL 后在一个写事务中依次创建 `tickets`、`ticket_events` 和 `ticket_receipts`，重复启动保留全部已有记录。工单以整数主键标识，接口用 `SD-000001` 格式显示。事件以工单 ID 和连续版本号作为联合主键，外键约束保证关联的工单存在。每次连接均启用外键检查。应用通过最后一条处理记录获取工单当前状态。

带确认编号的新工单在同一事务中写入回执。当前工单库与任务库之间涉及关联恢复，整组备份、校验及恢复见[增量升级说明](task-memory.md)。下文单库命令用于单独检查工单库。

咨询分流不会写库。提交工单时，工单正文和首条记录一起提交。后续处理在写锁内检查上一版本与目标状态，只追加一条事件，过期版本或跳过处理环节的请求会返回 HTTP 409。关闭后再次打开的工单回到待处理状态，保留原有轨迹。日期统一以 UTC 存储。该版本没有账号、租户及操作人身份管理，不能用于多人跨部门共用。

## 校验与恢复

使用 `python -m pytest -q tests/integration/test_service_desk.py` 在临时库验证首次创建、重复初始化、外键、事务失败回滚、并发版本冲突、重开与原有会话隔离。检查本机默认库可执行以下只读命令，正常结果为 `ok`、没有外键异常行、三张表均存在。

```sh
python - <<'PYCHECK'
import sqlite3
from contextlib import closing
from pathlib import Path

source = Path("data/service-desk.sqlite3").resolve().as_uri() + "?mode=ro"
with closing(sqlite3.connect(source, uri=True)) as db:
    print(db.execute("PRAGMA integrity_check").fetchall())
    print(db.execute("PRAGMA foreign_key_check").fetchall())
    print(db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall())
PYCHECK
```

首次新建的独立数据库没有需要迁移的旧工单。要回退应用，先停服务并保留工单库、WAL 及共享内存文件，旧版程序不会读取它们。数据库已有记录时，可用以下命令在受控目录生成一致性备份。将路径替换为实际目标目录并使用未占用的备份文件名。

```sh
python - <<'PYBACKUP'
import sqlite3
from contextlib import closing
from pathlib import Path

source = Path("data/service-desk.sqlite3").resolve().as_uri() + "?mode=ro"
backup = Path("data/service-desk.backup.sqlite3")
with closing(sqlite3.connect(source, uri=True)) as db:
    backup.touch(exist_ok=False)
    with closing(sqlite3.connect(backup)) as target:
        db.backup(target)
        print(target.execute("PRAGMA integrity_check").fetchall())
        print(target.execute("PRAGMA foreign_key_check").fetchall())
PYBACKUP
```

需要恢复时，先确认数据版本和受影响范围。停服后将当前数据库及同名 `-wal`、`-shm` 文件完整留存至独立目录，再将通过校验的备份复制到空出的原数据库路径，启动应用核对工单列表与各版本记录。在获得针对该恢复操作的明确授权前，禁止覆盖已有数据。
