"""集中注册 HTTP 路由。"""

from fastapi import APIRouter

from knowledge_qa.api.routes.agents import router as agents_router
from knowledge_qa.api.routes.analytics import router as analytics_router
from knowledge_qa.api.routes.ask import router as ask_router
from knowledge_qa.api.routes.audit import router as audit_router
from knowledge_qa.api.routes.documents import router as documents_router
from knowledge_qa.api.routes.guides import router as guides_router
from knowledge_qa.api.routes.health import router as health_router
from knowledge_qa.api.routes.memories import router as memories_router
from knowledge_qa.api.routes.tasks import router as tasks_router
from knowledge_qa.api.routes.tickets import router as tickets_router

router = APIRouter()
router.include_router(health_router)
router.include_router(documents_router)
router.include_router(ask_router)
router.include_router(analytics_router)
router.include_router(guides_router)
router.include_router(tickets_router)
router.include_router(agents_router)
router.include_router(tasks_router)
router.include_router(memories_router)
router.include_router(audit_router)
