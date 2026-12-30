# 架构与模块边界

LangGraph 在应用内执行协作与审单任务。执行中重规划、资源预算与检查点见[动态智能体协作](dynamic-agents.md)。核查线、误追加、模型调用与对照结果见[V3 评测](../../eval/reports/replanning-v3-2026-12-30.md)。下文保留知识问答子系统的历史设计。

本阶段沿用原有目录。当前实现上传、解析、切块、向量入库、SQLite 会话上下文、模型检索规划、向量与 BM25 混合检索、本地重排、回答和来源引用。

## 当前依赖方向

```text
main → api → ingestion → parsers / chunking → embeddings / storage
           → qa → conversation / service → retrieval → embeddings / storage
                → providers/deepseek
                → storage/metadata/sqlite
core 与 schemas 提供配置和数据结构，不反向依赖 api。
```

`main.create_app` 在生命周期开始时构造 Settings、EmbeddingClient、VectorStore、DeepSeekClient、Reranker 和 ConversationStore，
挂到当前应用的 `app.state`。会话状态和消息保存在 SQLite；测试可传独立目录并替换模型调用。
同步文件处理和模型调用放在 FastAPI 的普通 `def` 路由中，由线程池处理，避免阻塞异步事件循环。

| 模块 | 当前唯一职责 |
| --- | --- |
| api | 请求校验、文件读取上限、HTTP 错误与响应 |
| core | 环境变量、路径和配置边界 |
| schemas | 文档信息、块、问题、回答、来源及会话状态结构 |
| ingestion | 格式解析、保留位置、切块、编排入库 |
| retrieval | 模型规划查询、问题编码、向量与 BM25+ 范围召回、RRF 融合和 Cross-Encoder 重排 |
| qa | 会话上下文补全、澄清、DeepSeek 调用、引用编号检查与拒答 |
| storage | 哈希文件名原文保存、Chroma 持久化与检索、SQLite 会话读写 |

## 问答数据流

```text
单轮：POST /ask → answer_question → retrieve → DeepSeek 生成 → 引用校验 → 返回
会话：POST /ask（含 conversation_id）→ SQLite 读取状态与最近消息
     → DeepSeek 补全问题及文档范围 → 需要澄清则生成澄清，否则进入单轮问答链
     → SQLite 一起提交本轮状态和消息 → 返回
检索：DeepSeek 规划 1～5 条查询 → 追加原问题并去重（最多 6 条）→ Ollama 编码
     → Chroma 向量召回 + jieba/BM25+ 关键词召回 → 按块去重、RRF 融合
     → 每查询限制候选数 → 本地 ONNX Cross-Encoder 按查询重排 → 交替合并去重 → 限制 top_k → 编号
```

`resolve_context()` 接收本轮问题、最近最多 6 轮用户问题、精简状态、文档目录和本轮勾选范围。
历史回答不进入上下文模型，也不作为制度证据；补全问题后重新检索原文。模型输出经 Pydantic 校验，
不得引用未知文档或改变用户显式勾选范围。需要澄清时保留上一次完整问题，供后续补充后恢复。
超过 100 份文档且未勾选范围时先要求选择文档；解析出的文档数超过 `top_k` 时要求缩小范围。

`plan_retrieval()` 使用独立提示词生成结构化查询，不再依赖问号或文档名称关键词拆分。
空库跳过规划、编码及重排；`top_k=1` 只跳过规划，仍执行双路召回和重排。两路都按文档范围过滤。
每路召回及每条查询的融合候选默认最多 20 块，各查询分别重排后交替合并去重，保留最多 `top_k` 块，避免复合问题遗漏子问题；候选与最终截取都给每份有召回的指定文档保留一块。
BM25 每次基于 Chroma 的范围内快照构建，无第二套持久化索引；大语料再增加缓存。模型规划可能错误拆分或遗漏条件，仍需真实回归验证。
向量阈值只作用于向量分支。`similarity=null` 表示仅由 BM25 召回；`rerank_score` 独立保存，不混用分数。
Reranker 使用固定提交的 `Xenova/bge-reranker-base` 量化 ONNX 与同版本分词器，检查250002词词表，延迟加载、CPU 推理、缓存于 `runtime/models/reranker`。
首次使用下载模型；输入最多 512 tokens，长输入会截断。重排失败返回错误，不静默降级。
上下文解析和检索规划各增加一次 DeepSeek 调用；证据充足且 `top_k>1` 的会话问答通常共调用三次。

## 数据与版本

- `data/raw/<document_id>.<ext>` 保存原文，上传文件名仅用于展示。
- Chroma 保存在 `runtime/chroma`，同时保存向量、文本块及来源元数据。
- SQLite 默认保存在 `data/conversations.sqlite3`，可通过 `CONVERSATION_DB` 修改；应用自动创建会话和消息表，无需单独启动数据库服务。
- SQLite 使用 WAL 和每次操作独立连接；模型调用期间不持有数据库事务。状态更新和消息新增在同一事务提交，通过版本号检测并发覆盖。
- 文档 ID = SHA-256（文件名 + 分隔符 + 内容），块 ID = 文档 ID + 块序号。
- 集合名包含 Embedding 名、分块设置、查询指令及 Word 解析版本的哈希，防止新旧分块混用。
- 同名同内容文件重传幂等；同名不同内容文件共存。单份文档可硬删除，向量与原文一起移除；自动替换、软删除恢复、有效版本发布暂缓。
- 相同模型标签如被上游替换为不同权重，需主动使用新集合或清理重建；当前未冻结模型 digest。

Embedding 全部成功后才写原文、写索引；向量写入失败不会返回成功。
原文与 Chroma 不构成跨系统事务，失败时可能保留可重试原文；当前没有发布快照、后台任务或分布式事务。
重启需保留原文、Chroma 和 SQLite 数据；运行中备份 SQLite 应使用 `sqlite3.Connection.backup()`，不能只复制主文件而忽略 WAL。

## 回答与失败

空库或两路均无候选直接拒答；主题相关但无答案的场景交给受约束的生成模型判断。
引用的编号必须存在并与答案一致，才能作为正常回答返回。编号检查不替代语义事实核验。
网络错误、截断输出或无效 JSON 返回 502，不把服务故障包装成“资料不存在”。
DeepSeek 返回 401/402/429 或其他错误状态码时，重试后返回 503 并说明原因，不提示去查本机服务。
上下文解析或检索规划失败沿用模型错误处理，不继续生成或提交半轮会话。会话并发版本冲突返回 409，
SQLite 失败返回 503，未配置 DeepSeek 密钥返回 503。
`GET /health` 仍仅表示服务可响应，不能代表 Ollama、DeepSeek 或索引内容正确。

## 页面入口

`frontend/` 保存原生 HTML、CSS 和 JavaScript；FastAPI 提供 `/` 首页及 `/static` 静态资源。
页面通过同源相对路径调用 `/documents`（含 `DELETE`）、`/conversations` 和 `/ask`，不增加前端服务或跨域配置。
首次提问先创建会话；浏览器仅持久化当前会话 ID，刷新后通过 `GET /conversations/{conversation_id}` 恢复最近 20 轮及勾选范围。
新会话不删除旧记录；不带 `conversation_id` 的 `/ask` 仍是单轮调用，不读取或保存会话。
文件名、回答和原文以纯文本展示；只暴露前端资源目录，不公开原文目录或项目配置。
当前无登录和用户归属校验，会话 ID 相当于访问凭据，适合本机单用户使用。

## 知识问答的边界

独立的 `/ask` 继续使用上文的检索和回答流程。多智能体协作和审单由 [LangGraph 执行入口](../../src/knowledge_qa/business/scheduler.py)处理。业务数据库的启动初始化见[迁移说明](../../migrations/README.md)。
