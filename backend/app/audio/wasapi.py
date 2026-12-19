from collections import deque
from dataclasses import dataclass
import threading
from time import perf_counter_ns

import pyaudiowpatch as portaudio

from app.config import FRAME_MS, SOURCE_BUFFER_MS
from app.models import Audio, Device, DeviceKind


class AudioUnavailable(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class NativePacket:
    pcm: bytes
    frames: int
    captured_ns: int
    adc_delay: float
    overflow: bool


class NativeInput:
    def __init__(self, device: Device):
        self.device = device
        self.packets = deque(maxlen=SOURCE_BUFFER_MS // FRAME_MS)
        self._pa = portaudio.PyAudio()
        try:
            self._stream = self._pa.open(
                format=portaudio.paInt16, input=True, start=False,
                input_device_index=int(device.id.split(":")[1]), channels=device.channels,
                rate=device.sample_rate, frames_per_buffer=device.sample_rate * FRAME_MS // 1000,
                stream_callback=self._callback,
            )
            self._stream.start_stream()
        except BaseException:
            self._pa.terminate()
            raise

    def _callback(self, data, frame_count, time_info, status):
        overflow = bool(status & portaudio.paInputOverflow) or len(self.packets) == self.packets.maxlen
        delay = time_info["current_time"] - time_info["input_buffer_adc_time"]
        if not time_info["input_buffer_adc_time"]:
            delay = -1
        self.packets.append(NativePacket(data, frame_count, perf_counter_ns(), delay, overflow))
        return None, portaudio.paContinue

    def active(self) -> bool:
        try:
            return self._stream.is_active()
        except OSError:
            return False

    def close(self) -> None:
        try:
            self._stream.close()
        finally:
            self._pa.terminate()


class WasapiDevices:
    def __init__(self, enumerate_fn=None, open_fn=None):
        self._enumerate = enumerate_fn or self._enumerate_windows
        self._open = open_fn or NativeInput
        self._lock = threading.RLock()
        self._listed: dict[str, Device] = {}

    @staticmethod
    def _enumerate_windows() -> list[Device]:
        pa = portaudio.PyAudio()
        try:
            host = pa.get_host_api_info_by_type(portaudio.paWASAPI)
            try:
                default_loopback = pa.get_default_wasapi_loopback()["index"]
            except (LookupError, OSError):
                default_loopback = -1
            devices = []
            for info in pa.get_device_info_generator_by_host_api(host_api_index=host["index"]):
                if info["maxInputChannels"] <= 0:
                    continue
                kind = "loopback" if info["isLoopbackDevice"] else "mic"
                default_index = default_loopback if kind == "loopback" else host["defaultInputDevice"]
                devices.append(Device(
                    id=f"{kind}:{info['index']}", kind=kind, label=info["name"],
                    default=info["index"] == default_index,
                    sample_rate=round(info["defaultSampleRate"]), channels=info["maxInputChannels"],
                ))
            return devices
        finally:
            pa.terminate()

    def list(self) -> list[Device]:
        with self._lock:
            try:
                devices = sorted(self._enumerate(), key=lambda dev: (not dev.default, dev.kind, dev.label, dev.id))
            except OSError as exc:
                raise AudioUnavailable("无法枚举 WASAPI 设备") from exc
            self._listed = {device.id: device for device in devices}
            return devices

    def prepare(self, audio: Audio, existing: dict[DeviceKind, NativeInput]) -> dict[DeviceKind, NativeInput]:
        with self._lock:
            prepared = {}
            try:
                current = {device.id: device for device in self._enumerate()}
                for kind, device_id in (("loopback", audio.loopback_id), ("mic", audio.mic_id)):
                    if device_id is None:
                        continue
                    device = current.get(device_id)
                    listed = self._listed.get(device_id)
                    if device is None or listed is None or device.model_copy(update={"default": listed.default}) != listed:
                        raise AudioUnavailable("设备列表已变化，请刷新后重选")
                    previous = existing.get(kind)
                    if previous and previous.device.id == device_id and previous.active():
                        prepared[kind] = previous
                    else:
                        prepared[kind] = self._open(device)
                        if not prepared[kind].active():
                            raise AudioUnavailable("所选音频设备无法开始采集")
            except Exception as exc:
                for kind, stream in prepared.items():
                    if existing.get(kind) is not stream:
                        stream.close()
                if isinstance(exc, AudioUnavailable):
                    raise
                raise AudioUnavailable("无法打开所选 WASAPI 音频设备") from exc
            return prepared
