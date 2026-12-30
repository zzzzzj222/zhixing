# 历史会话边栏与归档管理验证

2026-11-02。已修改并重启本机服务，刷新网页即可使用。

## 页面行为

- 桌面右侧显示历史会话，按最近更新时间排列，标题取首问前60字符；点击恢复最近20轮、回答引用及仍有效的文档选择，再沿用同一会话ID提问。
- 每个历史会话支持归档或永久删除。归档当前会话后清空当前页面状态，已有消息保留。
- 左侧“已归档会话”进入归档列表，可查看消息、恢复继续，或勾选一条/多条/全选后删除。删除前显示数量与不可恢复提示。
- 归档会话只读，需点击“恢复并继续会话”后提问。删除当前会话时清理浏览器标识、消息和引用展示。
- 请求等待期间禁止切换会话和重复操作。标题和内容按纯文本显示，窄屏采用堆叠布局。

## 后端与数据

- 复用现有SQLite，自动迁移增加archived、created_at、updated_at字段；不重建会话表、不删除原消息。
- GET `/conversations?archived=false|true`：会话摘要列表。
- GET `/conversations/{id}`：恢复会话，继续沿用原接口。
- PATCH `/conversations/{id}`：`{"archived":true|false}`，归档或恢复。
- DELETE `/conversations/{id}`：事务内删除该会话及全部消息。
- POST `/conversations/archived/delete`：`{"conversation_ids":["UUID"]}`，单次1至1000个，事务内校验全部仍已归档后删除。任意ID失效或已恢复时整批拒绝，不部分删除。
- 归档/恢复会递增版本，在途旧版本回答无法追加；归档状态下提问返回409，删除后在途回答无法重新创建会话。
- 保留原有本机单用户访问边界，没有增加用户登录或多用户权限隔离。

## 验证结果

- 完整Python工程测试：153 passed。日志：`runtime/conversation-sidebar-pytest.txt`。
- Node页面逻辑测试：21 passed。覆盖旧上传与问答流程、新会话切换、归档只读/恢复、删除确认、单选多选全选、失败保留选择及等待期间禁止操作。
- Edge真实浏览器测试通过：桌面右侧布局、恢复同一会话继续、归档恢复、选中删除、删除当前会话、纯文本标题、390px窄屏无横向溢出，无页面脚本异常。增删操作使用被拦截的模拟接口，不修改实际会话。
- 服务重启后，对实际页面完成只读验证：24条历史会话可见、可打开原会话、归档入口可用、空列表不能删除、手机无横向溢出，无页面脚本异常。没有向真实服务发送删除或归档请求，没有调用真实生成模型。
- 服务升级前通过SQLite backup接口保存一致备份：`runtime/backups/conversations-before-history-20261102-161227.sqlite3`。
- 升级前后24个会话、88条消息的原始ID/版本/上下文和消息载荷/时间哈希一致。现有10份文档、487个检索块保持。审计：`runtime/conversation-history-upgrade.json`。

## 主要文件

- `frontend/index.html`、`frontend/style.css`、`frontend/app.js`：右栏、归档页面和交互。
- `src/knowledge_qa/storage/metadata/sqlite.py`：旧表升级、列表、归档恢复和事务删除。
- `src/knowledge_qa/api/routes/ask.py`、`src/knowledge_qa/schemas/conversation.py`：API及输入校验。
- `tests/unit/test_conversation_store.py`、`tests/integration/test_conversation_management.py`、`tests/frontend.test.cjs`：验证行为。
- 浏览器截图：`runtime/conversation-sidebar-live.png`；模拟归档页：`runtime/conversation-archives-desktop.png`；手机：`runtime/conversation-sidebar-mobile.png`。

未进行大量会话或多用户并发压测；列表目前一次读取该状态下全部会话。永久删除不提供页面内撤销，不影响知识库原文件与向量索引。

## 历史栏位置修正

原验证遗漏了中等桌面宽度：1150px以下的旧规则会将历史栏移到主区下方；版本无区分的样式和脚本还可能被浏览器继续缓存。现已明确指定三个网格区域，850px以上保持历史栏在右侧并随滚动吸附；首页按CSS/JS内容生成资源版本号，并要求重新验证HTML缓存。

补充验证通过：900、1024、1150、1280、1440、1920、2560、3828px右栏对齐与无横向溢出、长会话滚动吸附、旧CSS/JS缓存后升级正常、390px手机纵向布局。首页/资源版本接口测试2项、原前端逻辑21项通过。实际服务已重启，1024px和1920px只读页面验证通过。截图：`runtime/history-sidebar-fixed-1024.png`、`runtime/history-sidebar-fixed-1920.png`。
