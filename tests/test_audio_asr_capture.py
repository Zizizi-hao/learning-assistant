import asyncio
from collections import deque
from hashlib import sha256
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import numpy as np
import pytest

from app.asr import Transcriber
from app.asr.decoder import WhisperDecoder, Word, decode_segment, script_language
from app.asr import preflight
from app.asr.vad import SpeechChunk, VadSegmenter
from app.audio import AudioCapture, AudioUnavailable, LessonClock, PCMFrame, WasapiDevices
from app.audio.mixer import SourceTimeline, mix_samples
from app.audio.wasapi import NativePacket
from app.capture import SelectionError, context_bounds, select_image
from app.capture.selector import crop_box
from app.config import MODEL_FILES, Settings
from app.models import Audio, Device


def device(kind, index=0, label=None, default=True):
    return Device(
        id=f"{kind}:{index}", kind=kind, label=label or kind, default=default,
        sample_rate=48_000, channels=2,
    )


class FakeInput:
    def __init__(self, selected):
        self.device = selected
        self.packets = deque()
        self.closed = False
        self.disconnected = False

    def active(self):
        return not (self.closed or self.disconnected)

    def close(self):
        self.closed = True


def selection(mode):
    return Audio(
        mode=mode, loopback_id="loopback:0" if mode != "mic" else None,
        mic_id="mic:0" if mode != "system" else None,
    )


def test_device_identity_recheck_and_failed_switch_keeps_previous_stream():
    devices = [device("mic", default=False), device("loopback")]
    catalog = WasapiDevices(lambda: devices, FakeInput)
    assert [item.kind for item in catalog.list()] == ["loopback", "mic"]
    opened = catalog.prepare(selection("system"), {})
    original = opened["loopback"]
    devices[0] = device("mic", label="不同设备")
    with pytest.raises(AudioUnavailable):
        catalog.prepare(selection("mix"), opened)
    assert original.active()
    catalog.list()
    updated = catalog.prepare(selection("mix"), opened)
    assert updated["loopback"] is original
    assert updated["mic"].active()


def test_switch_boundary_and_device_loss():
    devices = [device("mic"), device("loopback")]
    inputs = {}
    cut = []
    lost = Event()
    frames = []

    def open_device(selected):
        inputs[selected.kind] = FakeInput(selected)
        return inputs[selected.kind]

    catalog = WasapiDevices(lambda: devices, open_device)
    catalog.list()
    feed = AudioCapture(catalog, selection("system"), frames.append, lambda _: None, lambda _: lost.set(), cut.append)
    try:
        boundary = feed.switch(selection("mix"))
        assert cut == [boundary]
        assert boundary % 20 == 0
        inputs["loopback"].disconnected = True
        inputs["mic"].disconnected = True
        assert lost.wait(2)
    finally:
        feed.close()
    assert all(item.closed for item in inputs.values())


def test_native_resample_clock_mix_and_dropped_gap():
    source = FakeInput(device("mic"))
    clock = LessonClock(10**9)
    timeline = SourceTimeline(source)
    pcm = np.full(960 * 2, 1500, dtype="<i2").tobytes()
    for index in range(3):
        source.packets.append(NativePacket(
            pcm, 960, clock.origin_ns + (index + 1) * 20_000_000, 0.02, index == 0,
        ))
    timeline.drain(clock, 0)
    assert timeline.ready(640)
    row, gap = timeline.frame(0, True)
    assert gap == "buffer_overrun"
    assert row.size == 320
    assert (row > 0).all()
    row, gap = timeline.frame(320, True)
    assert gap is None
    assert np.all(mix_samples([row, -row]) == 0)
    assert timeline.frame(960, False)[1] == "device_lost"
    silent = SourceTimeline(FakeInput(device("loopback")))
    row, gap = silent.frame(0, True)
    assert row.max() == 0
    assert gap is None


def frame(index, voiced=True):
    return PCMFrame(index * 20, np.full(320, 1000 if voiced else 0, dtype=np.int16), "mix")


def test_vad_preroll_preview_silence_and_forced_overlap():
    vad = VadSegmenter(lambda pcm: bool(pcm[0]))
    for index in range(15):
        assert vad.feed(frame(index, False)) == (None, None)
    for index in range(15, 100):
        final, preview = vad.feed(frame(index))
        assert final is None
        if preview is not None:
            assert preview.start_ms == 100
            break
    assert preview is not None
    assert preview.end_ms == 1600
    for silent_index in range(index + 1, index + 26):
        final, _ = vad.feed(frame(silent_index, False))
    assert final.id == preview.id
    assert final.end_ms == 2100
    assert vad.frontier == 2100

    vad = VadSegmenter(lambda _: True)
    for index in range(400):
        final, _ = vad.feed(frame(index))
    assert final.end_ms == 8000
    vad.feed(frame(400))
    next_chunk = vad.seal(8020)
    assert next_chunk.id != final.id
    assert (next_chunk.decode_start_ms, next_chunk.start_ms, next_chunk.end_ms) == (7700, 8000, 8020)


def test_decode_assigns_words_by_midpoint_and_keeps_mixed_script():
    class FakeDecoder:
        def words(self, samples):
            return [
                Word(0, 100, " 上段"), Word(285, 335, " 調整 PID 與"),
                Word(335, 380, "\tgain_K=0.25，使用 C++。 ガー한글Жمَ é e\u0301 "),
            ]

    chunk = SpeechChunk(str(uuid4()), 7700, 8000, 8090, np.zeros(6240, np.int16), "system")
    final = decode_segment(FakeDecoder(), chunk)
    assert (final.start_ms, final.end_ms, final.lang) == (8000, 8080, "mixed")
    assert final.text == " 调整 PID 与\tgain_K=0.25，使用 C++。  é e\u0301 "
    assert [script_language(text) for text in ("控制", "gain", "42")] == ["zh", "en", "und"]


def test_decode_discards_segments_with_no_allowed_text():
    decoder = SimpleNamespace(words=lambda _: [Word(10, 20, " ガー한글 ")])
    chunk = SpeechChunk(str(uuid4()), 0, 0, 100, np.zeros(1600, np.int16), "system")
    assert decode_segment(decoder, chunk) is None


@pytest.mark.parametrize(("zh", "en", "language"), [
    (0.12, 0.08, "zh"), (0.08, 0.12, "en"), (0.1, 0.1, "zh"), (0, float("nan"), None),
])
def test_whisper_shares_one_encoding_and_selects_only_supported_language(zh, en, language):
    calls = []
    features = np.tile(np.array([1, 2, 9], dtype=np.float32), (128, 1))
    encoded = object()

    def feature_extractor(audio):
        calls.append("features")
        assert np.all(audio == 0.5)
        return features

    def encode(window):
        calls.append("encode")
        assert window.shape == (128, 3000)
        np.testing.assert_array_equal(window[:, :2], features[:, :2])
        assert not window[:, 2:].any()
        return encoded

    def detect_language(encoder_output):
        calls.append("detect")
        assert encoder_output is encoded
        return [[("<|ja|>", 0.8), ("<|en|>", en), ("<|zh|>", zh)]]

    def generate_segments(mel, tokenizer, options, *, log_progress, encoder_output):
        calls.append("generate")
        assert mel is features and encoder_output is encoded
        assert tokenizer.language_code == language and tokenizer.language == language_ids[language]
        assert tokenizer.task == language_ids["transcribe"]
        assert options.beam_size == 1 and options.word_timestamps and options.no_speech_threshold == 0.6
        assert not options.condition_on_previous_text and not options.multilingual and not log_progress
        assert options.initial_prompt is options.hotwords is None
        assert 40 in options.suppress_tokens
        word = SimpleNamespace(start=0.02, end=0.06, word="PID")
        yield SimpleNamespace(words=[word])

    language_ids = {"en": 10, "zh": 20, "transcribe": 30}
    hf_tokenizer = SimpleNamespace(
        token_to_id=lambda token: language_ids.get(token[2:-2], 50),
        encode=lambda *args, **kwargs: SimpleNamespace(ids=[40]),
    )
    decoder = WhisperDecoder.__new__(WhisperDecoder)
    decoder.model = SimpleNamespace(
        feature_extractor=feature_extractor, encode=encode, model=SimpleNamespace(detect_language=detect_language),
        hf_tokenizer=hf_tokenizer, generate_segments=generate_segments,
    )
    assert decoder.words(np.zeros(320, np.int16)) == []
    assert not calls
    result = decoder.words(np.full(320, 16_384, np.int16))
    assert result == ([Word(20, 60, "PID")] if language else [])
    assert calls == ["features", "encode", "detect"] + (["generate"] if language else [])


def test_transcriber_drains_final_before_advancing_watermark():
    decoding = Event()
    release = Event()
    finalized = []

    class FakeDecoder:
        def words(self, samples):
            decoding.set()
            assert release.wait(2)
            return [Word(10, 30, "测试")]

    worker = Transcriber(FakeDecoder(), finalized.append, lambda _: None, pytest.fail, VadSegmenter(lambda x: bool(x[0])))
    try:
        for index in range(30):
            worker.feed(frame(index, index < 4))
        assert decoding.wait(2)
        assert worker.status() == (0, 580)
    finally:
        release.set()
        assert worker.close(600, timeout=2)
    assert worker.status() == (600, 0)
    assert finalized[0].text == "测试"


def test_crop_box_virtual_origin_esc_empty_and_window():
    assert crop_box((-100, 500), (-500, 50), (-550, -200), (1920, 1080)) == (50, 250, 450, 700)
    assert crop_box((-100, 0), (-100, 12), (-550, -200), (1920, 1080)) is None
    assert context_bounds(40_000, 30_000, 15_000, 46_000) == (10_000, 46_000)
    assert context_bounds(1000, 30_000, 0, None) == (0, 1000)


def test_selector_save_cancel_and_timeout(tmp_path):
    class FakeProcess:
        returncode = None

        def __init__(self, path, outcome):
            self.path, self.outcome = path, outcome
            self.killed = False

        async def communicate(self):
            if self.outcome == "hang":
                await asyncio.Event().wait()
            self.returncode = int(self.outcome == "fail")
            if self.outcome == "saved":
                self.path.write_bytes(b"png")
            info = {"state": self.outcome}
            if self.outcome == "saved":
                info.update(captured_ns=2_000_000_000, width=14, height=18)
            return json.dumps(info).encode(), None

        def kill(self):
            self.killed = True

        async def wait(self):
            self.returncode = -1

    destination = tmp_path / "images" / "capture.png"
    processes = []

    def spawner(outcome):
        async def spawn(*args, **kwargs):
            process = FakeProcess(Path(args[-2]), outcome)
            processes.append(process)
            return process
        return spawn

    clock = LessonClock(1_000_000_000)
    saved = asyncio.run(select_image(destination, clock, spawn=spawner("saved")))
    assert (saved.at_ms, saved.width, saved.height) == (1000, 14, 18)
    assert destination.read_bytes() == b"png"
    assert asyncio.run(select_image(destination, clock, spawn=spawner("cancelled"))) is None
    assert asyncio.run(select_image(destination, clock, timeout=-0.99, spawn=spawner("hang"))) is None
    assert processes[-1].killed
    with pytest.raises(SelectionError):
        asyncio.run(select_image(destination, clock, spawn=spawner("fail")))
    assert list(destination.parent.iterdir()) == [destination]


def test_preflight_dispatch_and_failure(monkeypatch):
    calls = []

    class FakeDecoder:
        def __init__(self, _):
            calls.append("cuda")

        def warmup(self):
            raise RuntimeError("找不到 cudnn64_9.dll")

    monkeypatch.setattr(preflight, "download", lambda _: calls.append("download"))
    monkeypatch.setattr(preflight, "WhisperDecoder", FakeDecoder)
    assert preflight.main(["--download"]) == 0
    assert preflight.main([]) == 1
    assert calls == ["download", "cuda"]


def test_preflight_downloads_and_validates_locked_model_files(tmp_path, monkeypatch):
    settings = Settings(tmp_path, tmp_path / "models" / "turbo")
    weights = b"synthetic model"
    monkeypatch.setenv("HF_HOME", str(tmp_path / "models" / "huggingface"))
    monkeypatch.setattr("app.asr.decoder.MODEL_WEIGHTS_SHA256", sha256(weights).hexdigest())
    calls = []

    def snapshot_download(**kwargs):
        calls.append(kwargs)
        settings.model_path.mkdir(parents=True, exist_ok=True)
        for filename in MODEL_FILES:
            (settings.model_path / filename).write_bytes(weights if filename == "model.bin" else b"{}")
        (settings.model_path / "preprocessor_config.json").write_text('{"feature_size": 128}', encoding="utf-8")

    monkeypatch.setattr("huggingface_hub.snapshot_download", snapshot_download)
    preflight.download(settings)
    preflight.download(settings)
    assert calls == [{
        "repo_id": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
        "revision": "0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf",
        "local_dir": settings.model_path,
        "allow_patterns": ("config.json", "model.bin", "tokenizer.json", "vocabulary.json", "preprocessor_config.json"),
    }]
    (settings.model_path / "model.bin").write_bytes(b"different revision")
    with pytest.raises(RuntimeError, match="权重与指定修订不一致"):
        WhisperDecoder(settings)
    (settings.model_path / "preprocessor_config.json").write_text('{"feature_size": 80}', encoding="utf-8")
    with pytest.raises(RuntimeError, match="128 mel bins"):
        WhisperDecoder(settings)
    (settings.model_path / "vocabulary.json").unlink()
    with pytest.raises(RuntimeError, match="模型文件不完整"):
        WhisperDecoder(settings)
