# 部署配置

docker：当前提供本机 OpenSearch Compose；FastAPI 与 Chroma 的容器配置待补充。
nginx：后续存放反向代理、TLS 和入口限流配置。

下文提供关键词搜索部署配置；完整生产部署尚未完成。
数据库、向量库和模型端点不直接暴露公网；企业试点前补齐认证、授权与恢复演练。

## 关键词搜索：OpenSearch

默认的 `RETRIEVAL_MODE=lexical` 使用内存 BM25 索引和词频向量，无需额外服务。以下部署步骤仅供显式选用 `RETRIEVAL_MODE=hybrid` 的旧版混合检索环境。

独立搜索服务使用 [compose.opensearch.yml](compose.opensearch.yml)，从 OpenSearch 官方 Public ECR 仓库拉取固定版本2.19.4，配置512MB JVM堆、单节点和持久化数据卷；还需要额外的系统内存。此配置仅用于本机开发，关闭安全插件且只绑定 `127.0.0.1:9200`，不直接用于生产。Windows 先启动 Docker Desktop 并使用 Linux 容器；Linux 按 OpenSearch 要求设置 `vm.max_map_count>=262144`。

```powershell
docker compose -f deploy/compose.opensearch.yml up -d --wait
```

在项目 `.env` 中设置：

```dotenv
OPENSEARCH_URL=http://127.0.0.1:9200
```

停止正在运行的 FastAPI，完成同步后再启动，避免独立同步进程与嵌入式 Chroma 写入并发：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m scripts.sync_keywords
# 强制重建仅清理本项目的派生搜索索引，不改写 Chroma 和原文：
.\.venv\Scripts\python.exe -X utf8 -m scripts.sync_keywords --force
```

首次检索也能自动同步；较大知识库建议提前执行脚本。索引名由 Chroma 绝对目录的哈希、集合名和分词版本组成，避免本机多个知识库混用；迁移目录会创建新的派生索引，核对后自行清理旧索引。正常上传、删除按文档同步，不重新导出全库；版本不匹配时重建。同步完成标志只在全部写入并刷新后发布，服务故障或部分失败不会把半成品当作可用索引。恢复备份后使用 `--force` 重新同步。

修改搜索服务地址后重启 FastAPI。`docker compose -f deploy/compose.opensearch.yml stop` 只停止搜索服务，保留数据卷；删除卷会丢失派生索引，但可从 Chroma 重建。OpenSearch 必须先于使用它的 FastAPI 问答或入库请求就绪；现有 Windows 启动脚本不负责自动启动 Docker/OpenSearch，`/health` 只检查 API 进程存活。

生产环境启用 OpenSearch 安全插件和 HTTPS，并通过环境变量 `OPENSEARCH_USERNAME`、`OPENSEARCH_PASSWORD` 提供最小权限账户；不关闭证书校验。按可用性要求设置副本、备份与监控。当前应用创建的派生索引固定1分片、0副本，多节点生产部署需要另行调整索引配置并做容量测试。当前存储没有账号权限；检索范围过滤不能替代用户授权。

应用目前只支持单进程写入嵌入式 Chroma。同进程内用锁串行协调变更、关键词同步和搜索；集合元数据保存版本，重开存储对象或重启后仍能检测过期索引，但没有跨进程写入锁。多实例接入前必须先完成服务端 Chroma 与共享写入协调，不能直接增加 workers。

## TODO：Chroma 独立部署

- [ ] 在正式部署或需要多个后端进程、实例共享知识库前，将当前嵌入式 Chroma 迁移为独立服务；可使用 Docker 容器运行，并通过 Docker Compose 管理 FastAPI 与 Chroma。
- [ ] 将 `VectorStore` 中的 `PersistentClient` 改为 `HttpClient`，通过配置指定 Chroma 服务地址和端口。
- [ ] 迁移前备份 `runtime/chroma/`，验证 Chroma 版本兼容与数据迁移；使用 Docker 时挂载持久化数据卷，避免删除容器时丢失索引。
- [ ] 验证迁移后的文档列表、上传去重、检索和问答，以及服务重启后的数据保留情况。
