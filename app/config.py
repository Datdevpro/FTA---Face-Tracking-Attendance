"""
FTA - Face Time Attendance System
Application configuration loaded from environment variables.
"""

from pathlib import Path
from typing import Literal
import sys
from pydantic_settings import BaseSettings
from pydantic import Field


class Settings(BaseSettings):
    """Application settings loaded from .env file."""

    # --- Application ---
    APP_NAME: str = "FTA - Face Time Attendance"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = True
    HOST: str = "0.0.0.0"
    PORT: int = 1900

    # --- Database ---
    # SQLite is the temporary local default.
    # PostgreSQL option for later:
    # DATABASE_URL: str = "postgresql://fta_user:fta_password@localhost:5432/fta_db"
    DATABASE_URL: str = "sqlite:///./data/fta.db"
    DB_ECHO: bool = False

    # --- JWT Authentication ---
    JWT_SECRET_KEY: str = "fta-dev-secret-key-change-in-production"
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 480

    # --- Camera ---
    CAMERA_SOURCE: str = "0"
    CAMERA_IMOU_ROTATE_RTSP: str = ""
    CAMERA_IMOU_FIXED_RTSP: str = ""
    CAMERA_WIDTH: int = 640
    CAMERA_HEIGHT: int = 480
    CAMERA_FPS: int = 30
    RTSP_OPEN_TIMEOUT_MS: int = Field(default=5000, gt=0)
    RTSP_READ_TIMEOUT_MS: int = Field(default=5000, gt=0)
    STREAM_PREVIEW_FPS: int = 15
    STREAM_PREVIEW_MAX_WIDTH: int = Field(default=720, ge=320, le=3840)
    STREAM_JPEG_QUALITY: int = Field(default=70, ge=30, le=95)
    RECOGNITION_INTERVAL_FRAMES: int = 5
    RECOGNITION_MAX_STALE_MS: int = 1000

    # --- Welcome audio sent to the configured go2rtc camera stream ---
    CAMERA_AUDIO_ENABLED: bool = True
    CAMERA_AUDIO_GO2RTC_URL: str = "http://127.0.0.1:1984"
    CAMERA_AUDIO_STREAM: str = "imou"
    CAMERA_AUDIO_FFMPEG_BIN: str = (
        "./camera_test/ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    )
    CAMERA_AUDIO_DIR: str = "./camera_test/welcome_audio"
    # Set when go2rtc sees a shared directory at a different path (e.g. Docker).
    CAMERA_AUDIO_GO2RTC_DIR: str = ""
    CAMERA_AUDIO_QUEUE_SIZE: int = Field(default=5, ge=1, le=50)

    # VieNeu runs in its own environment; Edge TTS and gTTS remain fallbacks.
    TTS_PROVIDER: Literal["vieneu", "edge"] = "vieneu"
    VIENEU_URL: str = "http://127.0.0.1:1985"
    VIENEU_VOICE: str = "Mai Anh"
    VIENEU_THREADS: int = Field(default=2, ge=1, le=8)
    VIENEU_TIMEOUT_SECONDS: int = Field(default=20, ge=1, le=30)
    EMPLOYEE_GREETING_DIR: str = "./data/employee_greetings"
    EMPLOYEE_GREETING_GO2RTC_DIR: str = ""

    # --- Face Recognition ---
    FACE_MODEL_NAME: str = "buffalo_l"
    FACE_ONNX_PROVIDER: str = "cuda"
    FACE_DET_SIZE: int = Field(default=320, ge=160, le=1280)
    FACE_TRT_FP16: bool = True
    FACE_TRT_CACHE_DIR: str = "./data/models/trt_cache"
    FACE_ORT_INTRA_THREADS: int = Field(default=0, ge=0, le=32)
    FACE_DETECTION_THRESHOLD: float = 0.5
    FACE_RECOGNITION_THRESHOLD: float = 0.5
    FACE_MIN_QUALITY: float = 0.3
    FACE_REGISTRATION_COUNT: int = 3

    # --- Face Tracking & Stream Caching ---
    FACE_TRACKER_ENABLED: bool = True
    FACE_TRACKER_IOU_THRESHOLD: float = Field(default=0.35, ge=0.05, le=0.95)
    FACE_TRACKER_MAX_MISSED: int = Field(default=4, ge=0, le=30)
    FACE_TRACKER_REVERIFY_SECONDS: float = Field(default=3.0, ge=0.0, le=60.0)
    FACE_TRACKER_UNKNOWN_RETRY_SECONDS: float = Field(default=0.75, ge=0.0, le=10.0)
    FACE_TRACKER_BBOX_SMOOTHING: float = Field(default=0.65, ge=0.1, le=1.0)
    EMPLOYEE_CACHE_TTL_SECONDS: float = Field(default=60.0, ge=0.0, le=3600.0)

    # --- Attendance ---
    WORK_START_TIME: str = "08:30"
    WORK_END_TIME: str = "17:30"
    LATE_THRESHOLD_MINUTES: int = 15
    CHECK_OUT_WINDOW_MINUTES: int = 15
    ATTENDANCE_PENDING_STATE_PATH: str = "./data/pending_checkouts.json"
    ATTENDANCE_CACHE_TTL_SECONDS: float = Field(default=60.0, ge=0.0, le=3600.0)
    ATTENDANCE_PENDING_WRITE_INTERVAL_SECONDS: float = Field(default=5.0, ge=0.0, le=60.0)

    # --- File Storage ---
    FACE_IMAGES_DIR: str = "./data/face_images"
    FAISS_INDEX_DIR: str = "./data/faiss_index"
    MODELS_DIR: str = "./data/models"
    ATTENDANCE_SNAPSHOTS_DIR: str = "./data/snapshots"

    # --- Logging ---
    LOG_LEVEL: str = "INFO"

    @property
    def camera_source_parsed(self):
        """Parse camera source: integer for USB, string for RTSP URL."""
        try:
            return int(self.CAMERA_SOURCE)
        except ValueError:
            return self.CAMERA_SOURCE

    def camera_source_for(self, camera_id: str | None):
        """Resolve a named camera on the server; never accept URLs from clients."""
        if camera_id is None:
            return self.camera_source_parsed  # Legacy clients still use CAMERA_SOURCE.
        if camera_id == "webcam":
            return 0
        presets = {
            "imou_rotate": ("Cam IMOU xoay", self.CAMERA_IMOU_ROTATE_RTSP,
                            "CAMERA_IMOU_ROTATE_RTSP"),
            "imou_fixed": ("Cam IMOU cứng", self.CAMERA_IMOU_FIXED_RTSP,
                           "CAMERA_IMOU_FIXED_RTSP"),
        }
        if camera_id not in presets:
            raise ValueError("Nguồn camera không hợp lệ.")
        label, source, variable = presets[camera_id]
        source = source.strip()
        if not source:
            raise ValueError(f"Chưa cấu hình {label}. Hãy nhập {variable} trong .env rồi khởi động lại backend.")
        if not source.lower().startswith(("rtsp://", "rtsps://")):
            raise ValueError(f"{variable} phải là URL RTSP hợp lệ.")
        return source

    def ensure_directories(self):
        """Create all required data directories if they don't exist."""
        dirs = [
            self.FACE_IMAGES_DIR,
            self.FAISS_INDEX_DIR,
            self.MODELS_DIR,
            self.ATTENDANCE_SNAPSHOTS_DIR,
        ]
        for dir_path in dirs:
            Path(dir_path).mkdir(parents=True, exist_ok=True)

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "case_sensitive": True,
    }


# Singleton settings instance
settings = Settings()
