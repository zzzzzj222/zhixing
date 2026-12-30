"""本地经营分析。文件在当次请求中使用，不加入文档库。"""

import httpx
from fastapi import APIRouter, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse

from knowledge_qa.business.analytics import MAX_BYTES, SAMPLE, AnalysisError, analyze
from knowledge_qa.qa.providers.deepseek import DeepSeekRejected, MissingAPIKey

router = APIRouter(prefix="/business", tags=["经营分析"])


@router.get("/sample.csv")
def download_sample():
    return FileResponse(SAMPLE, filename=SAMPLE.name, media_type="text/csv")


@router.post("/analyze")
def analyze_orders(request: Request, question: str = Form(""), file: UploadFile | None = None,
                   context: str | None = Form(None), use_model: bool = Form(False), remember: bool = Form(False)):
    if not 1 <= len(question.strip()) <= 500:
        raise HTTPException(422, "请输入 1–500 字的分析问题。")
    if context and len(context) > 2048:
        raise HTTPException(422, "上轮条件过长，请重置后重新提问。")
    if file is None:
        content = SAMPLE.read_bytes()
    else:
        if not (file.filename or "").lower().endswith(".csv"):
            raise HTTPException(422, "请上传 .csv 文件，可先下载示例模板。")
        limit = min(MAX_BYTES, request.app.state.settings.max_upload_bytes)
        content = file.file.read(limit + 1)
        if len(content) > limit:
            raise HTTPException(413, f"文件超过 {limit:,} 字节，请拆分后重试。")
    try:
        result=analyze(content, question, context, request.app.state.model if use_model else None, sample=file is None)
        if remember:
            item=("sample-" if file is None else "csv-")+result["context"]["dataset"]
            request.app.state.tasks.save_view("analysis",item,
                {"context":result["context"],"sample":file is None})
        return result
    except AnalysisError as exc:
        raise HTTPException(422, str(exc)) from exc
    except MissingAPIKey as exc:
        raise HTTPException(503, "未配置 DEEPSEEK_API_KEY，请关闭模型解析后重试。") from exc
    except DeepSeekRejected as exc:
        raise HTTPException(503, f"DeepSeek 返回 HTTP {exc.status_code}，请关闭模型解析或稍后重试。") from exc
    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError) as exc:
        raise HTTPException(502, "模型连接失败或返回了无效的分析条件，请改用本地解析。") from exc
