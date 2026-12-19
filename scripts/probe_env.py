"""Read-only Windows capability probe. Network checks are opt-in."""

import argparse
import csv
import ctypes as ct
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import platform
from secrets import choice
import shutil
import struct
import subprocess
import sys
import tempfile
import uuid
from ctypes import wintypes as wt
import zlib


def run(executable, *args, timeout=15, prompt=None, cwd=None, env=None):
    options = {"stdin": subprocess.DEVNULL} if prompt is None else {"input": prompt}
    return subprocess.run(
        [executable, *args], capture_output=True, encoding="utf-8", errors="replace",
        cwd=cwd, env=env, timeout=timeout, **options,
    )


def json_object(raw):
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def probe(function, *args):
    try:
        return function(*args)
    except subprocess.TimeoutExpired:
        return {"status": "timeout"}
    except OSError as exc:
        return {"status": "error", "os_code": getattr(exc, "winerror", exc.errno)}


def command_version(executable, flag="--version"):
    if executable is None:
        return {"status": "not_on_path"}
    result = run(executable, flag)
    if result.returncode:
        return {"status": "error", "exit_code": result.returncode}
    return {"status": "ok", "version": result.stdout.splitlines()[0] if result.stdout else None}


class GUID(ct.Structure):
    _fields_ = [("data1", ct.c_uint32), ("data2", ct.c_uint16),
                ("data3", ct.c_uint16), ("data4", ct.c_ubyte * 8)]

    @classmethod
    def parse(cls, value):
        return cls.from_buffer_copy(uuid.UUID(value).bytes_le)


class PropertyKey(ct.Structure):
    _fields_ = [("format_id", GUID), ("property_id", wt.DWORD)]


class PropertyValue(ct.Union):
    _fields_ = [("number", ct.c_uint32), ("string", ct.c_wchar_p),
                ("storage", ct.c_void_p * 2)]


class PropVariant(ct.Structure):
    _fields_ = [("kind", wt.WORD), ("reserved", wt.WORD * 3), ("value", PropertyValue)]


def com_call(interface, slot, result_type, arg_types=(), args=()):
    vtable = ct.cast(interface, ct.POINTER(ct.POINTER(ct.c_void_p))).contents
    method = ct.WINFUNCTYPE(result_type, ct.c_void_p, *arg_types)(vtable[slot])
    return method(interface, *args)


def endpoint_property(store, ole, key, expected_kind, field):
    value = PropVariant()
    try:
        com_call(store, 5, ct.HRESULT, (ct.POINTER(PropertyKey), ct.POINTER(PropVariant)),
                 (ct.byref(key), ct.byref(value)))  # IPropertyStore::GetValue
        if value.kind == expected_kind:
            return getattr(value.value, field)
        return None
    finally:
        ole.PropVariantClear(ct.byref(value))


def audio_endpoints(enumerator, ole, flow, show_names):
    form_key = PropertyKey(GUID.parse("1da5d803-d492-4edd-8c23-e0c0ffee7f0e"), 0)
    name_key = PropertyKey(GUID.parse("a45c254e-df1c-4efd-8020-67d146a850e0"), 14)
    form_factors = ("network", "speakers", "line", "headphones", "microphone", "headset",
                    "handset", "digital_passthrough", "spdif", "display_audio", "unknown")
    collection = ct.c_void_p()
    com_call(enumerator, 3, ct.HRESULT, (ct.c_int, wt.DWORD, ct.POINTER(ct.c_void_p)),
             (flow, 1, ct.byref(collection)))  # EnumAudioEndpoints, DEVICE_STATE_ACTIVE
    devices = []
    try:
        count = wt.UINT()
        com_call(collection, 3, ct.HRESULT, (ct.POINTER(wt.UINT),), (ct.byref(count),))  # GetCount
        for index in range(count.value):
            endpoint = ct.c_void_p()
            com_call(collection, 4, ct.HRESULT, (wt.UINT, ct.POINTER(ct.c_void_p)),
                     (index, ct.byref(endpoint)))  # Item
            try:
                store = ct.c_void_p()
                com_call(endpoint, 4, ct.HRESULT, (wt.DWORD, ct.POINTER(ct.c_void_p)),
                         (0, ct.byref(store)))  # OpenPropertyStore, STGM_READ
                try:
                    form = endpoint_property(store, ole, form_key, 19, "number")  # VT_UI4
                    label = "unknown" if form is None or form >= len(form_factors) else form_factors[form]
                    device = {"index": index, "form_factor": label}
                    if show_names:
                        device["name"] = endpoint_property(store, ole, name_key, 31, "string")  # VT_LPWSTR
                    devices.append(device)
                finally:
                    com_call(store, 2, wt.ULONG)  # IUnknown::Release
            finally:
                com_call(endpoint, 2, wt.ULONG)
    finally:
        com_call(collection, 2, wt.ULONG)
    return devices


def wasapi(show_names):
    if os.name != "nt":
        return {"status": "requires_windows"}
    ole = ct.oledll.ole32
    ole.CoUninitialize.restype = None
    ole.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
    try:
        enumerator = ct.c_void_p()
        clsid = GUID.parse("bcde0395-e52f-467c-8e3d-c4579291692e")
        iid = GUID.parse("a95664d2-9614-4f35-a746-de8db63617e6")
        ole.CoCreateInstance(ct.byref(clsid), None, 1, ct.byref(iid), ct.byref(enumerator))
        try:
            return {
                "status": "enumerated",
                "render_loopback_candidates": audio_endpoints(enumerator, ole, 0, show_names),
                "capture_endpoints": audio_endpoints(enumerator, ole, 1, show_names),
            }
        finally:
            com_call(enumerator, 2, wt.ULONG)
    finally:
        ole.CoUninitialize()


def nvidia_smi():
    executable = shutil.which("nvidia-smi")
    if not executable:
        return {"status": "not_on_path"}
    result = run(executable, "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader,nounits")
    if result.returncode:
        return {"status": "error", "exit_code": result.returncode}
    gpus = []
    for name, memory, driver in csv.reader(result.stdout.splitlines(), skipinitialspace=True):
        gpus.append({"name": name, "memory_mib": int(memory) if memory.isdecimal() else None, "driver": driver})
    return {"status": "ok", "devices": gpus}


def cuda_driver():
    if os.name != "nt":
        return {"status": "requires_windows"}
    cuda = ct.WinDLL("nvcuda.dll")
    count = ct.c_int()
    version = ct.c_int()
    for function, arg in ((cuda.cuInit, 0), (cuda.cuDriverGetVersion, ct.byref(version)),
                          (cuda.cuDeviceGetCount, ct.byref(count))):
        result = function(arg)
        if result:
            return {"status": "error", "call": function.__name__, "cuda_code": result}
    return {"status": "ok", "cuda_driver_api": f"{version.value // 1000}.{version.value % 1000 // 10}",
            "device_count": count.value}


def installed_packages():
    versions = {}
    for name in ("PyAudioWPatch", "SoundCard", "sounddevice", "numpy", "faster-whisper",
                 "ctranslate2", "torch", "openai-whisper", "onnxruntime-gpu", "webrtcvad-wheels"):
        try:
            versions[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            versions[name] = None
    return versions


def torch_cuda():
    result = run(sys.executable, "-P", "-c", """
import json
import torch

available = torch.cuda.is_available()
print(json.dumps({
    "status": "ok" if available else "unavailable",
    "torch_cuda_build": torch.version.cuda,
    "gpu_tensor_sum": torch.tensor([1, 2, 3], device="cuda").sum().item() if available else None,
}))
""", timeout=25)
    if result.returncode:
        return {"status": "error", "exit_code": result.returncode}
    return json_object(result.stdout) or {"status": "unexpected_output"}


def make_test_png(path):
    red = ("red", b"\xdc\x16\x23")
    blue = ("blue", b"\x12\x69\xe0")
    green = ("green", b"\x19\x9e\x36")
    color, rgb = choice((red, blue, green))
    count = choice((2, 3, 4))
    step = 64
    width, height = 320, 144
    centers = [width // 2 - (count - 1) * step // 2 + index * step for index in range(count)]
    rows = bytearray()
    for y in range(height):
        rows.append(0)  # unfiltered PNG scanline
        for x in range(width):
            is_circle = any((x - center) ** 2 + (y - height // 2) ** 2 <= 22 ** 2 for center in centers)
            rows.extend(rgb if is_circle else b"\xff\xff\xff")

    def chunk(tag, payload):
        return struct.pack("!I", len(payload)) + tag + payload + struct.pack("!I", zlib.crc32(tag + payload))

    path.write_bytes(b"\x89PNG\r\n\x1a\n"
                     + chunk(b"IHDR", struct.pack("!2I5B", width, height, 8, 2, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))
    return f"{color} {count}"


def codex_image(executable):
    if not executable:
        return {"status": "not_on_path"}
    with tempfile.TemporaryDirectory(prefix="study-probe-") as directory:
        expected = make_test_png(Path(directory) / "probe.png")
        result = run(
            executable, "-a", "never", "exec", "--skip-git-repo-check", "--sandbox", "read-only",
            "--ephemeral", "--ignore-user-config", "--json", "-i", "probe.png", "--", "-",
            cwd=directory, timeout=55,
            prompt=("Look at the attached image directly without using any tools. "
                    "Respond only with the lowercase English color of the circles, a space, "
                    "and their count as a digit."),
        )
    if result.returncode:
        output = (result.stderr + result.stdout).lower()
        reason = "cli_error"
        if "401 unauthorized" in output or "not logged in" in output:
            reason = "authentication"
        elif "429 too many requests" in output or "usage limit" in output:
            reason = "quota_or_rate_limit"
        elif "windows sandbox" in output or "sandbox setup" in output:
            reason = "sandbox"
        return {"status": "error", "exit_code": result.returncode, "reason": reason}

    events = [json_object(line) for line in result.stdout.splitlines()]
    items = [event.get("item", {}) for event in events if event.get("type") == "item.completed"]
    answers = [item.get("text", "") for item in items if item.get("type") == "agent_message"]
    if any(item.get("type") in {"command_execution", "mcp_tool_call", "web_search"} for item in items):
        return {"status": "unexpected_tool_use"}
    answer = " ".join(answers[-1].lower().strip("` \t\r\n.").split()) if answers else None
    return {"status": "pass" if answer == expected else "unexpected_answer", "expected": expected}


def lark_wiki(executable):
    if not executable:
        return {"status": "not_on_path"}
    env = os.environ.copy()
    env.update(LARKSUITE_CLI_NO_UPDATE_NOTIFIER="1", LARKSUITE_CLI_NO_SKILLS_NOTIFIER="1")
    result = run(executable, "wiki", "+space-list", "--as", "user", "--format", "json", "--page-all",
                 timeout=35, env=env)
    document = json_object(result.stdout)
    if not result.returncode and document.get("ok") is True:
        data = document.get("data", {})
        spaces = data.get("spaces")
        if spaces is None and document.get("meta", {}).get("count") == 0:
            spaces = []
        if isinstance(spaces, list):
            return {"status": "ok", "identity": "user", "listed_spaces": len(spaces),
                    "has_more": data.get("has_more") is True}
        return {"status": "unexpected_output"}
    error = (json_object(result.stderr) or document).get("error", {})
    response = {"status": "error", "exit_code": result.returncode}
    if isinstance(error, dict):
        if isinstance(error.get("code"), int):
            response["api_code"] = error["code"]
        if "wiki:space:retrieve" in (error.get("missing_scopes") or []):
            response["missing_scope"] = "wiki:space:retrieve"
        kind = error.get("type")
        if kind in {"authorization", "authentication", "config", "network"}:
            response["reason"] = kind
    return response


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--show-device-names", action="store_true", help="Include local endpoint labels")
    parser.add_argument("--codex-image", action="store_true", help="Send a synthetic PNG through codex exec")
    parser.add_argument("--lark-wiki", action="store_true", help="Read accessible Wiki spaces as the current user")
    args = parser.parse_args()

    cli = {name: shutil.which(name) for name in ("codex", "claude", "qwen", "agy", "paseo", "lark-cli")}
    packages = installed_packages()
    result = {
        "os": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "python": platform.python_version(),
        "node": probe(command_version, shutil.which("node")),
        "ffmpeg": probe(command_version, shutil.which("ffmpeg"), "-version"),
        "git": probe(command_version, shutil.which("git")),
        "wasapi": probe(wasapi, args.show_device_names),
        "nvidia_smi": probe(nvidia_smi),
        "cuda": probe(cuda_driver),
        "python_packages": packages,
        "torch_cuda": probe(torch_cuda) if packages["torch"] else {"status": "not_installed"},
        "agent_on_path": {name: cli[name] is not None for name in ("codex", "claude", "qwen", "agy", "paseo")},
        "paseo_home_present": (Path.home() / ".paseo").is_dir(),
        "codex": probe(command_version, cli["codex"]),
        "codex_image": probe(codex_image, cli["codex"]) if args.codex_image else {"status": "skipped"},
        "lark_cli": probe(command_version, cli["lark-cli"]),
        "lark_wiki": probe(lark_wiki, cli["lark-cli"]) if args.lark_wiki else {"status": "skipped"},
    }
    print(json.dumps(result, indent=2, ensure_ascii=True))


if __name__ == "__main__":
    main()
