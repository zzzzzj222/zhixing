import httpx
from fastapi import APIRouter, HTTPException, Request, UploadFile

from knowledge_qa.ingestion.service import ingest
from knowledge_qa.retrieval.opensearch import KeywordSearchError
from knowledge_qa.schemas.rag import DocumentInfo
from knowledge_qa.storage.files.local import delete_original

router = APIRouter(prefix="/documents", tags=["documents"])


@router.get("", response_model=list[DocumentInfo])
def list_documents(request: Request):
    """作用：处理 GET /documents，列出当前集合的已入库文档。
    参数：request 为 FastAPI 请求，用于取得应用内的向量库。
    返回：文档信息列表。
    """
    return request.app.state.store.documents()


@router.post("", response_model=DocumentInfo)
def upload_document(request: Request, file: UploadFile):
    """作用：处理文件上传并完成入库，将业务失败转换为 HTTP 错误。
    参数：request 提供应用配置和客户端；file 为 multipart 上传文件。
    返回：成功入库的文档信息；超限、格式或模型错误返回相应状态码。
    """
    state = request.app.state
    content = file.file.read(state.settings.max_upload_bytes + 1)
    if len(content) > state.settings.max_upload_bytes:
        raise HTTPException(413, "文件超过大小限制，默认最大 10 MB")
    try:
        return ingest(file.filename or "", content, state.settings, state.embedder, state.store)
    except KeywordSearchError as exc:
        raise HTTPException(503, "原文与向量已保存，关键词同步失败；恢复 OpenSearch 后重传同一文件即可重试") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, "本地 Embedding 调用失败，请检查 Ollama 和模型是否已就绪") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(500, "保存原文失败，请检查磁盘空间与目录权限") from exc


@router.delete("/{document_id}", status_code=204)
def delete_document(document_id: str, request: Request) -> None:
    """作用：处理 DELETE /documents/{document_id}，删除文档的向量和原文文件。
    参数：document_id 为文档标识；request 提供应用内的配置和向量库。
    返回：无内容；文档不存在返回 404，原文删除失败返回 500。
    """
    state = request.app.state
    if not state.store.contains(document_id):
        raise HTTPException(404, "文档不存在，可能已被删除；请刷新列表")
    keyword_error = None
    try:
        state.store.delete(document_id)
    except KeywordSearchError as exc:
        keyword_error = exc
    try:
        delete_original(state.store.raw_data_dir, document_id)
    except OSError as exc:
        raise HTTPException(500, "向量已删除，但原文文件删除失败，请检查目录权限") from exc
    if keyword_error:
        raise HTTPException(503, "原文与向量已删除，关键词同步失败；恢复 OpenSearch 后同步索引再查询") from keyword_error
