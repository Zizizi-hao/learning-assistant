"""Resumable download of the five files in the pinned Whisper snapshot."""

from hashlib import file_digest
from http.client import HTTPException
from urllib.request import Request, urlopen

from app.config import MODEL_FILES, MODEL_REPO, MODEL_REVISION, MODEL_WEIGHTS_SHA256, REPO_ROOT


FILES = {
    "config.json": (2263, "b0253ea6c0d3bea6b1e19e91a02acfd3b53f4467362efcb5a3e6b16c9b3a9b7e"),
    "tokenizer.json": (2710337, "297b13372ac43916285644fb9687add3cc62ee2a1adb60da3dc25cc94c1871fd"),
    "vocabulary.json": (1068114, "c69260f2ab26d659b7c398f9a2b2b48ed0df16c3b47d7326782fd9cba71690c1"),
    "preprocessor_config.json": (340, "7ccc62c6f2765af1f3b46c00c9b5894426835a05021c8b9c01eecb6dfb542711"),
    "model.bin": (1617884929, MODEL_WEIGHTS_SHA256),
}


def _verified(path, size, digest):
    if not path.is_file() or path.stat().st_size != size:
        return False
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest() == digest


def _fetch(path, size, digest, report, cancelled):
    part = path.with_suffix(path.suffix + ".mla-part")
    offset = part.stat().st_size if part.exists() else 0
    if offset >= size:
        offset = 0
    url = f"https://huggingface.co/{MODEL_REPO}/resolve/{MODEL_REVISION}/{path.name}"
    label = f"正在下载语音模型 {path.name}"
    report(label, offset / size)
    request = Request(url, headers={"Range": f"bytes={offset}-"} if offset else {})
    with urlopen(request, timeout=20) as response:
        if response.status == 200:
            offset = 0
        elif response.status != 206 or not response.headers.get("Content-Range", "").startswith(f"bytes {offset}-"):
            raise RuntimeError("模型下载进度不一致，请重试。")
        with part.open("ab" if offset else "wb") as output:
            while chunk := response.read(1024 * 1024):
                if cancelled.is_set():
                    return
                offset += len(chunk)
                if offset > size:
                    raise RuntimeError("模型文件大小异常，请重试。")
                output.write(chunk)
                report(label, offset / size)
    if offset < size:
        raise RuntimeError("模型下载中断，请重试以继续下载。")
    if not _verified(part, size, digest):
        raise RuntimeError("语音模型校验失败，请检查网络后重试。")
    part.replace(path)


def prepare_model(directory, report, cancelled):
    if directory.resolve().is_relative_to(REPO_ROOT.resolve()) or set(MODEL_FILES) != FILES.keys():
        raise RuntimeError("请检查语音模型目录或安装包版本。")
    report("正在校验语音模型，首次使用需下载约 1.62 GB。")
    try:
        directory.mkdir(parents=True, exist_ok=True)
        for name, (size, digest) in FILES.items():
            if cancelled.is_set():
                return
            path = directory / name
            if not _verified(path, size, digest):
                _fetch(path, size, digest, report, cancelled)
    except (HTTPException, OSError) as exc:
        raise RuntimeError("无法准备语音模型，请检查 Hugging Face 网络连接、磁盘空间与写入权限后重试。") from exc
