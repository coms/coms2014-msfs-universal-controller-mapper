"""Window that takes a picture with a camera on this PC: live preview, take, retake, use."""

from __future__ import annotations

import logging
import threading
import time
import tkinter as tk
from collections.abc import Callable
from pathlib import Path
from tkinter import ttk
from typing import TYPE_CHECKING, Any

from PIL import Image, ImageTk

from msfs_mapper.runtime.camera import MAX_CAMERAS, Camera, CameraError

if TYPE_CHECKING:
    from msfs_mapper.gui import App

log = logging.getLogger(__name__)

PREVIEW_MS = 50


class CameraWindow:
    """Calls `on_picture(path)` with the saved JPEG when the user presses "Use picture"."""

    def __init__(self, app: App, parent: tk.Misc, title: str, name: str,
                 on_picture: Callable[[Path], None],
                 open_camera: Callable[[int], Any] = Camera):
        self.app = app
        self._name = name
        self._on_picture = on_picture
        self._open_camera = open_camera
        self._lock = threading.Lock()
        self._latest: Image.Image | None = None
        self._error: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.taken: Image.Image | None = None
        self._rotation = 0
        self._shown: ImageTk.PhotoImage | None = None  # Tk needs us to keep a reference
        self.closed = False

        px = app.px
        self.window = tk.Toplevel(parent)
        self.window.title(title)
        self.window.transient(parent)
        self.window.geometry(f"{px(820)}x{px(600)}")
        self.window.minsize(px(480), px(360))
        self.window.protocol("WM_DELETE_WINDOW", self.close)

        bar = ttk.Frame(self.window)
        bar.pack(fill="x", padx=8, pady=(8, 4))
        ttk.Label(bar, text="Camera").pack(side="left")
        self.camera = tk.StringVar(value="Camera 1")
        box = ttk.Combobox(bar, textvariable=self.camera, state="readonly", width=12,
                           values=[f"Camera {i + 1}" for i in range(MAX_CAMERAS)])
        box.pack(side="left", padx=4)
        box.bind("<<ComboboxSelected>>", lambda _e: self.start(box.current()))
        ttk.Button(bar, text="Rotate ⟳", command=self.rotate).pack(side="left", padx=(8, 0))
        self.use_button = ttk.Button(bar, text="Use picture", command=self.use, state="disabled")
        self.use_button.pack(side="right")
        self.take_button = ttk.Button(bar, text="Take picture", command=self.take_or_retake)
        self.take_button.pack(side="right", padx=4)
        self.window.bind("<space>", lambda _e: self.take_or_retake())
        self.window.bind("<Return>", lambda _e: self.use())

        self.note = tk.StringVar(value="Starting the camera…")
        ttk.Label(self.window, textvariable=self.note, anchor="w").pack(side="bottom", fill="x", padx=8, pady=(0, 6))
        self.canvas = tk.Canvas(self.window, background="#2b2b2b", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True, padx=8, pady=4)

        self.start(0)
        self.window.after(PREVIEW_MS, self._tick)

    # ------------------------------------------------------------------ capture thread

    def start(self, index: int) -> None:
        """(Re)start the preview from camera `index`."""
        self._stop_thread()
        self._stop = threading.Event()
        with self._lock:
            self._latest, self._error = None, None
        self.note.set(f"Starting camera {index + 1}…")
        self._thread = threading.Thread(target=self._grab, args=(index, self._stop), daemon=True)
        self._thread.start()

    def _grab(self, index: int, stop: threading.Event) -> None:
        camera = None
        try:
            camera = self._open_camera(index)
            while not stop.is_set():
                frame = camera.read()
                with self._lock:
                    self._latest = frame
        except CameraError as exc:
            with self._lock:
                self._error = str(exc)
        except Exception as exc:  # noqa: BLE001 - shown in the window, not lost in a dead thread
            log.exception("camera %d failed", index)
            with self._lock:
                self._error = f"Camera {index + 1} failed: {exc}"
        finally:
            if camera is not None:
                camera.close()

    def _stop_thread(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None

    # ------------------------------------------------------------------ window

    def _tick(self) -> None:
        if self.closed:
            return
        if self.taken is None:
            with self._lock:
                frame, error = self._latest, self._error
            if error:
                self.note.set(error)
            elif frame is not None:
                if self.note.get().startswith("Starting"):
                    self.note.set("Point the camera at the controls, then press Take picture (or Space).")
                self._show(self._rotated(frame))
        self.window.after(PREVIEW_MS, self._tick)

    def _rotated(self, image: Image.Image) -> Image.Image:
        return image.rotate(-self._rotation, expand=True) if self._rotation else image

    def _show(self, image: Image.Image) -> None:
        width, height = max(1, self.canvas.winfo_width()), max(1, self.canvas.winfo_height())
        scale = min(width / image.width, height / image.height)
        size = max(1, round(image.width * scale)), max(1, round(image.height * scale))
        self._shown = ImageTk.PhotoImage(image.resize(size), master=self.canvas)
        self.canvas.delete("all")
        self.canvas.create_image(width // 2, height // 2, image=self._shown)

    def rotate(self) -> None:
        self._rotation = (self._rotation + 90) % 360
        if self.taken is not None:
            self.taken = self.taken.rotate(-90, expand=True)
            self._show(self.taken)

    def take_or_retake(self) -> None:
        if self.taken is not None:
            self.taken = None
            self.take_button.configure(text="Take picture")
            self.use_button.configure(state="disabled")
            self.note.set("Point the camera at the controls, then press Take picture (or Space).")
            return
        with self._lock:
            frame = self._latest
        if frame is None:
            return
        self.taken = self._rotated(frame)
        self._show(self.taken)
        self.take_button.configure(text="Retake")
        self.use_button.configure(state="normal")
        self.note.set("Press Use picture (or Enter) to keep it, or Retake.")

    def use(self) -> None:
        if self.taken is None:
            return
        folder = self.app.store.home / "captures"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{self._name}-{time.strftime('%Y%m%d-%H%M%S')}.jpg"
        self.taken.save(path, format="JPEG", quality=92)
        self.close()
        self._on_picture(path)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._stop_thread()
        self.window.destroy()
