import ctypes
from ctypes import wintypes
from io import BytesIO
import json
from pathlib import Path
import sys
from time import perf_counter_ns

from app.models import Monitor, Region
from app.storage import atomic_write


def crop_box(
    first: tuple[int, int], last: tuple[int, int], origin: tuple[int, int], size: tuple[int, int],
) -> tuple[int, int, int, int] | None:
    width, height = size
    x1, x2 = sorted(max(0, min(width, x - origin[0])) for x in (first[0], last[0]))
    y1, y2 = sorted(max(0, min(height, y - origin[1])) for y in (first[1], last[1]))
    return (x1, y1, x2, y2) if x1 < x2 and y1 < y2 else None


def desktop_topology() -> list[Monitor]:
    user32 = ctypes.windll.user32
    shcore = ctypes.windll.shcore
    set_context = user32.SetThreadDpiAwarenessContext
    set_context.argtypes = (wintypes.HANDLE,)
    set_context.restype = wintypes.HANDLE
    previous = set_context(ctypes.c_void_p(-4))
    if not previous:
        raise RuntimeError("无法设置 Per-Monitor V2 DPI 感知")

    class MonitorInfo(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("monitor", wintypes.RECT), ("work", wintypes.RECT),
                    ("flags", wintypes.DWORD), ("device", wintypes.WCHAR * 32)]

    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HANDLE, wintypes.HDC,
                                       ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)
    get_info = user32.GetMonitorInfoW
    get_info.argtypes = (wintypes.HANDLE, ctypes.POINTER(MonitorInfo))
    get_info.restype = wintypes.BOOL
    dpi = shcore.GetDpiForMonitor
    dpi.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT))
    dpi.restype = ctypes.c_long
    monitors = []

    @callback_type
    def record(handle, _dc, _rect, _parameter):
        info = MonitorInfo()
        info.size = ctypes.sizeof(info)
        x, y = wintypes.UINT(), wintypes.UINT()
        if not get_info(handle, ctypes.byref(info)) or dpi(handle, 0, ctypes.byref(x), ctypes.byref(y)):
            return False
        rect = info.monitor
        monitors.append(Monitor(name=info.device, left=rect.left, top=rect.top,
                                width=rect.right - rect.left, height=rect.bottom - rect.top,
                                dpi_x=x.value, dpi_y=y.value, primary=bool(info.flags & 1)))
        return True

    try:
        enumerate_monitors = user32.EnumDisplayMonitors
        enumerate_monitors.argtypes = (wintypes.HDC, ctypes.POINTER(wintypes.RECT), callback_type, wintypes.LPARAM)
        enumerate_monitors.restype = wintypes.BOOL
        if not enumerate_monitors(None, None, record, 0) or not monitors:
            raise RuntimeError("无法获取显示器拓扑")
        return sorted(monitors, key=lambda monitor: monitor.name)
    finally:
        if not set_context(previous):
            raise RuntimeError("无法恢复 DPI 感知上下文")


def _select(output: Path | None, timeout: float) -> dict:
    from PIL import ImageGrab, ImageTk
    import tkinter as tk

    user32 = ctypes.windll.user32
    enable_dpi = user32.SetProcessDpiAwarenessContext
    enable_dpi.argtypes = (wintypes.HANDLE,)
    enable_dpi.restype = wintypes.BOOL
    if not enable_dpi(ctypes.c_void_p(-4)):
        raise RuntimeError("无法设置 Per-Monitor V2 DPI 感知")
    topology = desktop_topology() if output is None else None
    origin = (user32.GetSystemMetrics(76), user32.GetSystemMetrics(77))
    before = perf_counter_ns()
    frozen = ImageGrab.grab(all_screens=True)
    captured_ns = (before + perf_counter_ns()) // 2

    window = tk.Tk()
    window.withdraw()
    window.overrideredirect(True)
    window.attributes("-topmost", True)
    window.geometry(f"{frozen.width}x{frozen.height}+0+0")
    canvas = tk.Canvas(window, cursor="crosshair", highlightthickness=0, borderwidth=0)
    canvas.pack(fill="both", expand=True)
    image = ImageTk.PhotoImage(frozen, master=window)
    canvas.create_image(0, 0, anchor="nw", image=image)
    outline = canvas.create_rectangle(0, 0, 0, 0, outline="#49cbff", width=3, state="hidden")
    first = None
    box = None

    def start(event):
        nonlocal first
        first = (event.x_root, event.y_root)

    def move(event):
        if first is None:
            return
        bounds = crop_box(first, (event.x_root, event.y_root), origin, frozen.size)
        if bounds is not None:
            canvas.coords(outline, *bounds)
            canvas.itemconfigure(outline, state="normal")

    def finish(event):
        nonlocal box
        if first is not None:
            box = crop_box(first, (event.x_root, event.y_root), origin, frozen.size)
        window.quit()

    canvas.bind("<ButtonPress-1>", start)
    canvas.bind("<B1-Motion>", move)
    canvas.bind("<ButtonRelease-1>", finish)
    window.bind("<Escape>", lambda _: window.quit())
    window.protocol("WM_DELETE_WINDOW", window.quit)
    window.after(round(timeout * 1000), window.quit)
    get_ancestor = user32.GetAncestor
    get_ancestor.argtypes = (wintypes.HWND, wintypes.UINT)
    get_ancestor.restype = wintypes.HWND
    set_window_pos = user32.SetWindowPos
    set_window_pos.argtypes = (wintypes.HWND, wintypes.HWND, *([ctypes.c_int] * 4), wintypes.UINT)
    set_window_pos.restype = wintypes.BOOL

    window.deiconify()
    window.update_idletasks()
    hwnd = get_ancestor(window.winfo_id(), 2)
    if not set_window_pos(hwnd, ctypes.c_void_p(-1), *origin, *frozen.size, 0x0040):
        window.destroy()
        raise RuntimeError("无法定位虚拟桌面遮罩")
    window.focus_force()
    window.mainloop()
    window.destroy()

    if box is None:
        return {"state": "cancelled"}
    if output is None:
        if topology != desktop_topology():
            raise RuntimeError("框选期间显示器拓扑发生变化")
        left, top, right, bottom = box
        region = Region(left=left + origin[0], top=top + origin[1], width=right - left,
                        height=bottom - top, monitors=topology)
        return {"state": "selected", "region": region.model_dump(mode="json")}
    cropped = frozen.crop(box)
    buffer = BytesIO()
    cropped.save(buffer, format="PNG")
    atomic_write(output, buffer.getvalue())
    return {"state": "saved", "captured_ns": captured_ns, "width": cropped.width, "height": cropped.height}


def main() -> None:
    if sys.platform != "win32":
        raise RuntimeError("框选需要 Windows 桌面")
    output = None if sys.argv[1] == "--region" else Path(sys.argv[1])
    print(json.dumps(_select(output, float(sys.argv[2]))), flush=True)


if __name__ == "__main__":
    main()
