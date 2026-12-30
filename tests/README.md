# 工程行为测试

运行：`.\.venv\Scripts\python.exe -X utf8 -m pytest -q`

- `unit`：完整段落打包、法规条款边界、表格行/表头、实际超限后的无损拆分、中文编码、来源位置、配置校验与异常资料。
- `integration/test_parent_chunks.py`、`test_reindex.py`：父子关联持久化与回取去重、缺失父块报错、原文删除、独立集合重建和旧索引保留。
- `unit/test_conversation_store.py`、`integration/test_conversation_management.py`：旧会话表升级、历史摘要、归档恢复、删除消息、归档批量删除原子性及在途旧版本问答失效。
- `integration`：真实临时 Chroma + 模拟 OpenSearch HTTP、Embedding/生成，检查上传、去重、来源、持久化重开、拒答、大小限制和失败不入库。
- `conftest.py` 按搜索索引隔离模拟 HTTP；模型替换不联网，不消耗额度；每个 API 测试使用独立临时目录。
- `integration/test_frontend.py`：首页和静态资源、API 共存及目录访问边界。
- `unit/test_hybrid_models.py`、`unit/test_retrieval.py`：中文分词、单文档关键词命中、范围过滤、RRF 去重、候选与最终预算、重排结果及异常校验；重排使用模拟后端，不下载权重。
- `integration/test_api.py`：向量漏召回时关键词补回、新上传及重开索引可见、重排失败不提交会话。所有工程测试替换真实重排模型，不外发或下载。
- `integration/test_keyword_sync.py`：查询复用远端索引、同块数更新同步、重开存储版本识别、写入失败后的索引恢复，以及搜索同步失败后的上传重试、删除清理和会话不提交。
- `unit/test_opensearch.py`：模拟HTTP验证分词、服务端范围过滤、增量同步、批量部分失败、强制重建失败、版本恢复、分片失败和响应校验；不连接真实服务。
- `integration/test_opensearch_live.py`：默认跳过。先启动本机 OpenSearch，再设置 `$env:OPENSEARCH_TEST_URL='http://127.0.0.1:9200'` 并运行该文件，验证真实服务的现有资料同步、增量入库、删除、范围过滤、重开、丢失恢复和API关键词补回/父块回取。只写临时目录对应的独立搜索索引，完成后删除该派生索引；模型均模拟，不访问真实知识库。
- 可选使用 Node.js 20+ 执行 `node --test tests/frontend.test.cjs`：模拟 DOM 与 HTTP，检查批量顺序上传、进度、单文件失败后继续、汇总与刷新、来源展示、拒答、重复提交、失败重试、删除文档与过期状态清理，不替代浏览器视觉检查。
- 同一Node题集还覆盖右栏会话切换、归档只读/恢复、删除确认与清理当前状态、归档多选删除、失败保留选择、切换期间禁止重复操作及纯文本标题展示。

通过只表示这些工程行为符合约定，不代表真实模型质量通过。
真实模型冒烟评测见 `scripts/evaluate.py`；该评测需独立启动 API 并上传三份模拟资料。
