"""Collect third-party notices from the Windows build interpreter and npm install."""

from importlib import metadata
import json
from pathlib import Path
import platform
import re
import sys
import tkinter

import av
from av._core import library_meta


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
FRONTEND = ROOT / "frontend"
OUTPUT = HERE / "build/resources/THIRD-PARTY-NOTICES.txt"
LICENSE_FILE = re.compile(
    r"(?:licen[cs]e|copying|notice|thirdpartynotices|copyright)(?:\.(?:txt|md|rst|apache|bsd|lgpl))?",
    re.IGNORECASE,
)
TEST_ONLY = {"pytest", "pluggy", "iniconfig", "pygments", "httpx", "httpcore"}


def read_text(path: Path) -> str:
    text = path.read_text(encoding="utf-8-sig").strip()
    if not text or "\0" in text:
        raise ValueError(f"Invalid notice file: {path.name}")
    return text


def license_texts(paths) -> list[str]:
    # Match notice basenames, never every file beneath a licenses/ directory.
    # PyAV, for instance, installs AUTHORS.py and its compiled bytecode there.
    files = sorted(path for path in paths if LICENSE_FILE.fullmatch(path.name) and path.is_file())
    return list(dict.fromkeys(read_text(path) for path in files))


def python_licenses(name: str) -> list[str]:
    package = metadata.distribution(name)
    return license_texts(package.locate_file(item) for item in package.files or ())


def mit_notice(copyright_notice: str) -> str:
    # The two distributions below omit their MIT file. Reuse the same grant
    # from faster-whisper, replacing only the package-specific attribution.
    license_text, = python_licenses("faster-whisper")
    _, start, body = license_text.partition("Permission is hereby granted")
    if not start:
        raise ValueError("Missing MIT permission notice")
    return f"MIT License\n\n{copyright_notice}\n\n{start}{body}"


def python_notices():
    prefix = Path(sys.base_prefix)
    yield f"Python {platform.python_version()}", [read_text(prefix / "LICENSE.txt")]
    tk_folder = prefix / "tcl" / f"tk{tkinter.TkVersion}"
    yield f"Tcl/Tk {tkinter.Tcl().eval('info patchlevel')}", [read_text(tk_folder / "license.terms")]

    requirements = read_text(ROOT / "backend/requirements.txt")
    packages = {"pystray", "six", "pyinstaller"}
    for line in requirements.splitlines():
        name, separator, version = line.partition("==")
        if separator and name.lower() not in TEST_ONLY:
            if metadata.version(name) != version:
                raise ValueError(f"Build dependency does not match requirements: {name}")
            packages.add(name)

    for name in sorted(packages, key=str.casefold):
        version = metadata.version(name)
        texts = python_licenses(name)
        if not texts and (name, version) == ("ctranslate2", "4.6.3"):
            texts = [
                "https://github.com/OpenNMT/CTranslate2/blob/v4.6.3/LICENSE",
                mit_notice("Copyright (c) 2018-     SYSTRAN.\nCopyright (c) 2019-     The OpenNMT Authors."),
            ]
        if not texts and (name, version) == ("tokenizers", "0.23.3"):
            texts = [
                "https://github.com/huggingface/tokenizers/blob/v0.23.3/LICENSE",
                next(text for text in python_licenses("packaging") if text.startswith("Apache License")),
            ]
        display_name = {"av": "PyAV (av)", "ctranslate2": "CTranslate2"}.get(name, name)
        yield f"{display_name} {version}", texts

    # Include only library names and their reported licenses. The FFmpeg
    # configuration strings can contain absolute paths from the build host.
    libraries = [f"{name} — {info['license']}" for name, info in sorted(library_meta.items())]
    yield f"FFmpeg {av.ffmpeg_version_info} (PyAV)", [
        "\n".join(libraries),
        "https://ffmpeg.org/legal.html",
        f"https://ffmpeg.org/releases/ffmpeg-{av.ffmpeg_version_info}.tar.xz",
        *python_licenses("pystray"),  # GNU GPL v3 and LGPL v3 texts
    ]


def frontend_notices():
    packages = json.loads(read_text(FRONTEND / "package-lock.json"))["packages"]
    for path, record in sorted(packages.items()):
        if not path or record.get("dev") or "/@types/" in path:
            continue
        folder = (FRONTEND / path).resolve()
        if not folder.is_relative_to(FRONTEND / "node_modules"):
            raise ValueError("Invalid package directory")
        manifest = json.loads(read_text(folder / "package.json"))
        name, version = manifest["name"], manifest["version"]
        if version != record["version"]:
            raise ValueError(f"Frontend dependency does not match the lockfile: {name}")
        texts = license_texts(folder.iterdir())
        if not texts and (name, version) == ("remark-math", "6.0.0"):
            # The monorepo keeps the copyright notice at its root.
            author = manifest["author"].split(" (")[0]
            texts = [
                "https://github.com/remarkjs/remark-math/blob/main/license",
                mit_notice(f"Copyright (c) {author}"),
            ]
        yield f"{name} {version} ({record['license']})", texts


def main():
    sections = ["MLA 多模态学习助手 · 第三方组件许可说明"]
    for group, notices in (("运行环境及后端", python_notices()), ("前端运行依赖", frontend_notices())):
        sections.append(f"===== {group} =====")
        count = 0
        for title, texts in notices:
            if not texts:
                raise ValueError(f"Missing license text for {title}")
            sections.append(f"----- {title} -----")
            sections.extend(texts)
            count += 1
        print(f"{group} {count}")

    document = "\n\n".join(sections) + "\n"
    if re.search(r"(?i)\b[a-z]:[\\/]|file:///|/(?:Users|home)/", document):
        raise ValueError("Unexpected machine path in third-party notices")
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(document, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
