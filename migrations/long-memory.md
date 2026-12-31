# LangGraph 检查点和本机个人记忆

应用仍按本机单进程运行。[memory_runtime](../src/knowledge_qa/main.py) 在会话库同目录创建独立的 `<会话库文件名>.memory.sqlite3`，首次创建文件权限为 0600。默认文件是 `data/conversations.sqlite3.memory.sqlite3`。旧业务库、知识库、服务台和审单库均无结构变更，无历史回填。

启动先执行 AsyncSqliteSaver.setup 初始化 checkpoints、writes，再执行 SqliteStore.setup 初始化 store 与版本表。Python SQLite 支持加载扩展时使用 sqlite-vec 建立 store_vectors 及 vector_migrations，否则用同一组本机向量计算相似度。重复启动沿用库内迁移记录。检查点和业务库分别提交，恢复时必须验证现有工作流结果。详见[恢复流程](../docs/architecture/dynamic-agents.md#状态回放与人工确认)。

首次安装无需备份空的新库。已有数据时，在升级前停止应用并用 SQLite 在线备份接口分别备份会话库和记忆库，保存为同一时间点的副本，核实两份副本的 `PRAGMA integrity_check`。回退到旧版代码时保留独立记忆库，旧版会忽略它。需要恢复数据时，停服后将两份备份恢复到空目录，保持文件名对应，并将 CONVERSATION_DB 指向恢复的会话库，启动后核对会话、任务、记忆版本和权限。确认恢复前保留原库及其 WAL 日志。

[专项集成测试](../tests/integration/test_long_memory.py) 在临时目录验证重复初始化、重启恢复、过期与遗忘、授权撤回和任务删除。业务确认状态以会话库为准，故障恢复不会自动调用外部服务。
