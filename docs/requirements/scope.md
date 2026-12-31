# 知行 · 业务范围与接口

面向本机单用户的求职演示。经营、办事和服务台用的是模拟企业数据。只读查询返回依据，涉及工单或审批时等人确认，模型没有创建或更新工单的权限。运行方式见[项目首页](../../README.md)，完整参数和响应模型见运行中服务的 `/docs`。

## 智能体协作

### 持续任务与个人偏好

工作台以任务为单位保存多轮协作。`id` 标识一项业务，`version` 用于并发校验，`run_id` 对应一次执行，`seq` 是该次执行内从 1 开始的事件序号。业务对话轮次单独计数。暂停等操作也会推进版本，因此版本号可能跳过某一轮执行记录。

| 接口 | 操作与返回 |
| --- | --- |
| `POST /business/tasks` | 表单 `goal` 最多 500 字，可带 `use_model`、订单 `file`。新任务不传标识，继续时带 `task_id` 和当前 `version`。返回 202 和运行快照。仅表达偏好时返回 `only_preferences=true` 与候选，不创建新执行。 |
| `GET /business/tasks`、`GET /business/tasks/{id}` | 列出最近 100 项。详情含 `snapshot`、`runs`、当前执行的 `events`、仍有效的候选及关联工单状态。 |
| `GET /business/tasks/{id}/runs/{run_id}` | 只读查看历史快照和事件，服务端校验执行属于该任务。 |
| `GET /business/tasks/{id}/runs/{run_id}/events?after=2` | 先读第 3 个事件起的已提交进度。执行仍进行时继续发送 NDJSON。浏览器断开不会取消服务端任务，重连无需重新发起执行。 |
| `POST /business/tasks/{id}/control` | JSON `{"version":2,"action":"pause"}`。执行中可暂停，尚未提交或结束的任务可用 `cancel` 取消。 |
| `POST /business/tasks/{id}/ticket` | 请求头 `X-Task-Confirm: ticket`，JSON 含 `version` 和用户核对过的 `draft`。只有当前正式版可以首次提交。相同确认重试按回执返回原工单，已锁定的内容不允许替换。 |
| `DELETE /business/tasks/{id}?version=2` | 执行中或正在提交时拒绝删除。其余状态按版本删除本任务和执行事件。工单与回执、审单凭证、个人偏好独立保留。 |

`operation` 默认为 `message`。办事申请可用 `preview` 试算，用 `apply` 采用或 `discard` 放弃。按钮确认不夹带新条件。输入“如果降到 10,000 元呢？”会同时保留 `fields` 和独立的 `trial`，每个值标记来源轮次。输入“采用试算”才更新草稿。含否定、引述或询问的采纳指令需要澄清。试算阶段不生成可提交的草稿。

每次执行先进入 `running`。单项查询完成后进入可追问的 `answered`，没有提交入口。其余任务根据所缺字段、试算或正式结果进入 `needs_input`、`preview` 或 `ready`。`paused`、`failed` 和 `interrupted` 可用空目标加 `operation=resume` 继续。服务重启只标记未完成执行，用户明确恢复后才启动新一轮。节点复用前核对制度版本、业务输入和对应的已完成结果。失效节点重新计算。`cancelled` 终止任务。人工确认建单会先进入 `submitting`，服务台写入回执后进入 `done`。工单后续状态在服务台单独演进。

冲突返回 409。前端保留尚未提交的输入并提示刷新。执行事件和快照在同一个事务内按任务、执行、版本及运行状态写入。旧执行迟到时停止接收，历史已提交事件仍可查看。

**偏好适用范围**。限定 `order`（审批人、材料、步骤顺序）、`length`（简短或展开）和 `analysis`（表格或图表）。本轮明确要求优先。模型可在允许的选项中提出候选。仅用规则时也可从明确表述生成候选或直接手动设置。金额、职级、客户资料不属于偏好字段。单独说明偏好不会增加业务对话轮次。

- `GET /business/preferences` 返回选项、当前值、来源、版本及启用状态。
- `PUT /business/preferences/{key}` 一次只改一项。提交 `{"version":0,"confirmed":true,"value":"approval","enabled":true}`，从候选确认时再提供 `candidate`。可编辑后确认。用 `enabled=false` 停用，`value=null` 删除。版本不符或使用过期候选时返回 409。
- `DELETE /business/preferences/candidates/{candidate}` 跳过候选。候选仅在进程内暂存，最长 30 分钟，最多 100 项，重启失效。历史快照只供回看。删除偏好会清除该值并保留版本，旧页面不能将它重新写回。

### 跨会话事实与经验

知识问答和连续协作支持“记住我负责新人电脑领用”“记住经验：出差前先和酒店核对开票信息”。本机规则分离明确的记忆陈述，剩余问题进入正常流程。单独的记忆请求沿用 `preferences_only` 或 `only_preferences` 返回候选，不增加问答轮次或执行任务。问答需提供会话标识才能召回个人记忆。原始业务问题、历史问答上下文仍按原有模型调用规则处理。

- `GET /business/memories` 返回本机有效记录，含停用项。每个实例供本机单用户使用，最多保存 200 条。
- `POST /business/memories` 逐条创建，示例为 `{"kind":"fact","title":"职责","text":"我负责新人电脑领用","confirmed":true}`。经验类型为 `experience`。默认启用，仅本机匹配，90 天有效。可选 `days` 为 30、90、365 或 0（长期）。候选确认时传 `candidate`。提议的保存期限与发送授权不继承旧值。
- `PUT /business/memories/{id}` 提交完整记录字段及当前 `version`。同一主题的替换候选还要传 `replace=true`。重复正文、主题冲突和过时版本返回 409。只改变授权或启用状态不会延长有效期。
- `DELETE /business/memories/{id}?version=1` 遗忘正文与索引。到期后下次访问自动清理。已生成的回答、任务和历史发送记录单独保留。删除原任务同时清理其检查点，已单独确认的经验继续保留。
- `POST /business/memories/conversations/{id}/{version}` 从指定版本的用户提问提取事实。`POST /business/memories/tasks/{task_id}/{run_id}` 从完成的正式协作提取方法，不复制订单行或审批结果。两者仅返回待确认候选，30 分钟或服务重启后失效。可用 `DELETE /business/memories/candidates/{id}` 跳过。

事实和经验按业务同义词与中文双字片段生成 512 维本机向量。要求有共同主题或至少两个重合片段，余弦相似度达到 0.14，最多返回 3 项。覆盖范围受词表影响。展示偏好仍按业务类型和本轮要求确定，明确要求优先。不会自动扫描全部历史内容。

只有 `share=true` 的命中记录可进入问答的答案生成、办理规划、指标分析或交叉复核。记忆不会扩展证据范围、自动填表或批准工单。每次请求前重查权限，撤销只影响后续请求。`memory.recall`、`snapshot.recall` 及节点的 `recall` 显示命中原因、引用版本、实际随请求发送的编号及记忆用量。记忆用量按每个非 ASCII 字符约 1 Token、每 4 个 ASCII 字符约 1 Token 估算，重试累加。请求总量取模型返回的 usage，不重复相加。相似度只衡量相关性。

### 兼容的单次协作接口

`POST /business/collaborate` 接收表单。必填 `goal` 为 1–500 字的任务目标，`file` 是可选订单 CSV，`use_model` 默认 `false`。API 默认使用规则。网页已配置密钥时可选用 DeepSeek。示例按 macOS 启动端口发送本机规则任务。

```sh
curl -N -F 'goal=对比各区域销售额和毛利率，找出毛利率最低的区域，起草核查工单。' \
  -F 'use_model=false' http://127.0.0.1:8765/business/collaborate
```

响应为 `application/x-ndjson`，每行是一个事件。用 `run` 关联一次执行，`elapsed` 和 `duration` 以毫秒计。

1. `plan` 选择经营分析、设备申领、差旅申请、费用报销或服务咨询。订单附件只适用于经营分析。
2. `plan/done.graph` 列出节点 ID、角色、工具、参数和前置依赖。新执行的 `graph.runtime` 为 `langgraph`，重规划沿用同一运行时。旧任务和录制可能没有该字段。根据 `graph.nodes[]` 渲染路径。前两个指标沿用 `left`、`right` 标识，业务含义读取 `agent` 和 `params.metric`。未选择的节点不会发事件。每个节点从 `running` 进入 `done`，完成顺序由实际工具耗时决定。
3. 探索性指标完成后，`observation` 可包含分组值、其余订单的加权基准、差距、核查线、候选组和摘要。出现需要核查的信号且允许调整时，`replan/done` 给出 `trigger`、`signal`、`outcome` 和当前 `graph`。`expanded` 表示已追加，`declined` 表示选择保持计划，`limited` 表示没有满足预算的可行计划。关闭重规划时仍可查看差异提示。每次实际扩图向 `graph.changes` 追加角色 ID、触发节点、原因、前后人数和新增依赖 `links`。任务版本用于并发校验，`graph.version` 只在一次执行内计数。
4. 单项只读查询以 `answer/done` 结束，自动核查不会产生工单草稿。多项分析、报告、明确要求的异常诊断、申请和工单走 `review`。缺字段返回 `missing`。只有正式草稿可在人工确认后提交。接口自身不会建单。
5. `human/waiting` 表示等待补充或确认。`run/error` 会中止未完成分支。消费方应检查流的终态，HTTP 200 仅表示连接正常。

DeepSeek 只提议受限 JSON 图和枚举。服务端校验角色、依赖、指标、权限及预算，模型不执行生成的代码或 SQL。通过 `engine`、`called`、`blocked`、`choice`、`notice`、`tokens` 及累计 `usage` 核对调用与回退。失败请求可能收费，同一轮缺少服务商用量的请求按预留额计入 `usage.estimated`。熔断器拦截的决策只增加 `usage.blocked`，本次请求不计入模型调用和 token。详见[执行图、预算与恢复](../architecture/dynamic-agents.md)。

### 执行中重规划的对照评测

`POST /business/agent-evaluation` 无需参数。只用固定模拟订单和本机规则，同一场景分别禁用重规划和使用当前配置。浏览器无法通过请求参数开启云端调用或替换订单。结果不写入任务、会话、工单或在线熔断器。响应为 JSON，禁止缓存。

- `limits` 给出当前核查线、最大角色数、重规划次数和深度。`cases` 逐项记录问题、期望、信号依据、前后节点、核查样本数、用量、失败检查项及是否通过。
- `fixed`、`dynamic` 汇总应核查数、实际正确核查数、误追加、调用与耗时。`roles` 列出各角色开始和完成次数、实际请求、已报告 token、拦截、回退和累计耗时。重规划单列为决策，执行角色数不重复计算调度。并行节点耗时之和可能大于墙钟时间。
- 开发标注按默认 5 个百分点固定。修改阈值或预算后可能出现未通过项，参见[评测口径与限制](../../eval/reports/replanning-v3-2026-12-30.md)。


## 智能审单

审单使用相同的 LangGraph 执行入口。新审单的 `graph.runtime` 与最终 `report.plan.runtime` 均为 `langgraph`。审单中心独立处理上传文件，网页可从导航、首页的“上传单据预审”或明确的审单任务进入。支持人民币正数普通单据。合同只做签约方、日期、编号和金额的形式核对。未开启发票验真、法律审查、支付或真实企业审批。示例规则来自仓库内的模拟资料，上传知识库不会改变这些规则。

| 接口 | 行为 |
| --- | --- |
| `GET /business/audit/status` | 返回本机 OCR 配置状态、次数上限及用量、模型配置。不会访问云端。 |
| `GET /business/audit/sample.pdf` | 下载模拟住宿发票。 |
| `POST /business/audit/parse` | 表单 `file` 加 `kind`（`invoice`、`expense`、`contract`）。一次一份 PDF、PNG 或 JPEG，最多 12 页和 10 MiB，另受 `MAX_UPLOAD_BYTES` 限制。返回页面文字、提取方式、待补录页、字段、首页预览及 `document_id`。 |
| `POST /business/audit/preview` | 重新提交文件与从 1 起的 `page`，返回本机渲染的 JPEG。 |
| `POST /business/audit/review` | 提交 JSON。带入 `document_id`、经人工核对的 `fields`、费用类别 `category`。差旅住宿还需要 `grade`、`region`、`nights`。金额为最多两位小数的人民币字符串。 |
| `POST /business/audit/checkpoints` | 同审单核对请求体，加 `X-Audit-Confirm: checkpoint`。用户明确暂存后才记录核对字段、类别、条件和原文件指纹。返回用于恢复的 `id`。 |
| `POST /business/audit/reviews/{run_id}/ticket` | 人工确认后带 `X-Audit-Confirm: ticket` 及工单草稿。同一次审单按运行号防重，独立于通过或退回意见。 |
| `POST /business/audit/reviews/{run_id}/decision` | 提交 `{"decision":"退回","note":"请补充材料"}` 或 `{"decision":"通过"}`。有风险时不能通过，退回需填意见。重复处理同一运行或重复通过同一票据返回 409。 |
| `GET /business/audit/records`、`GET /business/audit/records/{id}` | 分页查询人工记录和报告快照。每页 20 条，可传 `before` 为上一页最后一项 ID。 |

**提取和费用控制**。有文字层的页面优先使用 pypdf。扫描页缺少文字时先展示原件供人工补录。如获授权，使用相同的文件和类型重新提交解析，同时带上表单 `allow_ocr=true` 与请求头 `X-Audit-Confirm: ocr`。仅将未缓存的扫描页按页渲染为 JPEG，发票调用百度 `vat_invoice`，其余调用 `general_basic`。缓存按原件内容摘要、接口和页码隔离。同一进程串行处理 OCR 请求并复查缓存。调用前用 SQLite 原子预占月次数，失败不重试、不返还。多页中途失败时成功页已有缓存。识别不全、有水印文字或复杂版式时请对照原件人工补齐，勿将单据识别当作验真。

**协作与审批**。审单复用受限的模型决策和 NDJSON 事件流。先核对提取字段，再并行核对模拟制度、金额与已通过记录。三路完成后如有问题且额度允许，增加本机风险分级，再进入合规复核。必经审查无法在预算内完成时停止，禁止跳过检查。金额分支用 Decimal 计算价税合计。有明确数量、单价和金额时按行核对，不从错位表格猜测。报销单和合同对照票据合计或付款计划合计。制度分支核对已锁定版本的限额及材料要求。查重使用文件摘要或同类单据号，传统八位票号同时比较发票代码。不同票号对应同一次业务的情形仍需手工判断。

`use_model` 默认关闭。启用后，DeepSeek 可选择补充制度依据与下一步建议，规则始终决定风险、计算和是否允许人工通过。模型只接收枚举化信息。模型异常按节点回退。页面回放不重新调用。节点计时从提交审核字段开始，不含之前的文件上传、渲染或 OCR 时间。仅 `human/waiting` 事件携带可供提交的 `run_id`。确认接口只取服务端留存的报告。变更条件必须重新运行。暂存上限、重启影响和恢复方案见[审单库说明](../../migrations/document-audit.md)。

恢复时，`POST /business/audit/parse` 提交原件、原类型和 `checkpoint_id`。文件字节摘要或类型不符返回 409。恢复请求不能同时包含 `allow_ocr=true`。恢复后需重新执行审单。重新识别扫描页仍须单独授权。已关联的人工记录可查看工单状态。

## 业务工具

| 接口 | 输入和约束 | 输出和副作用 |
| --- | --- | --- |
| `GET /business/agent-model` | 无 | 模型名和密钥配置状态，不测试余额或连通性 |
| `GET /business/sample.csv` | 无 | 下载原始六列订单模板 |
| `POST /business/analyze` | 表单 `question`、可选 `file`、`use_model`、`context`、`remember` | 返回单指标的汇总、公式、分组、匹配行和追问条件。开启记忆后，按数据集保存最近条件，示例与自有文件分开 |
| `POST /business/analysis/restore` | `context` 为 JSON 字符串。自有数据需带原 CSV | 校验 SHA-256 后本机重新计算，文件不符返回 409 |
| `GET /business/views/{area}`、`DELETE /business/views/{area}/{item}` | `area` 为 `analysis` 或 `audit` | 列出最近 50 条条件或暂存记录，按标识删除指定记录 |
| `GET /business/guides` | 无 | 事项、字段、选项和示例条件 |
| `POST /business/guide` | JSON `scenario` 和 `values` | 返回办理步骤、材料、注意事项、草稿和原文。条件不合法时提示修改，版本核验失败时返回 503 |
| `POST /business/triage` | JSON `question` | 返回建议部门、说明和可定位的样例依据，不保存工单 |
| `GET /business/tickets`、`POST /business/tickets` | 查询列表，或提交 `title`、`department`、`description` | 手动建单先获得用户确认。同一份手动草稿重试沿用 `Idempotency-Key` 请求头中的 UUID。兼容未传该头的旧调用，旧调用不去重 |
| `POST /business/tickets/{id}/transition` | 目标 `status`、当前 `version`、处理说明 `note` | 待处理 → 处理中 → 已解决，可重新打开回到待处理。版本冲突或跳步返回 409 |

### 经营分析

CSV 表头仅含订单号、日期、部门、区域、销售额、成本，顺序可变。文件使用 UTF-8 或 GB18030，默认上限 2 MiB、5,000 笔。订单号不可重复，日期格式为 `YYYY-MM-DD`，销售额和成本为非负金额，最多两位小数。导出明细带有额外的毛利列，如需重新导入请用六列模板。

支持销售额、成本、毛利、毛利率、订单数、客单价。每次问数至多指定一个分组，可限一个部门、一个区域和一个年份或月份。毛利率由合计毛利除以合计销售额计算，分母为零时明确提示。暂不提供同比、环比、预测或经营原因判断。

追问时把上次返回的 `context` 序列化为 JSON 字符串，若使用上传文件，仍需同时提交原 CSV。数据指纹改变时重新开始。可以依次试“按月统计销售额”“只看华东”“按部门看毛利”“清除筛选”。协作入口支持单项查询或在节点预算内对照多个指标。可以继续说“再加一个订单数”，或前往经营分析页核对明细。

### 制度办理

办事规则只绑定[三份模拟制度](../../data/samples/)，用文件摘要校验版本、通过正文标题和表格首列回查原文。必填条件如下，另可选填单行 `purpose` 作为事由。

| 事项 | `scenario` | `values` 示例 |
| --- | --- | --- |
| 设备申领 | `equipment` | `{"role":"研发技术类","reason":"新员工入职","amount":"12500"}` |
| 差旅申请 | `travel` | `{"grade":"D级","region":"一类地区","days":"3"}` |
| 费用报销 | `expense` | `{"category":"业务招待费","amount":"5500"}` |

工作台生成办理指引，不核验真实票据、不执行审批。独立办事助手中的清单勾选和未提交编辑保留在页面中。协作任务会保存工具生成的草稿快照。工单状态与历史记录的存储边界见[工单库说明](../../migrations/service-desk.md)和[任务库说明](../../migrations/task-memory.md)。

## 知识问答

`POST /documents` 每次上传一份文字型 PDF、DOCX 或 TXT。网页多选后逐个提交，单份失败不影响其余文件。默认每份上限 10 MiB，PDF 最多 200 页，提取文字最多 20 万字符。扫描件须先自行转成可提取文字的文件。相同文件名和内容会复用文档 ID，内容变化会生成新 ID。`GET /documents` 列出当前集合，`DELETE /documents/{document_id}` 移除对应原文和索引，历史会话的引用快照保留。

`POST /ask` 至少需要 `question`。可选 `document_ids` 限定范围，`top_k` 默认 5，接受 1–8。用 `POST /conversations` 创建会话，随后携带 `conversation_id` 和 `conversation_version` 追问。未传会话 ID 时按单轮处理。会话支持列出、归档、取消归档和删除。归档会话只读，过期并发写入返回 409。

`GET /conversations/{id}` 默认恢复最近 20 轮。返回的 `older_before` 非空时，以 `?before=<older_before>` 继续向前读。加载旧页不会改变当前会话的版本和检索范围。多轮问答最多读取最近 6 条用户问题、累计 3,600 个字符，保留主题、单位、排除项、待澄清条件及来源轮次，并最多保留 4 份切换前的话题摘要。换文档时按当前范围重新找证据。多个时限都可能匹配时先澄清。单独表达偏好返回 `preferences_only=true`，不会改写问答历史。

- **索引与检索**。默认 `lexical` 用中文相邻双字、英文和数字词项构建词频向量及本机 BM25 索引，通过 RRF 融合排名，再排除无词项交集的候选。结构切块保留标题、完整段落和表头。选取证据时回取父条款、去重，证据合计最多 96,000 个 UTF-8 字节。
- **生成与引用**。有资料时，多轮解析可发送当前问题、最近最多 6 轮用户问题、精简状态、选中文档和候选目录。历史答案不用作制度证据。检索规划可增加查询，`top_k=1` 跳过规划。有依据时将片段交给 DeepSeek 回答，证据不足或引用编号无效时拒答。编号检查不能证明每句话都符合原文。
- **兼容旧索引**。显式设置 `RETRIEVAL_MODE=hybrid` 后才需 Ollama 的 `qwen3-embedding:0.6b`、[OpenSearch](../../deploy/README.md) 和本机 BGE 重排模型。首次加载重排可能下载权重。该模式沿用向量与关键词双路召回、RRF 和逐查询重排。切换模式、编码器或切块策略会切换集合。旧原件位于 `data/raw/` 时，可在核对源集合并停止并发写入后参考 [reindex.py](../../scripts/reindex.py) 从原件重建，保留旧集合，检查 `runtime/reindex-*.json`。

## 验证与历史资料

持续任务与记忆的回归覆盖[试算、并发与重启](../../tests/integration/test_task_memory.py)和[问答范围、偏好与文件隔离](../../tests/integration/test_memory_boundaries.py)。[真实问答评测记录](../../eval/reports/conversation-memory-2026-12-30.md)给出题集、口径、用量和复测范围。

- 业务测试覆盖协作事件顺序、并行失败取消、规则回退、订单计算、制度条款、工单事务与并发冲突。默认词法检索有[独立集成测试](../../tests/integration/test_lexical_retrieval.py)。工程测试中的模型替身用于验证流程，不能据此估计真实回答质量。
- 如需更新首页回放，`uv run --locked --extra dev python -m scripts.record_agent_demo --scenario may --call-deepseek` 会用模拟任务请求真实模型并产生费用。`may`、`year`、`report` 分别对应 5 月追加核查、全年保持计划和原区域经营报告。仅在场景完整、没有回退且符合录制条件时才覆盖对应的静态文件。日常使用无需重新录制。
- 真实知识库冒烟评测会消耗额度。先在独立知识库中上传样例目录的三份 DOCX、一份 TXT 和一份 PDF，再运行 `uv run --locked --extra dev python scripts/evaluate.py --url http://127.0.0.1:8765`，Windows 入口改用 8000。结果写入 `eval/results/latest.json`。该题集含 18 道有答案题和 2 道拒答题。
- [既有题集和评测说明](../../eval/README.md)、[历史评测报告](../../eval/reports/)及[原问答流程图](../architecture/README.md)供追溯历史实现。不同检索模式的结果需分别测量。
