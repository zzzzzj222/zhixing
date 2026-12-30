"""单机办事助手。只读仓库样例，不写入工单或审批系统。"""

from fastapi import APIRouter, HTTPException

from knowledge_qa.business.guides import (
    FORMS,
    GuideForm,
    GuideInput,
    GuideResult,
    PolicyUnavailable,
    generate_guide,
)

router = APIRouter(prefix="/business", tags=["办事助手"])


@router.get("/guides")
def list_guides() -> list[GuideForm]:
    return FORMS


@router.post("/guide")
def guide(request: GuideInput) -> GuideResult:
    try:
        return generate_guide(request)
    except (PolicyUnavailable, OSError) as exc:
        raise HTTPException(503, "模拟制度文件缺失或版本不匹配，请核对原文后再办理。") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
