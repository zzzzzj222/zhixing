"""原文使用内容 ID 命名，上传文件名不参与磁盘路径。"""

from pathlib import Path
from tempfile import NamedTemporaryFile


def save_original(directory: Path, document_id: str, suffix: str, content: bytes) -> None:
    """作用：通过临时文件原子替换保存原文，避免留下未写完的文件。
    参数：directory 为原文目录；document_id 为安全哈希标识；suffix 为扩展名；content 为原文字节。
    返回：无；写入失败向调用方抛出异常并清理临时文件。
    """
    directory.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=directory, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(content)
        except Exception:
            handle.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(directory / f"{document_id}{suffix}")
    finally:
        temporary.unlink(missing_ok=True)


def delete_original(directory: Path, document_id: str) -> None:
    """作用：删除内容 ID 对应的原文文件，误传的资料不留在磁盘上。
    参数：directory 为原文目录；document_id 为安全哈希标识，后缀由上传时的扩展名决定。
    返回：无；文件不存在时忽略。
    """
    for path in directory.glob(f"{document_id}.*"):
        path.unlink(missing_ok=True)
