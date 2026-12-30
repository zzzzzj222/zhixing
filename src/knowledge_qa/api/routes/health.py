"""进程健康检查；不代表索引或模型已就绪。"""

from fastapi import APIRouter, Request, Response

router = APIRouter(tags=["health"])


@router.get("/health")
def health() -> dict[str, str]:
    """作用：返回进程存活状态；参数：无；返回：状态与服务名称，不检测模型。"""
    return {"status": "ok", "service": "enterprise-knowledge-qa"}


@router.get("/health/deepseek")
async def deepseek_health(request: Request, response: Response):
    """只读本进程的熔断器状态，查询本身不发探测请求、不占用半开名额。"""
    response.headers["Cache-Control"] = "no-store"
    state = request.app.state
    return {
        "configured": bool(state.settings.deepseek_api_key.get_secret_value()),
        **state.model.circuit.snapshot(),
    }
