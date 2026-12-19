"""Windows launcher. Keep all Tk operations on the main thread."""

from functools import partial
import os
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event, Thread
import tkinter as tk
from tkinter import ttk

from PIL import Image, ImageDraw, ImageTk


APP_NAME = "多模态学习助手"
HOME_URL = "http://127.0.0.1:8765/"
RELEASES_URL = "https://github.com/Zizizi-hao/learning-assistant/releases"


def _icon_image():
    image = Image.new("RGBA", (128, 128))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((2, 2, 125, 125), radius=34, fill="#4b4bbb")
    for x, height in zip((28, 46, 64, 82, 100), (24, 48, 80, 40, 60)):
        draw.rounded_rectangle((x - 5, 64 - height // 2, x + 5, 64 + height // 2), 5, "white")
    return image


def run_ui(launch, data_dir, version) -> None:
    """Run launch(report, cancelled) in a worker and wait for it on exit."""
    window = tk.Tk()
    window.title(f"{APP_NAME}  ·  {version}")
    window.resizable(False, False)
    image = _icon_image()
    icon = ImageTk.PhotoImage(image.resize((36, 36), Image.Resampling.LANCZOS))
    window.iconphoto(True, icon)

    panel = ttk.Frame(window, padding=22)
    panel.pack()
    ttk.Label(panel, image=icon).grid(row=0, column=0, sticky="w")
    ttk.Label(panel, text=APP_NAME, foreground="#20283b", font=("Microsoft YaHei UI", 15, "bold")).grid(
        row=0, column=1, columnspan=2, padx=12, sticky="w"
    )
    panel.columnconfigure(1, weight=1)
    status = ttk.Label(panel, wraplength="280p", justify="left", foreground="#38435a")
    status.grid(row=1, column=0, columnspan=4, sticky="w", pady=(18, 12))
    bar = ttk.Progressbar(panel, length="280p", maximum=1)
    bar.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(0, 16))
    action = ttk.Button(panel, text="打开主界面")
    action.grid(row=3, column=2, padx=(0, 8))
    exit_button = ttk.Button(panel, text="退出")
    exit_button.grid(row=3, column=3)

    events = SimpleQueue()
    cancelled = Event()
    ready = False
    tray = None

    def show_window():
        window.deiconify()
        window.lift()

    def open_target(target):
        try:
            os.startfile(target)
        except OSError:
            status.configure(text=f"无法自动打开，请手动访问 {target}")
            show_window()
            return False
        return True

    def open_home():
        if not ready or cancelled.is_set():
            show_window()
        elif open_target(HOME_URL):
            window.iconify()

    def open_notes():
        notes = Path(data_dir) / "sessions"
        try:
            notes.mkdir(parents=True, exist_ok=True)
        except OSError:
            status.configure(text="无法访问笔记目录，请检查本机数据目录的写入权限。")
            show_window()
            return
        open_target(notes)

    def close():
        if cancelled.is_set():
            return
        cancelled.set()
        if not worker.is_alive():
            window.quit()
            return
        show_window()
        action.configure(state="disabled")
        exit_button.configure(state="disabled")
        show_progress("正在关闭本机服务，请稍候。")

    def tray_unavailable():
        if ready and not cancelled.is_set():
            status.configure(text="系统托盘暂时不可用。请使用此窗口打开主界面或退出。")
            show_window()

    def show_icon(icon):
        if cancelled.is_set():
            icon.stop()
            return
        try:
            icon.visible = True
        except OSError:
            icon.stop()

    def run_tray():
        nonlocal tray
        try:
            import pystray

            menu = pystray.Menu(
                pystray.MenuItem("打开主界面", lambda: events.put(open_home), default=True),
                pystray.MenuItem("打开笔记目录", lambda: events.put(open_notes)),
                pystray.MenuItem("查看发布版本", lambda: events.put(partial(open_target, RELEASES_URL))),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("退出", lambda: events.put(close)),
            )
            tray = pystray.Icon("MLA", image, APP_NAME, menu)
            tray.run(setup=show_icon)
        except (ImportError, OSError, RuntimeError):
            events.put(tray_unavailable)
        else:
            if not cancelled.is_set():
                events.put(tray_unavailable)

    # Win32 uses its own message loop. A failed tray startup must not strand a
    # non-daemon pystray setup thread, or interfere with the service shutdown.
    tray_thread = Thread(target=run_tray, name="MLA-tray", daemon=True)

    def show_progress(message, fraction=None):
        bar.grid()
        bar.stop()
        if fraction is None:
            bar.configure(mode="indeterminate", maximum=100)
            bar.start()
        else:
            fraction = max(0, min(1, fraction))
            bar.configure(mode="determinate", maximum=1, value=fraction)
            message = f"{message}  {fraction:.0%}"
        status.configure(text=message)

    def update(message, fraction):
        nonlocal ready
        if cancelled.is_set():
            return
        if message == "ready":
            ready = True
            bar.stop()
            bar.grid_remove()
            status.configure(text="本机服务已就绪。关闭浏览器后，可从此窗口重新打开。")
            action.configure(text="打开主界面", command=open_home, state="normal")
            if tray_thread.ident is None:
                tray_thread.start()
            open_home()
        elif not ready:
            show_progress(message, fraction)

    def report(status, fraction=None):
        events.put(partial(update, status, fraction))

    def finished(error):
        nonlocal ready
        ready = False
        if cancelled.is_set() or error is None:
            window.quit()
            return
        bar.stop()
        bar.grid_remove()
        status.configure(text=error, foreground="#a13347")
        action.configure(text="重试", command=start, state="normal")
        show_window()

    def run_service():
        error = None
        try:
            launch(report, cancelled)
        except RuntimeError as exc:
            error = str(exc) or "启动失败，请重试。"
        except (Exception, SystemExit) as exc:
            # A server startup failure may raise SystemExit in the worker.
            error = f"启动失败（{type(exc).__name__}），请重试。"
        events.put(partial(finished, error))

    def start():
        nonlocal worker
        action.configure(state="disabled")
        status.configure(foreground="#38435a")
        show_progress("正在准备本机服务…")
        worker = Thread(target=run_service, name="MLA-service")
        worker.start()

    def poll():
        # Keep the window responsive even if downloads report many small chunks.
        window.after(50, poll)
        for _ in range(100):
            try:
                callback = events.get_nowait()
            except Empty:
                break
            callback()

    worker = None
    window.protocol("WM_DELETE_WINDOW", close)
    exit_button.configure(command=close)
    start()
    window.after(50, poll)
    try:
        window.mainloop()
    finally:
        cancelled.set()
        worker.join()
        if tray is not None:
            tray.stop()
            tray_thread.join(timeout=1)
        window.destroy()
