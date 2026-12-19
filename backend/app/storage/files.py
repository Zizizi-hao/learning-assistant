from collections.abc import Iterable
import hashlib
import os
from pathlib import Path
import tempfile

from pydantic import TypeAdapter

from app.models import ID

_id_adapter = TypeAdapter(ID)


def session_dir(root: Path, session_id: str) -> Path:
    return root / _id_adapter.validate_python(session_id, strict=True)


def capture_file(root: Path, session_id: str, capture_id: str) -> Path:
    return session_dir(root, session_id) / "images" / f"{_id_adapter.validate_python(capture_id, strict=True)}.png"


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def note_digest(markdown: bytes, images: Iterable[Path], flowchart: str = "") -> str:
    digest = hashlib.sha256(hashlib.sha256(markdown).hexdigest().encode("ascii"))
    for path in sorted(images, key=Path.as_posix):
        with path.open("rb") as image:
            digest.update(hashlib.file_digest(image, "sha256").hexdigest().encode("ascii"))
    if flowchart:
        digest.update(b":mermaid:")
        digest.update(hashlib.sha256(flowchart.encode("utf-8")).hexdigest().encode("ascii"))
    return digest.hexdigest()
