"""Tests for Jetson face tracking, selective InsightFace loading, caching, and TensorRT prompt."""

import base64
import io
from datetime import date, datetime
from pathlib import Path
from unittest.mock import Mock

import cv2
import numpy as np
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.core.database import Base
from app.models.employee import Employee
from app.services.attendance_service import AttendanceService
from app.services.camera_service import CameraService
from app.services.face_recognition import (
    DetectedFace,
    FaceRecognitionService,
    MAX_REC_BATCH_SIZE,
    _locate_det_and_rec_onnx,
)
from app.services.face_tracker import FaceTracker, compute_iou
from app.websocket import camera_stream
from scripts.check_tensorrt import resolve_provider_interactively


# ---------------------------------------------------------------------------
# Selective model discovery & FaceRecognitionService tests
# ---------------------------------------------------------------------------


def test_locate_det_and_rec_onnx_ignores_unused_buffalo_models(tmp_path):
    for name in (
        "1k3d68.onnx",
        "2d106det.onnx",
        "det_10g.onnx",
        "genderage.onnx",
        "w600k_r50.onnx",
    ):
        (tmp_path / name).write_bytes(b"stub")

    det_file, rec_file = _locate_det_and_rec_onnx(tmp_path)
    assert det_file == tmp_path / "det_10g.onnx"
    assert rec_file == tmp_path / "w600k_r50.onnx"


def test_provider_resolution_and_gpu_flags():
    service = FaceRecognitionService(onnx_provider="tensorrt")
    modes = service._resolve_candidate_modes(
        "tensorrt",
        {"has_tensorrt": True, "has_cuda": True, "available_providers": []},
    )
    assert modes == ["tensorrt", "cuda", "cpu"]
    assert service.provider_warning is None

    modes_no_trt = service._resolve_candidate_modes(
        "tensorrt",
        {"has_tensorrt": False, "has_cuda": True, "available_providers": []},
    )
    assert modes_no_trt == ["cuda", "cpu"]
    assert service.provider_warning is not None

    service.active_provider = "TensorrtExecutionProvider"
    assert service.is_using_gpu is True
    assert service.is_using_tensorrt is True

    service.active_provider = "CUDAExecutionProvider"
    assert service.is_using_gpu is True
    assert service.is_using_tensorrt is False

    service.active_provider = "CPUExecutionProvider"
    assert service.is_using_gpu is False
    assert service.is_using_tensorrt is False


def test_detect_only_filters_low_score_before_embedding():
    service = FaceRecognitionService(onnx_provider="cpu")
    service._initialized = True
    service._det_model = Mock()
    service._det_model.detect.return_value = (
        np.array(
            [
                [10, 10, 50, 50, 0.30],  # below threshold
                [60, 60, 120, 120, 0.92],  # valid
            ],
            dtype=np.float32,
        ),
        np.zeros((2, 5, 2), dtype=np.float32),
    )

    detected = service.detect_only(
        np.zeros((200, 200, 3), dtype=np.uint8), min_det_score=0.5
    )
    assert len(detected) == 1
    assert detected[0].det_score == pytest.approx(0.92, abs=1e-4)
    assert detected[0].bbox.tolist() == [60, 60, 120, 120]


def test_extract_embeddings_batches_and_normalizes():
    service = FaceRecognitionService(onnx_provider="cpu")
    service._initialized = True
    service._rec_model = Mock()
    service._rec_model.input_size = (112, 112)

    batch_sizes = []

    def fake_get_feat(imgs):
        batch_sizes.append(len(imgs))
        return np.full((len(imgs), 512), 3.0, dtype=np.float32)

    service._rec_model.get_feat.side_effect = fake_get_feat

    frame = np.zeros((240, 320, 3), dtype=np.uint8)
    faces = [
        DetectedFace(bbox=np.array([10, 10, 80, 80], dtype=np.int32), kps=None, det_score=0.9)
        for _ in range(MAX_REC_BATCH_SIZE + 2)
    ]

    embeddings = service.extract_embeddings(frame, faces)
    assert batch_sizes == [MAX_REC_BATCH_SIZE, 2]
    assert len(embeddings) == MAX_REC_BATCH_SIZE + 2
    for emb in embeddings:
        assert emb.shape == (512,)
        assert np.linalg.norm(emb) == pytest.approx(1.0, abs=1e-5)


def test_detect_faces_skips_quality_when_disabled():
    service = FaceRecognitionService(onnx_provider="cpu")
    service._initialized = True
    service.detect_only = Mock(
        return_value=[
            DetectedFace(bbox=np.array([10, 10, 60, 60], dtype=np.int32), kps=None, det_score=0.95)
        ]
    )
    service.extract_embeddings = Mock(return_value=[np.ones(512, dtype=np.float32)])
    service._assess_quality = Mock(return_value=0.9)

    frame = np.zeros((120, 120, 3), dtype=np.uint8)
    faces = service.detect_faces(frame, assess_quality=False)

    assert len(faces) == 1
    assert faces[0].quality_score == 0.0
    service._assess_quality.assert_not_called()


# ---------------------------------------------------------------------------
# FaceTracker tests
# ---------------------------------------------------------------------------


def test_face_tracker_skips_embedding_for_verified_track_until_reverify():
    tracker = FaceTracker(
        iou_threshold=0.35,
        max_missed=3,
        reverify_seconds=3.0,
        unknown_retry_seconds=0.75,
        bbox_smoothing=0.7,
    )

    # t=10.0: brand new face -> needs ArcFace embedding
    assocs = tracker.update([(np.array([100, 100, 200, 220]), 0.95)], now=10.0)
    assert len(assocs) == 1
    assert assocs[0].needs_embedding is True
    track_id = assocs[0].track.track_id

    tracker.apply_recognition(assocs[0].track, 7, "An", 0.88, now=10.0)

    # t=10.5: slight movement -> same track_id, skip ArcFace embedding
    assocs2 = tracker.update([(np.array([106, 102, 206, 222]), 0.94)], now=10.5)
    assert len(assocs2) == 1
    assert assocs2[0].track.track_id == track_id
    assert assocs2[0].track.employee_id == 7
    assert assocs2[0].track.name == "An"
    assert assocs2[0].needs_embedding is False

    # t=13.1: past reverify_seconds (3.0s) -> needs re-verification
    assocs3 = tracker.update([(np.array([108, 103, 208, 223]), 0.93)], now=13.1)
    assert assocs3[0].track.track_id == track_id
    assert assocs3[0].needs_embedding is True


def test_face_tracker_throttles_unknown_retries_and_forces_reverify_after_gap():
    tracker = FaceTracker(
        iou_threshold=0.35,
        max_missed=4,
        reverify_seconds=3.0,
        unknown_retry_seconds=0.75,
    )
    box = np.array([50, 50, 150, 170])

    a1 = tracker.update([(box, 0.9)], now=1.0)[0]
    assert a1.needs_embedding is True
    tracker.apply_recognition(a1.track, None, "Unknown", 0.0, now=1.0)

    # Within unknown_retry_seconds -> skip redundant ArcFace
    a2 = tracker.update([(box, 0.9)], now=1.3)[0]
    assert a2.needs_embedding is False

    # Past unknown_retry_seconds -> retry
    a3 = tracker.update([(box, 0.9)], now=1.8)[0]
    assert a3.needs_embedding is True
    tracker.apply_recognition(a3.track, 9, "Binh", 0.85, now=1.8)

    # Miss 2 cycles -> reappearing must force re-verification to avoid person swap
    assert tracker.update([], now=2.0) == []
    assert tracker.update([], now=2.2) == []
    a4 = tracker.update([(box, 0.9)], now=2.4)[0]
    assert a4.track.track_id == a1.track.track_id
    assert a4.needs_embedding is True


def test_face_tracker_forces_reverify_on_scale_jump_and_expires_old_tracks():
    tracker = FaceTracker(iou_threshold=0.2, max_missed=2, scale_jump_ratio=1.75)

    a1 = tracker.update([(np.array([100, 100, 200, 200]), 0.9)], now=1.0)[0]
    tracker.apply_recognition(a1.track, 3, "Chi", 0.9, now=1.0)

    # Sudden 2.25x area jump (150x150 vs 100x100) overlapping original box
    a2 = tracker.update([(np.array([75, 75, 225, 225]), 0.9)], now=1.2)[0]
    assert a2.needs_embedding is True

    # Miss 3 cycles (> max_missed=2) -> track expired
    tracker.update([], now=1.4)
    tracker.update([], now=1.6)
    tracker.update([], now=1.8)
    assert tracker.active_tracks == []


def test_compute_iou_edge_cases():
    box = np.array([0, 0, 10, 10])
    assert compute_iou(box, box) == pytest.approx(1.0)
    assert compute_iou(box, np.array([20, 20, 30, 30])) == 0.0


# ---------------------------------------------------------------------------
# Split stream pipeline, preview resize, employee & attendance caching
# ---------------------------------------------------------------------------


def test_split_recognition_with_tracker_skips_arcface_and_db_on_second_frame(monkeypatch):
    class FakeSplitFaceService:
        supports_split_inference = True

        def __init__(self):
            self.detect_calls = 0
            self.embed_calls = 0

        def detect_only(self, frame, min_det_score=0.5):
            self.detect_calls += 1
            return [
                DetectedFace(
                    bbox=np.array([40, 40, 140, 160], dtype=np.int32),
                    kps=None,
                    det_score=0.96,
                )
            ]

        def extract_embeddings(self, frame, detected_faces):
            self.embed_calls += 1
            return [np.ones(512, dtype=np.float32) / np.sqrt(512)] * len(detected_faces)

    face_service = FakeSplitFaceService()
    face_index = Mock()
    face_index.search.return_value = [(42, 0.91)]
    attendance = Mock()
    attendance.can_skip_db_check.return_value = False
    attendance.process_recognition.return_value = {"employee_id": 42, "action": "CHECK_IN"}
    db = Mock()

    monkeypatch.setattr(camera_stream, "SessionLocal", Mock(return_value=db))
    monkeypatch.setattr(camera_stream, "_welcome_cache", {})
    monkeypatch.setattr(
        camera_stream,
        "_get_employee_info",
        Mock(return_value={"id": 42, "name": "Lan", "code": "LYD042"}),
    )

    tracker = FaceTracker(reverify_seconds=5.0)
    frame = np.zeros((240, 320, 3), dtype=np.uint8)

    r1 = camera_stream._run_recognition(frame, face_service, face_index, attendance, tracker)
    assert face_service.detect_calls == 1
    assert face_service.embed_calls == 1
    assert r1["embed_skipped"] == 0
    assert r1["faces"][0]["employee_id"] == 42
    assert r1["faces"][0]["name"] == "Lan"
    assert set(r1["faces"][0]) == {"name", "employee_id", "similarity", "bbox", "det_score"}
    assert attendance.process_recognition.call_count == 1
    assert db.close.call_count == 1

    # Second cycle right away: detector runs, ArcFace/FAISS/DB are ALL skipped
    r2 = camera_stream._run_recognition(frame, face_service, face_index, attendance, tracker)
    assert face_service.detect_calls == 2
    assert face_service.embed_calls == 1  # skipped!
    assert r2["embed_skipped"] == 1
    assert r2["faces"][0]["employee_id"] == 42
    assert r2["faces"][0]["name"] == "Lan"
    assert attendance.process_recognition.call_count == 1  # no extra DB call!
    assert db.close.call_count == 1


def test_employee_info_cache_and_invalidation(monkeypatch):
    camera_stream.invalidate_employee_cache()
    monkeypatch.setattr(settings, "EMPLOYEE_CACHE_TTL_SECONDS", 60.0)

    fake_emp = Mock(id=5, employee_code="LYD005", full_name="Minh")
    fake_db = Mock()
    fake_db.query.return_value.filter.return_value.first.return_value = fake_emp
    session_factory = Mock(return_value=fake_db)

    monkeypatch.setattr(camera_stream, "SessionLocal", session_factory)
    monkeypatch.setattr(
        "app.services.employee_greetings.info",
        Mock(return_value={"welcome_text": "Xin chào Minh"}),
    )

    info1 = camera_stream._get_employee_info(5)
    info2 = camera_stream._get_employee_info(5)
    assert info1["name"] == "Minh"
    assert info2["name"] == "Minh"
    assert session_factory.call_count == 1  # served from RAM cache on 2nd call

    camera_stream.invalidate_employee_cache(5)
    camera_stream._get_employee_info(5)
    assert session_factory.call_count == 2
    camera_stream.invalidate_employee_cache()


def test_preview_render_downscales_high_res_frames():
    frame_1080p = np.zeros((1080, 1920, 3), dtype=np.uint8)
    faces = [{"name": "An", "employee_id": 1, "bbox": [200, 100, 600, 500]}]
    b64 = camera_stream._render_and_encode_preview(
        frame_1080p, faces, max_width=720, jpeg_quality=70
    )
    decoded = cv2.imdecode(
        np.frombuffer(base64.b64decode(b64), dtype=np.uint8), cv2.IMREAD_COLOR
    )
    assert decoded is not None
    assert decoded.shape[1] == 720
    assert decoded.shape[0] == 405


def test_camera_service_get_latest_frame_zero_copy_sequence():
    service = CameraService(source=0)
    frame = np.zeros((32, 32, 3), dtype=np.uint8)
    with service._lock:
        service._frame = frame
        service._frame_seq += 1

    seq, ref = service.get_latest_frame(copy=False)
    assert seq == 1
    assert ref is frame

    copied = service.get_frame()
    assert copied is not frame
    np.testing.assert_array_equal(copied, frame)


def test_attendance_cache_and_pending_disk_write_throttling(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "WORK_START_TIME", "08:00")
    monkeypatch.setattr(settings, "WORK_END_TIME", "17:00")
    monkeypatch.setattr(settings, "LATE_THRESHOLD_MINUTES", 15)
    monkeypatch.setattr(settings, "CHECK_OUT_WINDOW_MINUTES", 15)
    monkeypatch.setattr(settings, "ATTENDANCE_CACHE_TTL_SECONDS", 60.0)
    monkeypatch.setattr(settings, "ATTENDANCE_PENDING_WRITE_INTERVAL_SECONDS", 5.0)

    engine = create_engine(f"sqlite:///{tmp_path / 'att-opt.db'}")
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine)()
    emp = Employee(employee_code="LYD010", full_name="Khanh")
    db.add(emp)
    db.commit()
    db.refresh(emp)

    state_path = tmp_path / "pending.json"
    service = AttendanceService(str(state_path))
    save_spy = Mock(wraps=service._save_pending_state)
    service._save_pending_state = save_spy

    # Check-in at 08:05
    res = service.process_recognition(db, emp.id, 0.9, recognized_at=datetime(2026, 7, 16, 8, 5))
    assert res["action"] == "CHECK_IN"

    # Outside checkout window -> DB check can be skipped
    assert service.can_skip_db_check(emp.id, recognized_at=datetime(2026, 7, 16, 12, 0)) is True
    # Inside checkout window -> must NOT skip
    assert service.can_skip_db_check(emp.id, recognized_at=datetime(2026, 7, 16, 16, 50)) is False

    # First pending checkout at 16:50:00 -> writes to disk
    service.process_recognition(db, emp.id, 0.85, recognized_at=datetime(2026, 7, 16, 16, 50, 0))
    assert save_spy.call_count == 1

    # 1 second later -> updates RAM, throttles disk write
    service.process_recognition(db, emp.id, 0.91, recognized_at=datetime(2026, 7, 16, 16, 50, 1))
    assert save_spy.call_count == 1
    assert service.get_pending_checkout(emp.id, date(2026, 7, 16))["confidence"] == pytest.approx(0.91)

    # Flush persists latest throttled update immediately
    service.flush_pending_state()
    assert save_spy.call_count == 2

    # Invalidate cache resets skip state
    service.invalidate_cache(emp.id)
    assert service.can_skip_db_check(emp.id, recognized_at=datetime(2026, 7, 16, 12, 0)) is False


# ---------------------------------------------------------------------------
# Interactive TensorRT check tests
# ---------------------------------------------------------------------------


def test_tensorrt_check_proceeds_when_tensorrt_available():
    out = io.StringIO()
    chosen = resolve_provider_interactively(
        "tensorrt",
        {
            "available_providers": [
                "TensorrtExecutionProvider",
                "CUDAExecutionProvider",
                "CPUExecutionProvider",
            ],
            "has_tensorrt": True,
            "has_tensorrt_provider": True,
            "has_tensorrt_library": True,
            "has_cuda": True,
        },
        is_tty=True,
        input_fn=lambda _: pytest.fail("Should not prompt when TensorRT is available"),
        output_stream=out,
    )
    assert chosen == "tensorrt"


@pytest.mark.parametrize(
    "answers,expected",
    [
        (["invalid", "1"], "cuda"),
        (["2"], "cpu"),
        (["3"], None),
    ],
)
def test_tensorrt_check_prompts_and_waits_when_missing_with_cuda(answers, expected):
    answer_iter = iter(answers)
    out = io.StringIO()
    chosen = resolve_provider_interactively(
        "tensorrt",
        {
            "available_providers": ["CUDAExecutionProvider", "CPUExecutionProvider"],
            "has_tensorrt": False,
            "has_tensorrt_provider": False,
            "has_tensorrt_library": False,
            "has_cuda": True,
        },
        is_tty=True,
        input_fn=lambda _: next(answer_iter),
        output_stream=out,
    )
    assert chosen == expected
    assert "KHÔNG có TensorRT" in out.getvalue()


def test_tensorrt_check_prompts_when_missing_cpu_only():
    answers = iter(["1"])
    out = io.StringIO()
    chosen = resolve_provider_interactively(
        "auto",
        {
            "available_providers": ["CPUExecutionProvider"],
            "has_tensorrt": False,
            "has_tensorrt_provider": False,
            "has_tensorrt_library": False,
            "has_cuda": False,
        },
        is_tty=True,
        input_fn=lambda _: next(answers),
        output_stream=out,
    )
    assert chosen == "cpu"
    assert "KHÔNG có TensorRT" in out.getvalue()


def test_tensorrt_check_non_interactive_refuses_silent_fallback():
    out = io.StringIO()
    chosen = resolve_provider_interactively(
        "tensorrt",
        {
            "available_providers": ["CPUExecutionProvider"],
            "has_tensorrt": False,
            "has_tensorrt_provider": False,
            "has_tensorrt_library": False,
            "has_cuda": False,
        },
        is_tty=False,
        non_interactive=True,
        output_stream=out,
    )
    assert chosen is None


def test_tensorrt_check_explicit_cpu_skips_prompt():
    chosen = resolve_provider_interactively(
        "cpu",
        {"available_providers": ["CPUExecutionProvider"], "has_tensorrt": False, "has_cuda": False},
        is_tty=False,
        non_interactive=True,
    )
    assert chosen == "cpu"
