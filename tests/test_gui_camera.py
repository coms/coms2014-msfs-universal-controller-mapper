"""Taking a picture with a camera on the PC, with a fake camera. Needs Tk and a display."""

import time

import pytest
from PIL import Image

pytest.importorskip("tkinter")

from msfs_mapper.gui_camera import CameraWindow  # noqa: E402
from msfs_mapper.runtime.camera import CameraError  # noqa: E402

from test_gui import app, wait_for  # noqa: E402, F401
from test_gui_panel import panel  # noqa: E402, F401


class FakeCamera:
    opened: list[int] = []

    def __init__(self, index):
        if index > 0:
            raise CameraError(f"Camera {index + 1} is not connected, or another program is using it.")
        FakeCamera.opened.append(index)
        self.closed = False
        self.frames = 0

    def read(self):
        time.sleep(0.01)
        self.frames += 1
        return Image.new("RGB", (640, 480), "#336699")

    def close(self):
        self.closed = True


def test_picture_is_taken_rotated_and_handed_over(app):  # noqa: F811
    got = []
    window = CameraWindow(app, app.root, "Take", "setup", got.append, open_camera=FakeCamera)
    wait_for(app, lambda: window.note.get().startswith("Point"))
    window.take_or_retake()
    assert window.taken.size == (640, 480) and str(window.use_button["state"]) == "normal"
    window.take_or_retake()  # retake
    assert window.taken is None and str(window.use_button["state"]) == "disabled"
    window.take_or_retake()
    window.rotate()
    assert window.taken.size == (480, 640)
    window.use()
    assert window.closed and len(got) == 1
    assert got[0].parent == app.store.home / "captures" and got[0].name.startswith("setup-")
    with Image.open(got[0]) as saved:
        assert saved.size == (480, 640)


def test_missing_camera_is_explained_and_another_can_be_picked(app):  # noqa: F811
    window = CameraWindow(app, app.root, "Take", "setup", lambda _p: None, open_camera=FakeCamera)
    window.start(2)
    wait_for(app, lambda: "Camera 3 is not connected" in window.note.get())
    window.take_or_retake()  # nothing to take
    assert window.taken is None
    window.start(0)
    wait_for(app, lambda: window.note.get().startswith("Point"))
    window.close()


def test_setup_photo_from_the_camera_is_scanned(app):  # noqa: F811
    app.open_camera = FakeCamera
    scanned = []
    app.scan_photo = scanned.append
    window = app.take_photo()
    wait_for(app, lambda: window.note.get().startswith("Point"))
    window.take_or_retake()
    window.use()
    assert len(scanned) == 1 and scanned[0].exists()


def test_panel_picture_from_the_camera_is_loaded(panel):  # noqa: F811
    app, window = panel.app, panel.window  # noqa: F811
    app.open_camera = FakeCamera
    camera = window.take_photo()
    wait_for(app, lambda: camera.note.get().startswith("Point"))
    camera.take_or_retake()
    camera.use()
    app.wait_idle()
    assert window._photo is not None and window._photo.size == (640, 480)
    assert (app.store.home / "panels" / "sn-abc-123" / "photo.jpg").exists()
