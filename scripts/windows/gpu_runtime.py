"""Prepare the Windows CUDA and PyAV libraries before starting the local service."""

import ctypes
from dataclasses import dataclass, replace
from hashlib import sha256
from http.client import HTTPException
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import BadZipFile, ZipFile


@dataclass(frozen=True)
class _Wheel:
    label: str
    path: str
    digest: str
    size: int
    libraries: tuple[str, ...]


# NVIDIA's win_amd64 wheels. Pin the PyPI file URL, SHA-256 and download size together.
_WHEELS = (
    _Wheel(
        "NVIDIA cuBLAS 12",
        "6c/54/fbfa3315b936d3358517f7da5f9f2557c279bf210e5261f0cf66cc0f9832/"
        "nvidia_cublas_cu12-12.8.3.14-py3-none-win_amd64.whl",
        "9ae5eae500aead01fc4bdfc458209df638b1a3551557ce11a78eea9ece602ae9",
        578_387_959,
        ("cublas64_12.dll", "cublasLt64_12.dll"),
    ),
    _Wheel(
        "NVIDIA cuDNN 9",
        "d0/ea/636cda41b3865caa0d43c34f558167304acde3d2c5f6c54c00a550e69ecd/"
        "nvidia_cudnn_cu12-9.7.1.26-py3-none-win_amd64.whl",
        "7b805b9a4cf9f3da7c5f4ea4a9dff7baf62d1a612d6154a7e0d2ea51ed296241",
        715_962_100,
        (
            "cudnn64_9.dll", "cudnn_adv64_9.dll", "cudnn_cnn64_9.dll",
            "cudnn_engines_precompiled64_9.dll", "cudnn_engines_runtime_compiled64_9.dll",
            "cudnn_graph64_9.dll", "cudnn_heuristic64_9.dll", "cudnn_ops64_9.dll",
        ),
    ),
    _Wheel(
        "NVIDIA CUDA Runtime 12",
        "16/ee/52508c74bee2a3de8d59c6fd9af4ca2f216052fa2bc916da3a6a7bb998af/"
        "nvidia_cuda_runtime_cu12-12.8.57-py3-none-win_amd64.whl",
        "89be637e3ee967323865b85e0f147d75f9a5bd98360befa37481b02dd57af8f5",
        944_309,
        ("cudart64_12.dll",),
    ),
    _Wheel(
        "NVIDIA CUDA NVRTC 12",
        "f8/5b/052d05aa068e4752415ad03bac58e852ea8bc17c9321e08546b3f261e47e/"
        "nvidia_cuda_nvrtc_cu12-12.8.61-py3-none-win_amd64.whl",
        "9c8887bf5e5dffc441018ba8c5dc59952372a6f4806819e8c1f03d62637dbeea",
        73_567_440,
        ("nvrtc64_120_0.dll", "nvrtc-builtins64_128.dll"),
    ),
)
_AUDIO_DLL_HANDLES = {}


def _audio_wheel():
    manifest = Path(__file__).with_name("av-libraries.txt")
    try:
        libraries = tuple(manifest.read_text(encoding="utf-8-sig").splitlines())
    except (OSError, UnicodeError) as exc:
        raise RuntimeError("无法读取音频运行库清单，请重新安装。") from exc
    if not libraries or any(Path(name).name != name or not name.endswith(".dll") for name in libraries):
        raise RuntimeError("音频运行库清单无效，请重新安装。")
    return _Wheel(
        "PyAV 音频运行库",
        "1e/b5/c114292cb58a7269405ae13b7ba48c7d7bfeebbb2e4e66c8073c065a4430/"
        "av-16.0.1-cp313-cp313-win_amd64.whl",
        "708a66c248848029bf518f0482b81c5803846f1b597ef8013b19c014470b620f",
        32_273_242,
        libraries,
    )


def _check_cancelled(cancelled):
    if cancelled.is_set():
        raise RuntimeError("已取消准备运行库。")


def _check_driver():
    driver_path = Path(os.environ["SystemRoot"]) / "System32" / "nvcuda.dll"
    version = ctypes.c_int()
    devices = ctypes.c_int()
    try:
        driver = ctypes.WinDLL(str(driver_path))
        if driver.cuDriverGetVersion(ctypes.byref(version)) or version.value < 12000:
            raise RuntimeError("当前驱动不支持 CUDA 12，请更新 NVIDIA 驱动后重试。")
        if driver.cuInit(0) or driver.cuDeviceGetCount(ctypes.byref(devices)) or not devices.value:
            raise RuntimeError("没有可用的 NVIDIA GPU，请检查显卡及驱动后重试。")
    except (OSError, AttributeError) as exc:
        raise RuntimeError("无法加载 NVIDIA 驱动，请安装或更新显卡驱动后重试。") from exc


def _download(wheel, target, report, cancelled):
    message = f"正在下载 {wheel.label}…"
    report(message, 0.0)
    _check_cancelled(cancelled)
    digest = sha256()
    received = 0
    last_percent = 0
    try:
        with urlopen("https://files.pythonhosted.org/packages/" + wheel.path, timeout=8) as response:
            with target.open("wb") as output:
                while chunk := response.read1(1024 * 1024):
                    _check_cancelled(cancelled)
                    received += len(chunk)
                    if received > wheel.size:
                        break
                    output.write(chunk)
                    digest.update(chunk)
                    percent = received * 100 // wheel.size
                    if percent > last_percent:
                        last_percent = percent
                        report(message, received / wheel.size)
    except (HTTPException, OSError) as exc:
        _check_cancelled(cancelled)
        raise RuntimeError(f"{wheel.label} 下载失败，请检查网络与可用磁盘空间后重试。") from exc
    _check_cancelled(cancelled)
    if received != wheel.size or digest.hexdigest() != wheel.digest:
        raise RuntimeError(f"{wheel.label} 下载校验失败，请重试。")


def _install(wheel, destination, report, cancelled):
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as directory:
        archive = Path(directory) / "runtime.whl"
        _download(wheel, archive, report, cancelled)
        report(f"正在解压 {wheel.label}…", None)
        staging = Path(directory) / "bin"
        staging.mkdir()
        with ZipFile(archive) as package:
            for entry in package.infolist():
                name = Path(entry.filename).name
                if name not in wheel.libraries and name.lower() != "license.txt":
                    continue
                with package.open(entry) as source, (staging / name).open("wb") as output:
                    while chunk := source.read(1024 * 1024):
                        _check_cancelled(cancelled)
                        output.write(chunk)
        _check_cancelled(cancelled)
        if not _complete(staging, wheel):
            raise RuntimeError(f"{wheel.label} 解压不完整，请重试。")
        # A virus scanner may hold newly extracted DLLs open briefly on Windows.
        destination.mkdir(exist_ok=True)
        for file in staging.iterdir():
            for attempt in range(15):
                _check_cancelled(cancelled)
                try:
                    file.replace(destination / file.name)
                    break
                except PermissionError:
                    if attempt == 14:
                        raise
                    cancelled.wait(0.2)


def _complete(directory, wheel):
    libraries = (directory / name for name in wheel.libraries)
    return all(path.is_file() and path.stat().st_size for path in libraries)


def prepare_gpu(settings, report, cancelled):
    """Return Settings pointing at local libraries or the pinned per-user cache."""
    _check_cancelled(cancelled)
    report("正在检查 NVIDIA 驱动及运行库…", None)
    _check_driver()
    paths = (Path(item.strip('"')) for item in os.get_exec_path())
    search = [path for path in paths if path.is_absolute()]
    candidates = tuple(dict.fromkeys((*settings.cuda_dll_dirs, *search)))
    audio = _audio_wheel()
    selected = []
    for wheel in (*_WHEELS, audio):
        _check_cancelled(cancelled)
        cached = settings.data_dir / "runtime" / wheel.digest[:16]
        try:
            # PyAV needs the exact set of hashed DLL names from the packaged extension.
            directory = cached
            if wheel is not audio:
                directory = next((path for path in candidates if _complete(path, wheel)), cached)
            if not _complete(directory, wheel):
                _install(wheel, cached, report, cancelled)
            if wheel is audio and directory not in _AUDIO_DLL_HANDLES:
                _AUDIO_DLL_HANDLES[directory] = os.add_dll_directory(str(directory))
        except (OSError, BadZipFile) as exc:
            raise RuntimeError(f"无法准备 {wheel.label}，请检查磁盘空间与目录权限后重试。") from exc
        selected.append(directory)

    _check_cancelled(cancelled)
    directories = tuple(dict.fromkeys(selected))
    # cuDNN also resolves sublibraries dynamically with LoadLibrary on Windows.
    os.environ["PATH"] = os.pathsep.join(dict.fromkeys([*map(str, directories), *os.get_exec_path()]))
    return replace(settings, cuda_dll_dirs=directories)
