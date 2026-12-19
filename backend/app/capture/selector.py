import ctypes
from ctypes import wintypes
from io import BytesIO
import json
from pathlib import Path
import sys
from time import perf_counter_ns

from app.storage import atomic_write


def crop_box(
    first: tuple[int, int], last: tuple[int, int], origin: tuple[int, int], size: tuple[int, int],
) -> tuple[int, int, int, int] | None:
    width, height = size
    x1, x2 = sorted(max(0, min(width, x - origin[0])) for x in (first[0], last[0]))
    y1, y2 = sorted(max(0, min(height, y - origin[1])) for y in (first[1], last[1]))
    return (x1, y1, x2, y2) if x1 < x2 and y1 < y2 else None


def _select(output: Path, timeout: float) -> dict:
    from PIL import ImageGrab, ImageTk
    import tkinter as tk

    user32 = ctypes.windll.user32
    enable_dpi = user32.SetProcessDpiAwarenessContext
    enable_dpi.argtypes = (wintypes.HANDLE,)
    enable_dpi.restype = wintypes.BOOL
    if not enable_dpi(ctypes.c_void_p(-4)):
        raise RuntimeError("无法设置 Per-Monitor V2 DPI 感知")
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
    cropped = frozen.crop(box)
    buffer = BytesIO()
    cropped.save(buffer, format="PNG")
    atomic_write(output, buffer.getvalue())
    return {"state": "saved", "captured_ns": captured_ns, "width": cropped.width, "height": cropped.height}


def main() -> None:
    if sys.platform != "win32":
        raise RuntimeError("框选需要 Windows 桌面")
    print(json.dumps(_select(Path(sys.argv[1]), float(sys.argv[2]))), flush=True)


if __name__ == "__main__":
    main()
