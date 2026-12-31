"""ASGI 应用入口；启动时建立本地存储，模型请求按需执行。"""

import hashlib
import sqlite3
from contextlib import asynccontextmanager, closing

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from knowledge_qa.api.router import router
from knowledge_qa.business.audit.ocr import BaiduOCR
from knowledge_qa.business.audit.store import AuditError, AuditStore
from knowledge_qa.business.long_memory import Notebook
from knowledge_qa.business.preferences import Preferences
from knowledge_qa.business.scheduler import TaskSaver
from knowledge_qa.business.tasks.runner import Runner
from knowledge_qa.business.tasks.store import TaskStore
from knowledge_qa.business.tickets import TicketStore
from knowledge_qa.core.deepseek_circuit import CircuitOpen
from knowledge_qa.core.settings import ROOT, Settings
from knowledge_qa.qa.providers.deepseek import DeepSeekClient
from knowledge_qa.retrieval.embeddings.ollama import EmbeddingClient
from knowledge_qa.retrieval.reranking import Reranker
from knowledge_qa.storage.metadata.sqlite import ConversationStore
from knowledge_qa.storage.vectors.chroma import VectorStore


@asynccontextmanager
async def memory_runtime(db):
    """在独立的同目录文件里按顺序初始化检查点与 Store，旧业务库无需改表。"""
    path = db.with_name(db.name + ".memory.sqlite3")
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
        raise ValueError("长期记忆库必须使用独立的本地文件")
    if not path.exists():
        path.touch(mode=0o600, exist_ok=False)
    async with TaskSaver.from_conn_string(str(path)) as saver:
        await saver.setup()
        with closing(sqlite3.connect(path, check_same_thread=False, isolation_level=None)) as conn:
            yield saver, Notebook(conn)


def create_app(settings: Settings | None = None) -> FastAPI:
    """作用：创建 FastAPI 应用并注册路由及生命周期。
    参数：settings 可传隔离配置用于测试；省略时在启动时读取环境与 .env。
    返回：FastAPI 应用实例。
    """
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """作用：应用启动时创建配置、模型客户端和本地向量库。
        参数：app 为当前 FastAPI 应用，资源保存在 app.state。
        返回：异步生命周期上下文；yield 后进入关闭阶段。
        """
        # 配置
        app.state.settings = settings or Settings()
        # 本地向量模型客户端
        app.state.embedder = EmbeddingClient(app.state.settings)
        app.state.reranker = Reranker(app.state.settings)
        # deepseek客户端
        app.state.model = DeepSeekClient(app.state.settings)
        # Chroma向量存储
        app.state.store = VectorStore(app.state.settings)
        # sqlite会话存储
        db = app.state.settings.conversation_db
        ticket_db = db.with_name("service-desk.sqlite3")
        if db.resolve() == ticket_db.resolve():
            raise ValueError("会话与服务台需要使用不同的数据库文件")
        audit_db = db.with_name("document-audit.sqlite3")
        if audit_db.resolve() in {db.resolve(), ticket_db.resolve()}:
            raise ValueError("审单库必须使用独立的数据库文件")
        app.state.conversations = ConversationStore(db)
        app.state.tickets = TicketStore(ticket_db)
        app.state.audit = AuditStore(audit_db)
        app.state.ocr = BaiduOCR(app.state.settings, app.state.audit)
        app.state.preferences = Preferences(db)
        app.state.tasks = TaskStore(db)
        app.state.tasks.reconcile(app.state.tickets)
        try:
            async with memory_runtime(db) as (saver, notebook):
                app.state.notebook = notebook
                app.state.runner = Runner(
                    app.state.settings, app.state.tasks, app.state.preferences,
                    circuit=app.state.model.circuit, saver=saver, notebook=notebook
                )
                try:
                    yield
                finally:
                    await app.state.runner.close()
        finally:
            app.state.model.client.close()

    app = FastAPI(title="知行 · 企业智能协作系统", version="0.1.0", lifespan=lifespan)

    @app.exception_handler(CircuitOpen)
    async def model_unavailable(request, exc):
        return JSONResponse(
            {"detail": str(exc)}, status_code=503,
            headers={"Retry-After": str(exc.retry_after), "Cache-Control": "no-store"},
        )

    @app.exception_handler(AuditError)
    async def audit_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status, headers={"Cache-Control": "no-store"})

    app.include_router(router)
    app.mount("/static", StaticFiles(directory=ROOT / "frontend"), name="frontend")

    @app.get("/", include_in_schema=False)
    def index():
        """作用：提供企业智能办公首页；参数：无；返回：项目 frontend 中的 HTML 文件。"""
        frontend = ROOT / "frontend"
        html = (frontend / "index.html").read_text(encoding="utf-8")
        assets = ["style.css", "app.js", "office.css", "office.js", "memory.css", "memory.js", "notes.js",
                  "agent-graph.js", "agent-graph.css"]
        tags = []
        for module in ("audit", "analytics", "guides", "desk"):
            fragment = (frontend / f"{module}.html").read_text(encoding="utf-8")
            html = html.replace(f"<!-- office:{module} -->", fragment)
            assets.extend((f"{module}.css", f"{module}.js"))
            tags.extend([f'<link rel="stylesheet" href="/static/{module}.css">',
                         f'<script src="/static/{module}.js" defer></script>'])
        html = html.replace("<!-- office:assets -->", "\n  ".join(tags))
        for filename in assets:
            version = hashlib.sha256((frontend / filename).read_bytes()).hexdigest()[:12]
            html = html.replace(f'/static/{filename}"', f'/static/{filename}?v={version}"')
        return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

    return app


app = create_app()
