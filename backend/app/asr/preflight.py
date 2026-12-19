import argparse
import os
import sys

from app.config import MODEL_FILES, MODEL_REPO, MODEL_REVISION, REPO_ROOT, Settings
from .decoder import WhisperDecoder, validate_model


def download(settings: Settings) -> None:
    destination = settings.model_path.resolve()
    if destination.is_relative_to(REPO_ROOT.resolve()):
        raise ValueError("MLA_MODEL_PATH 必须位于仓库外")
    try:
        validate_model(destination)
    except RuntimeError:
        pass
    else:
        return
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("HF_HOME", str(settings.data_dir / "models" / "huggingface"))
    from huggingface_hub import snapshot_download

    snapshot_download(
        repo_id=MODEL_REPO, revision=MODEL_REVISION, local_dir=destination,
        allow_patterns=MODEL_FILES,
    )
    validate_model(destination)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="准备锁定版语音模型，或校验本机 GPU 实际解码。")
    parser.add_argument("--download", action="store_true", help="下载锁定修订到用户数据目录")
    args = parser.parse_args(argv)
    settings = Settings.from_env()
    try:
        if args.download:
            download(settings)
            print(f"已准备 {MODEL_REPO}@{MODEL_REVISION}")
        else:
            elapsed = WhisperDecoder(settings).warmup()
            print(f"CUDA FP16 GPU 解码预检通过，用时 {elapsed:.2f} 秒")
    except Exception as exc:
        if isinstance(exc, (RuntimeError, ValueError)) and str(exc).startswith(
            ("找不到", "无法载入", "锁定版", "GPU 预检", "MLA_MODEL_PATH")
        ):
            print(str(exc), file=sys.stderr)
        elif args.download:
            print(f"模型准备失败（{type(exc).__name__}）。请检查网络、数据目录和磁盘空间。", file=sys.stderr)
        else:
            print(f"CUDA GPU 解码失败（{type(exc).__name__}）。请检查驱动、CUDA 12、cuDNN 9 和可用显存。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
