"""
Camera Service for managing video capture from USB or IP cameras.
"""

import logging
import sys
import threading
import time
from typing import Optional, Tuple

import cv2
import numpy as np

logger = logging.getLogger(__name__)


class CameraService:
    """
    Manages camera capture with thread-safe frame access.

    Supports:
    - USB webcams (by index: 0, 1, 2...)
    - IP cameras (RTSP/HTTP URL)
    - Auto-reconnect on connection loss
    """

    def __init__(
        self,
        source=0,
        width: int = 640,
        height: int = 480,
        fps: int = 30,
        rtsp_open_timeout_ms: int = 5000,
        rtsp_read_timeout_ms: int = 5000,
    ):
        self.source = source
        self.width = width
        self.height = height
        self.fps = fps
        self.rtsp_open_timeout_ms = rtsp_open_timeout_ms
        self.rtsp_read_timeout_ms = rtsp_read_timeout_ms

        self._cap: Optional[cv2.VideoCapture] = None
        self._frame: Optional[np.ndarray] = None
        self._lock = threading.Lock()
        self._stop_lock = threading.Lock()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._connected = False
        self._starting = False
        self._last_frame_time = 0.0
        self._frame_count = 0
        self._frame_seq = 0

    def start(self):
        """Start the camera capture thread without blocking on device connection."""
        if self.uses_external_frames:
            logger.info("Browser camera mode enabled; waiting for WebSocket frames")
            return

        if self._running:
            return

        self._running = True
        self._starting = True
        self._thread = threading.Thread(target=self._capture_loop, daemon=True)
        self._thread.start()
        logger.info(f"Camera starting: source={self.source}")

    def stop(self):
        """Stop the camera capture thread."""
        # HTTP stop and WebSocket cleanup can arrive together.
        with self._stop_lock:
            self._running = False
            if self._thread:
                # Previous stop behavior, kept for quick restoration:
                # self._thread.join(timeout=1)
                # RTSP open/read calls have their own timeouts. Wait for the worker
                # before releasing FFmpeg resources to avoid release/read races.
                self._thread.join(timeout=None if self.uses_rtsp else 1)
                self._thread = None
            self._disconnect()
            self._starting = False
            self._frame_count = 0
            self._frame_seq = 0
            self._last_frame_time = 0.0
            logger.info("Camera stopped")

    def get_latest_frame(self, copy: bool = False) -> Tuple[int, Optional[np.ndarray]]:
        """
        Return (frame_seq, frame) for the latest captured frame.

        Because `_capture_loop` replaces `self._frame` with a new numpy buffer
        from `cv2.VideoCapture.read()` rather than mutating in place, callers
        that treat the frame as read-only can pass `copy=False` to avoid
        redundant full-frame memory copies.
        """
        with self._lock:
            if self._frame is None:
                return self._frame_seq, None
            return self._frame_seq, (self._frame.copy() if copy else self._frame)

    def get_frame(self) -> Optional[np.ndarray]:
        """
        Get the latest captured frame (thread-safe copy).

        Returns:
            BGR image as numpy array, or None if no frame available.
        """
        _, frame = self.get_latest_frame(copy=True)
        return frame

    def capture_single_frame(self) -> Optional[np.ndarray]:
        """
        Capture a single frame without the background thread.
        Useful for one-off captures (e.g., face registration).
        """
        if self.uses_external_frames:
            return None

        if not self._connected:
            self._connect()

        if self._cap and self._cap.isOpened():
            ret, frame = self._cap.read()
            if ret:
                return frame
        return None

    def set_external_stream_active(self, active: bool):
        """Reflect browser-stream state in camera status and health endpoints."""
        if not self.uses_external_frames:
            return
        self._connected = active
        self._running = active
        self._starting = False

    def _connect(self):
        """Connect to the camera."""
        try:
            # Previous connection code, kept for quick restoration:
            # if isinstance(self.source, int) and sys.platform.startswith("win"):
            #     self._cap = cv2.VideoCapture(self.source, cv2.CAP_DSHOW)
            # else:
            #     self._cap = cv2.VideoCapture(self.source)

            # Release the previous connection and stale frame before reconnecting.
            self._disconnect()
            if self.uses_rtsp:
                # Timeouts must be supplied when opening the FFmpeg capture.
                self._cap = cv2.VideoCapture(
                    self.source,
                    cv2.CAP_FFMPEG,
                    [
                        cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, self.rtsp_open_timeout_ms,
                        cv2.CAP_PROP_READ_TIMEOUT_MSEC, self.rtsp_read_timeout_ms,
                    ],
                )
            elif isinstance(self.source, int) and sys.platform.startswith("win"):
                self._cap = cv2.VideoCapture(self.source, cv2.CAP_DSHOW)
            else:
                self._cap = cv2.VideoCapture(self.source)
            if isinstance(self.source, int):
                # USB camera settings
                self._cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
                self._cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
                self._cap.set(cv2.CAP_PROP_FPS, self.fps)
                # Reduce buffer size for lower latency
                self._cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)

            self._connected = self._cap.isOpened()
            if self._connected:
                self._starting = False
                logger.info(f"Camera connected: {self.source}")
            else:
                self._starting = False
                logger.warning(f"Camera not available: {self.source}")
        except Exception as e:
            logger.error(f"Camera connection error: {e}")
            self._connected = False
            self._starting = False

    def _disconnect(self):
        """Release camera resources."""
        if self._cap:
            self._cap.release()
            self._cap = None
        self._connected = False
        with self._lock:
            self._frame = None

    def _capture_loop(self):
        """Background thread that continuously captures frames."""
        reconnect_delay = 2.0
        frame_interval = 1.0 / self.fps

        while self._running:
            if not self._connected or not self._cap or not self._cap.isOpened():
                logger.warning("Camera disconnected. Reconnecting...")
                self._starting = True
                self._connect()
                if not self._connected:
                    time.sleep(reconnect_delay)
                continue

            try:
                ret, frame = self._cap.read()
                if ret:
                    with self._lock:
                        self._frame = frame
                        self._frame_seq += 1
                    self._last_frame_time = time.time()
                    self._frame_count += 1
                else:
                    self._connected = False
                    logger.warning("Failed to read frame, will reconnect")
            except Exception as e:
                logger.error(f"Capture error: {e}")
                self._connected = False

            # Previous frame rate control, kept for quick restoration:
            # time.sleep(frame_interval)
            # Drain RTSP at the camera's rate to avoid accumulating old frames.
            # Preview and recognition rates remain controlled by the WebSocket.
            if not self.uses_rtsp:
                time.sleep(frame_interval)

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def uses_external_frames(self) -> bool:
        return str(self.source).strip().lower() == "browser"

    @property
    def uses_rtsp(self) -> bool:
        return str(self.source).strip().lower().startswith(("rtsp://", "rtsps://"))

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def is_starting(self) -> bool:
        return self._starting and not self._connected

    @property
    def frame_count(self) -> int:
        return self._frame_count

    def get_status(self) -> dict:
        """Get camera status info."""
        return {
            "source": str(self.source),
            "mode": "browser" if self.uses_external_frames else "backend",
            "connected": self._connected,
            "running": self._running,
            "starting": self.is_starting,
            "resolution": f"{self.width}x{self.height}",
            "fps": self.fps,
            "frame_count": self._frame_count,
        }
