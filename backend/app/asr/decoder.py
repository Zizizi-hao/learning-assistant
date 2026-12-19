import ctypes
from dataclasses import dataclass
from hashlib import file_digest
import json
from math import isfinite
import os
from pathlib import Path
import sys
import threading
from time import perf_counter

import numpy as np
from opencc import OpenCC
import regex

from app.config import (
    ASR_COMPUTE_TYPE, ASR_DEVICE, MODEL_FILES, MODEL_MEL_BINS, MODEL_WEIGHTS_SHA256, REPO_ROOT, SAMPLE_RATE, Settings,
)
from app.models import Segment

_CUDA_FILES = ("cublas64_12.dll", "cudnn64_9.dll")
_CUDA_LOCK = threading.Lock()
_DLL_DIRECTORIES = {}
_DLL_LIBRARIES = {}
_HAN_RUN = regex.compile(r"(?V1)[\p{sc=Han}&&\p{L}]+")
_LATIN = regex.compile(r"\p{sc=Latin}")
_OTHER_SCRIPT = regex.compile(
    r"(?V1)[[\p{L}\p{M}]--[\p{scx=Han}\p{scx=Latin}\p{scx=Common}\p{scx=Inherited}]]"
)
_TO_SIMPLIFIED = OpenCC("t2s")


def register_cuda(settings: Settings) -> None:
    if sys.platform != "win32":
        raise RuntimeError("GPU 预检需要 Windows x64 CUDA 12 运行时")
    torch_dirs = [
        Path(prefix) / "Lib" / "site-packages" / "torch" / "lib"
        for prefix in (sys.prefix, sys.base_prefix)
    ]
    paths = [Path(path) for path in os.environ.get("PATH", "").split(os.pathsep) if path]
    candidates = tuple(dict.fromkeys((*settings.cuda_dll_dirs, *torch_dirs, *paths)))
    with _CUDA_LOCK:
        for directory in candidates:
            if directory.is_dir() and any((directory / dll).is_file() for dll in _CUDA_FILES):
                if directory not in _DLL_DIRECTORIES:
                    _DLL_DIRECTORIES[directory] = os.add_dll_directory(str(directory))
        for file in _CUDA_FILES:
            if file not in _DLL_LIBRARIES:
                library = next((candidate / file for candidate in candidates if (candidate / file).is_file()), None)
                if library is None:
                    raise RuntimeError(f"找不到 {file}，请设置 MLA_CUDA_DLL_DIR 或 MLA_CUDA_DLL_DIRS")
                try:
                    _DLL_LIBRARIES[file] = ctypes.WinDLL(str(library))
                except OSError as exc:
                    raise RuntimeError(f"无法载入 {file} 或其依赖，请检查 CUDA 12 与 cuDNN 9") from exc


@dataclass(frozen=True, slots=True)
class Word:
    start_ms: int
    end_ms: int
    text: str


def validate_model(path: Path) -> None:
    if path.resolve().is_relative_to(REPO_ROOT.resolve()):
        raise RuntimeError("锁定版语音模型必须位于仓库外，请检查 MLA_MODEL_PATH")
    if not all((path / filename).is_file() for filename in MODEL_FILES):
        raise RuntimeError("锁定版语音模型文件不完整，请运行 setup_env.ps1")
    try:
        config = json.loads((path / "preprocessor_config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError("锁定版语音模型预处理配置无法读取，请运行 setup_env.ps1") from exc
    if not isinstance(config, dict) or config.get("feature_size") != MODEL_MEL_BINS:
        raise RuntimeError("锁定版语音模型需要 128 mel bins，请运行 setup_env.ps1")
    try:
        with (path / "model.bin").open("rb") as weights:
            digest = file_digest(weights, "sha256").hexdigest()
    except OSError as exc:
        raise RuntimeError("锁定版语音模型权重无法读取，请检查 MLA_MODEL_PATH") from exc
    if digest != MODEL_WEIGHTS_SHA256:
        raise RuntimeError("锁定版语音模型权重与指定修订不一致，请运行 setup_env.ps1")


class WhisperDecoder:
    def __init__(self, settings: Settings):
        validate_model(settings.model_path)
        register_cuda(settings)
        from faster_whisper import WhisperModel

        self.model = WhisperModel(
            str(settings.model_path), device=ASR_DEVICE, compute_type=ASR_COMPUTE_TYPE,
            local_files_only=True, num_workers=1,
        )

    def words(self, samples: np.ndarray) -> list[Word]:
        if not samples.any():
            return []
        from faster_whisper.audio import pad_or_trim
        from faster_whisper.tokenizer import Tokenizer

        audio = samples.astype(np.float32) / 32768
        features = self.model.feature_extractor(audio)
        if features.shape[-1] <= 1:
            return []
        # Match the first window in faster-whisper 1.2.1 generate_segments.
        # The extra feature frame is used for padding, outside the timed audio.
        encoder_output = self.model.encode(pad_or_trim(features[:, :-1]))
        probabilities = self.model.model.detect_language(encoder_output)[0]
        allowed = {
            token[2:-2]: score for token, score in probabilities
            if token in ("<|zh|>", "<|en|>") and isfinite(score) and score > 0
        }
        if not allowed:
            return []
        language = "zh" if allowed.get("zh", 0) >= allowed.get("en", 0) else "en"
        tokenizer = Tokenizer(self.model.hf_tokenizer, multilingual=True, task="transcribe", language=language)
        results = self.model.generate_segments(
            features, tokenizer, _transcription_options(tokenizer), log_progress=False,
            encoder_output=encoder_output,
        )
        words = []
        for result in results:
            for item in result.words or ():
                words.append(Word(round(item.start * 1000), round(item.end * 1000), item.word))
        return words

    def warmup(self) -> float:
        positions = np.arange(SAMPLE_RATE * 2) / SAMPLE_RATE
        audio = (np.sin(2 * np.pi * 200 * positions) * 2048).astype(np.int16)
        start = perf_counter()
        self.words(audio)
        return perf_counter() - start


def _transcription_options(tokenizer):
    from faster_whisper.transcribe import TranscriptionOptions, get_suppressed_tokens

    # Retain the pinned transcribe defaults with the existing streaming settings.
    return TranscriptionOptions(
        beam_size=1, best_of=5, patience=1, length_penalty=1, repetition_penalty=1,
        no_repeat_ngram_size=0, log_prob_threshold=-1.0, no_speech_threshold=0.6,
        compression_ratio_threshold=2.4, condition_on_previous_text=False,
        prompt_reset_on_temperature=0.5, temperatures=[0.0, 0.2, 0.4, 0.6, 0.8, 1.0],
        initial_prompt=None, prefix=None, suppress_blank=True,
        suppress_tokens=get_suppressed_tokens(tokenizer, [-1]),
        without_timestamps=False, max_initial_timestamp=1.0, word_timestamps=True,
        prepend_punctuations="\"'“¿([{-", append_punctuations="\"'.。,，!！?？:：”)]}、",
        multilingual=False, max_new_tokens=None, clip_timestamps="0",
        hallucination_silence_threshold=None, hotwords=None,
    )


def script_language(text: str) -> str:
    chinese = _HAN_RUN.search(text) is not None
    english = _LATIN.search(text) is not None
    if chinese and english:
        return "mixed"
    if chinese:
        return "zh"
    return "en" if english else "und"


def decode_segment(decoder, chunk) -> Segment | None:
    selected = []
    for word in decoder.words(chunk.samples):
        start_ms = chunk.decode_start_ms + word.start_ms
        end_ms = chunk.decode_start_ms + word.end_ms
        midpoint = (start_ms + end_ms) / 2
        if chunk.start_ms <= midpoint < chunk.end_ms:
            selected.append(Word(max(start_ms, chunk.start_ms), min(end_ms, chunk.end_ms), word.text))
    text = _OTHER_SCRIPT.sub("", "".join(word.text for word in selected))
    if not text.strip():
        return None
    start_ms = min(word.start_ms for word in selected)
    end_ms = max(word.end_ms for word in selected)
    if start_ms >= end_ms:
        return None
    text = _HAN_RUN.sub(lambda match: _TO_SIMPLIFIED.convert(match[0]), text)
    return Segment(
        id=chunk.id, start_ms=start_ms, end_ms=end_ms, text=text,
        lang=script_language(text), source=chunk.source,
    )
