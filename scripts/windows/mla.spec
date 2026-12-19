from pathlib import Path
import shutil
import sysconfig

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, copy_metadata


here = Path(SPECPATH)
root = here.parents[1]
backend = root / "backend"
resources = here / "build" / "resources"
av_libs = Path(sysconfig.get_path("platlib")) / "av.libs"
av_files = sorted(path.name for path in av_libs.glob("*.dll"))
if not av_files:
    raise RuntimeError("Unable to locate PyAV runtime libraries")
av_manifest = resources / "av-libraries.txt"
av_manifest.write_text("\n".join(av_files), encoding="ascii")
assets = [
    (str(av_manifest), "."),
    (str(backend / "app/storage/schema.sql"), "app/storage"),
    (str(resources / "version.txt"), "."),
    *collect_data_files("opencc", includes=["clib/share/opencc/*"]),
    *copy_metadata("webrtcvad-wheels"),
    *copy_metadata("faster-whisper"),
    *copy_metadata("ctranslate2"),
]

main = Analysis(
    [str(here / "desktop.py")],
    pathex=[str(backend), str(here)],
    binaries=collect_dynamic_libs("ctranslate2"),
    datas=assets,
    hiddenimports=[
        "pystray._win32", "PIL.IcoImagePlugin", "PIL.ImageTk",
        "opencc.clib.opencc_clib", "uvicorn.logging", "uvicorn.loops.asyncio",
        "uvicorn.lifespan.on", "uvicorn.protocols.http.h11_impl",
        "uvicorn.protocols.websockets.websockets_impl",
        "huggingface_hub._snapshot_download", "huggingface_hub.file_download",
    ],
    excludes=["pytest", "IPython", "matplotlib", "torch", "tensorflow", "transformers"],
)
capture = Analysis(
    [str(here / "capture_helper.py")],
    pathex=[str(backend), str(backend / "app/capture")],
    excludes=["pytest"],
)

# OpenCC's package hook also collects its SDK, build files and command-line tools.
for analysis in (main, capture):
    for collection in (analysis.datas, analysis.binaries):
        collection[:] = [
            item for item in collection
            if not Path(item[0]).as_posix().startswith(("opencc/clib/bin/", "opencc/clib/lib/", "opencc/clib/include/"))
            and Path(item[0]).name.lower() != "cudnn64_9.dll"
            and Path(item[0]).name not in av_files
        ]


def executable(analysis, name, console):
    return EXE(
        PYZ(analysis.pure), analysis.scripts, [],
        name=name, console=console, exclude_binaries=True,
        icon=str(resources / "mla.ico"), upx=False,
    )


bundle = COLLECT(
    executable(main, "MLA", False), executable(capture, "MLA-Select", True),
    main.binaries, main.datas, capture.binaries, capture.datas, name="MLA", upx=False,
)

# app.config derives its resource root from _internal/app/config.py.
target = Path(DISTPATH) / "MLA"
for relative in ("prompts/screenshot_analysis.md", "prompts/screenshot_schema.json",
                 "prompts/note_synthesis.md", "templates/study-note.md.j2"):
    path = target / relative
    path.parent.mkdir(exist_ok=True)
    shutil.copyfile(root / relative, path)
shutil.copytree(resources / "frontend", target / "frontend/dist")
