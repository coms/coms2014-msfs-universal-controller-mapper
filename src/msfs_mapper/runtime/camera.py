"""Take pictures with a camera on this PC (webcam, USB camera, or a phone used as a webcam).

OpenCV does the capturing; it is optional (`pip install opencv-python`), so everything else in
the program works without it. Frames come back as PIL images, the right way round.
"""

from __future__ import annotations

import sys

from PIL import Image

MAX_CAMERAS = 4  # the camera picker offers indices 0..3; Windows rarely numbers more
# Ask for a large frame: the driver picks the nearest size it can do. Detail matters for
# Claude reading knob labels, and a preview is cheap to shrink.
WANTED_SIZE = (1920, 1080)


class CameraError(RuntimeError):
    pass


class Camera:
    """One open camera. `read()` blocks for at most about one frame time."""

    def __init__(self, index: int = 0):
        try:
            import cv2
        except ImportError as exc:
            raise CameraError(
                "Taking pictures needs OpenCV. Install it with:  pip install opencv-python") from exc
        self._cv2 = cv2
        # DirectShow opens in a fraction of the time Media Foundation takes on Windows.
        backend = cv2.CAP_DSHOW if sys.platform == "win32" else cv2.CAP_ANY
        self._capture = cv2.VideoCapture(index, backend)
        if not self._capture.isOpened():
            self._capture.release()
            raise CameraError(f"Camera {index + 1} is not connected, or another program is using it.")
        self._capture.set(cv2.CAP_PROP_FRAME_WIDTH, WANTED_SIZE[0])
        self._capture.set(cv2.CAP_PROP_FRAME_HEIGHT, WANTED_SIZE[1])

    def read(self) -> Image.Image:
        ok, frame = self._capture.read()
        if not ok or frame is None:
            raise CameraError("The camera stopped sending pictures.")
        return Image.fromarray(self._cv2.cvtColor(frame, self._cv2.COLOR_BGR2RGB))

    def close(self) -> None:
        self._capture.release()
