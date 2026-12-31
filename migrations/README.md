# 业务数据库迁移

本机单进程版本由 FastAPI 在启动时按依赖顺序初始化 SQLite。当前不需要手动执行 SQL 或运行 Alembic。此目录只保存迁移说明，不存放数据库、索引或业务导出。

- [持续任务、执行事件、偏好、条件暂存和工单回执](task-memory.md)
- [LangGraph 检查点和本机个人记忆](long-memory.md)
- [服务台工单和处理事件](service-desk.md)
- [审单、识别缓存和用量](document-audit.md)
