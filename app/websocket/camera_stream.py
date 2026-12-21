"""
WebSocket handler for real-time camera face recognition streaming.

Optimized for Jetson Orin Nano Super & desktop deployments:
- Separates fast preview streaming from AI recognition.
- Uses lightweight IoU face tracking (FaceTracker) + split SCRFD/ArcFace
  inference so already-recognized faces skip redundant ArcFace embedding calls.
- Caches active employee metadata in RAM and skips redundant attendance DB
  queries outside check-out windows.
- Resizes high-resolution preview frames and offloads overlay + JPEG encoding
  off the asyncio event loop.
"""

import asyncio
import base64
import logging
import threading
import time
from datetime import datetime
from typing import Optional

import cv2
import numpy as np
from fastapi import WebSocket, WebSocketDisconnect
from sqlalchemy.orm import Session

from app.config import settings
from app.core.database import SessionLocal
from app.services.face_tracker import FaceTracker

logger = logging.getLogger(__name__)
_welcome_cache: dict[int, float] = {}
_employee_info_cache: dict[int, tuple[float, dict]] = {}
_employee_cache_lock = threading.Lock()
_stream_frame_counter = 0
_camera_stream_lock = asyncio.Lock()

# Only pre-downscale extreme high-res frames (> 1280px, e.g. 2K/4K RTSP) before
# detection so 480p/720p/1080p frames avoid double-resizing and keep crisp
# 112x112 face crops for ArcFace.
MAX_DETECT_DIM = 1280
WELCOME_REPEAT_SECONDS = 8
MAX_BROWSER_FRAME_BYTES = 5 * 1024 * 1024


def invalidate_employee_cache(employee_id: Optional[int] = None) -> None:
    """Invalidate cached employee metadata (called when employee records change)."""
    with _employee_cache_lock:
        if employee_id is None:
            _employee_info_cache.clear()
        else:
            _employee_info_cache.pop(employee_id, None)


def _create_face_tracker() -> Optional[FaceTracker]:
    """Instantiate a per-session FaceTracker if tracking is enabled."""
    if not settings.FACE_TRACKER_ENABLED:
        return None
    return FaceTracker(
        iou_threshold=settings.FACE_TRACKER_IOU_THRESHOLD,
        max_missed=settings.FACE_TRACKER_MAX_MISSED,
        reverify_seconds=settings.FACE_TRACKER_REVERIFY_SECONDS,
        unknown_retry_seconds=settings.FACE_TRACKER_UNKNOWN_RETRY_SECONDS,
        bbox_smoothing=settings.FACE_TRACKER_BBOX_SMOOTHING,
    )


async def camera_stream_handler(
    websocket: WebSocket,
    face_service,
    face_index,
    attendance_service,
    camera_service,
    camera_audio_service=None,
):
    """
    WebSocket endpoint for live camera recognition stream.

    Sends JSON messages with:
    - Annotated preview frame as base64 JPEG
    - Detected/tracked faces with identities
    - Attendance and welcome events
    - Timing telemetry (preview, detection, embedding, encoding)
    """
    await websocket.accept()
    logger.info("WebSocket client connected for camera stream")
    global _stream_frame_counter

    try:
        source = settings.camera_source_for(websocket.query_params.get("camera"))
    except ValueError as exc:
        await websocket.send_json({"type": "error", "message": str(exc)})
        await websocket.close(code=1008)
        return

    # One shared capture: do not let another tab change it mid-stream.
    if _camera_stream_lock.locked():
        await websocket.send_json({
            "type": "error",
            "message": "Camera đang được sử dụng. Hãy dừng phiên camera đang mở rồi thử lại.",
        })
        await websocket.close(code=1013)
        return
    await _camera_stream_lock.acquire()
    browser_camera = str(source).strip().lower() == "browser"

    loop = asyncio.get_event_loop()
    preview_interval = 1.0 / max(1, settings.STREAM_PREVIEW_FPS)
    recognition_interval = max(1, settings.RECOGNITION_INTERVAL_FRAMES)
    max_stale_seconds = max(0, settings.RECOGNITION_MAX_STALE_MS) / 1000
    preview_max_width = settings.STREAM_PREVIEW_MAX_WIDTH
    jpeg_quality = settings.STREAM_JPEG_QUALITY

    tracker = _create_face_tracker()
    recognition_future = None
    latest_faces = []
    latest_recognition_time_ms = None
    latest_detect_time_ms = None
    latest_embed_time_ms = None
    latest_embed_skipped = 0
    latest_recognition_at = 0.0
    last_sent_frame_seq: Optional[int] = None

    has_zero_copy_capture = callable(
        getattr(camera_service, "get_latest_frame", None)
    ) and isinstance(getattr(camera_service, "_frame_seq", None), int)

    try:
        if camera_service.source != source:
            await asyncio.to_thread(camera_service.stop)
            camera_service.source = source
        if not browser_camera and not camera_service.is_running:
            camera_service.start()

        await websocket.send_json({
            "type": "camera_mode",
            "mode": "browser" if browser_camera else "backend",
            "preview_fps": settings.STREAM_PREVIEW_FPS,
            "tracker_enabled": tracker is not None,
        })

        while True:
            _stream_frame_counter += 1
            start_time = time.time()
            attendance_events = []
            welcome_events = []
            recognition_ran = False
            frame_seq: Optional[int] = None

            if browser_camera:
                payload = await websocket.receive_bytes()
                frame = await loop.run_in_executor(None, _decode_browser_frame, payload)
                if frame is None:
                    await websocket.send_json({
                        "type": "error",
                        "message": "Invalid or oversized camera frame",
                    })
                    continue
                camera_service.set_external_stream_active(True)
            elif has_zero_copy_capture:
                frame_seq, frame = camera_service.get_latest_frame(copy=False)
            else:
                frame = camera_service.get_frame()

            if frame is None:
                status = camera_service.get_status()
                message = "Camera is starting" if status.get("starting") else "Camera not available"
                await websocket.send_json({
                    "type": "status",
                    "message": message,
                    "status": status,
                })
                await asyncio.sleep(0.2)
                continue

            if recognition_future and recognition_future.done():
                try:
                    result = recognition_future.result()
                    latest_faces = result["faces"]
                    attendance_events = result["attendance_events"]
                    welcome_events = result["welcome_events"]
                    latest_recognition_time_ms = result["recognition_time_ms"]
                    latest_detect_time_ms = result.get("detect_time_ms")
                    latest_embed_time_ms = result.get("embed_time_ms")
                    latest_embed_skipped = result.get("embed_skipped", 0)
                    latest_recognition_at = time.time()
                    recognition_ran = True
                    if camera_audio_service is not None:
                        for welcome_event in welcome_events:
                            camera_audio_service.enqueue(welcome_event)
                except Exception as e:
                    logger.error(f"Recognition worker error: {e}")
                finally:
                    recognition_future = None

            # Avoid re-encoding and resending identical frames when camera FPS < preview FPS
            if (
                frame_seq is not None
                and frame_seq == last_sent_frame_seq
                and not recognition_ran
            ):
                await asyncio.sleep(min(0.015, preview_interval))
                continue

            should_run_recognition = (
                recognition_future is None
                and (
                    latest_recognition_at == 0
                    or _stream_frame_counter % recognition_interval == 0
                )
            )
            if should_run_recognition:
                # Zero-copy capture buffers are replaced atomically by camera_service
                # and treated read-only by _run_recognition; legacy mocks copy once.
                worker_frame = frame if (has_zero_copy_capture or browser_camera) else frame.copy()
                if tracker is not None:
                    recognition_future = loop.run_in_executor(
                        None,
                        _run_recognition,
                        worker_frame,
                        face_service,
                        face_index,
                        attendance_service,
                        tracker,
                    )
                else:
                    recognition_future = loop.run_in_executor(
                        None,
                        _run_recognition,
                        worker_frame,
                        face_service,
                        face_index,
                        attendance_service,
                    )

            recognition_age = time.time() - latest_recognition_at if latest_recognition_at else None
            display_faces = latest_faces
            if recognition_age is not None and max_stale_seconds and recognition_age > max_stale_seconds:
                display_faces = []

            encode_start = time.perf_counter()
            frame_b64 = await loop.run_in_executor(
                None,
                _render_and_encode_preview,
                frame,
                display_faces,
                preview_max_width,
                jpeg_quality,
            )
            encode_time_ms = round((time.perf_counter() - encode_start) * 1000, 1)
            last_sent_frame_seq = frame_seq

            # Send frame and detection data
            message = {
                "type": "frame",
                "frame": frame_b64,
                "faces": display_faces,
                "attendance_events": attendance_events,
                "welcome_events": welcome_events if recognition_ran else [],
                "timestamp": datetime.now().isoformat(),
                "process_time_ms": round((time.time() - start_time) * 1000, 1),
                "encode_time_ms": encode_time_ms,
                "recognition_time_ms": latest_recognition_time_ms,
                "detect_time_ms": latest_detect_time_ms,
                "embed_time_ms": latest_embed_time_ms,
                "embed_skipped": latest_embed_skipped,
                "tracker_enabled": tracker is not None,
                "recognition_age_ms": round(recognition_age * 1000, 1) if recognition_age is not None else None,
                "recognition_pending": recognition_future is not None,
                "recognition_ran": recognition_ran,
            }
            await websocket.send_json(message)

            # Preview frame rate control
            elapsed = time.time() - start_time
            sleep_time = max(0, preview_interval - elapsed)
            if sleep_time > 0:
                await asyncio.sleep(sleep_time)

    except WebSocketDisconnect:
        logger.info("WebSocket client disconnected")
    except Exception as e:
        logger.error(f"WebSocket error: {e}")
        try:
            await websocket.close()
        except Exception:
            pass
    finally:
        _welcome_cache.clear()
        if tracker is not None:
            tracker.reset()
        try:
            if browser_camera:
                camera_service.set_external_stream_active(False)
            else:
                await asyncio.to_thread(camera_service.stop)
        finally:
            _camera_stream_lock.release()


def _decode_browser_frame(payload: bytes) -> np.ndarray | None:
    """Decode a bounded JPEG payload received from a browser camera."""
    if not payload or len(payload) > MAX_BROWSER_FRAME_BYTES:
        return None

    encoded = np.frombuffer(payload, dtype=np.uint8)
    return cv2.imdecode(encoded, cv2.IMREAD_COLOR)


def _render_and_encode_preview(
    frame: np.ndarray,
    faces_data: list[dict],
    max_width: int = 720,
    jpeg_quality: int = 70,
) -> str:
    """Resize large frames once, draw face overlays, and encode as base64 JPEG."""
    h, w = frame.shape[:2]
    scale = 1.0
    if max_width > 0 and w > max_width:
        scale = max_width / float(w)
        new_h = max(1, int(round(h * scale)))
        annotated = cv2.resize(frame, (max_width, new_h), interpolation=cv2.INTER_LINEAR)
    else:
        annotated = frame.copy()

    _draw_overlay_inplace(annotated, faces_data, scale=scale)
    _, buffer = cv2.imencode(
        ".jpg", annotated, [cv2.IMWRITE_JPEG_QUALITY, jpeg_quality]
    )
    return base64.b64encode(buffer).decode("utf-8")


def _can_skip_attendance_db(attendance_service, employee_id: int) -> bool:
    """Check if attendance_service supports fast-path DB skipping for this employee."""
    checker = getattr(attendance_service, "can_skip_db_check", None)
    if callable(checker):
        return checker(employee_id) is True
    return False


def _process_attendance_batch(
    attendance_service,
    candidates: list[tuple[int, float]],
) -> list[dict]:
    """Process attendance for recognized employees using at most one DB session."""
    if not candidates or attendance_service is None:
        return []

    # Deduplicate by employee_id keeping highest similarity in this frame
    by_employee: dict[int, float] = {}
    for emp_id, sim in candidates:
        prev = by_employee.get(emp_id)
        if prev is None or sim > prev:
            by_employee[emp_id] = sim

    pending_db = [
        (emp_id, sim)
        for emp_id, sim in by_employee.items()
        if not _can_skip_attendance_db(attendance_service, emp_id)
    ]
    if not pending_db:
        return []

    events: list[dict] = []
    db: Session = SessionLocal()
    try:
        for emp_id, sim in pending_db:
            event = attendance_service.process_recognition(
                db=db,
                employee_id=emp_id,
                confidence=sim,
            )
            if event:
                events.append(event)
    finally:
        db.close()
    return events


def _run_recognition(
    frame: np.ndarray,
    face_service,
    face_index,
    attendance_service,
    tracker: Optional[FaceTracker] = None,
) -> dict:
    """
    Run face detection, tracking, selective ArcFace recognition, and attendance.
    Runs in a thread pool executor.
    """
    start_time = time.perf_counter()
    faces_data: list[dict] = []
    attendance_events: list[dict] = []
    welcome_events: list[dict] = []
    detect_time_ms = 0.0
    embed_time_ms = 0.0
    embed_skipped = 0

    try:
        # Only pre-downscale very high-resolution frames (> MAX_DETECT_DIM) to
        # avoid double-resizing while keeping sharp crops for ArcFace.
        h, w = frame.shape[:2]
        scale = 1.0
        detect_frame = frame
        if max(h, w) > MAX_DETECT_DIM:
            scale = MAX_DETECT_DIM / float(max(h, w))
            detect_frame = cv2.resize(
                frame,
                (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
                interpolation=cv2.INTER_LINEAR,
            )

        use_split_inference = (
            getattr(face_service, "supports_split_inference", False) is True
        )

        if use_split_inference:
            faces_data, attendance_events, welcome_events, detect_time_ms, embed_time_ms, embed_skipped = (
                _run_split_recognition(
                    frame=frame,
                    detect_frame=detect_frame,
                    scale=scale,
                    face_service=face_service,
                    face_index=face_index,
                    attendance_service=attendance_service,
                    tracker=tracker,
                )
            )
        else:
            faces_data, attendance_events, welcome_events, detect_time_ms = (
                _run_legacy_recognition(
                    frame=frame,
                    detect_frame=detect_frame,
                    scale=scale,
                    face_service=face_service,
                    face_index=face_index,
                    attendance_service=attendance_service,
                )
            )

    except Exception as e:
        logger.error(f"Frame processing error: {e}")

    return {
        "faces": faces_data,
        "attendance_events": attendance_events,
        "welcome_events": welcome_events,
        "recognition_time_ms": round((time.perf_counter() - start_time) * 1000, 1),
        "detect_time_ms": round(detect_time_ms, 1),
        "embed_time_ms": round(embed_time_ms, 1),
        "embed_skipped": embed_skipped,
    }


def _run_split_recognition(
    frame: np.ndarray,
    detect_frame: np.ndarray,
    scale: float,
    face_service,
    face_index,
    attendance_service,
    tracker: Optional[FaceTracker],
) -> tuple[list[dict], list[dict], list[dict], float, float, int]:
    """Optimized split pipeline: SCRFD detection -> FaceTracker -> batched ArcFace."""
    t_det = time.perf_counter()
    detected = face_service.detect_only(
        detect_frame, min_det_score=settings.FACE_DETECTION_THRESHOLD
    )
    detect_ms = (time.perf_counter() - t_det) * 1000.0

    # Map detected boxes & keypoints into original frame coordinates once
    if scale != 1.0 and detected:
        inv_scale = 1.0 / scale
        for face in detected:
            face.bbox = (face.bbox.astype(np.float32) * inv_scale).astype(np.int32)
            if face.kps is not None:
                face.kps = face.kps * inv_scale

    if not detected:
        if tracker is not None:
            tracker.update([])
        return [], [], [], detect_ms, 0.0, 0

    welcome_events: list[dict] = []
    attendance_candidates: list[tuple[int, float]] = []
    faces_data: list[dict] = []
    embed_ms = 0.0
    embed_skipped = 0

    if tracker is not None:
        now_mono = time.monotonic()
        associations = tracker.update(
            [(face.bbox, face.det_score) for face in detected],
            now=now_mono,
        )
        need_embed = [assoc for assoc in associations if assoc.needs_embedding]
        embed_skipped = len(associations) - len(need_embed)

        if need_embed:
            t_emb = time.perf_counter()
            embed_targets = [detected[assoc.detection_index] for assoc in need_embed]
            embeddings = face_service.extract_embeddings(frame, embed_targets)
            embed_ms = (time.perf_counter() - t_emb) * 1000.0

            for assoc, embedding in zip(need_embed, embeddings):
                matches = face_index.search(
                    embedding,
                    threshold=settings.FACE_RECOGNITION_THRESHOLD,
                )
                if matches:
                    employee_id, similarity = matches[0]
                    employee_info = _get_employee_info(employee_id)
                    name = employee_info["name"]
                    tracker.apply_recognition(
                        assoc.track, employee_id, name, similarity, now=now_mono
                    )
                    if _should_emit_welcome(employee_id):
                        welcome_events.append(
                            _build_welcome_event(employee_info, frame, assoc.track.bbox)
                        )
                    attendance_candidates.append((employee_id, similarity))
                else:
                    tracker.apply_recognition(
                        assoc.track, None, "Unknown", 0.0, now=now_mono
                    )

        for assoc in associations:
            track = assoc.track
            faces_data.append({
                "name": track.name,
                "employee_id": track.employee_id,
                "similarity": round(track.similarity, 4),
                "bbox": track.to_bbox_int(),
                "det_score": round(track.det_score, 3),
            })
    else:
        t_emb = time.perf_counter()
        embeddings = face_service.extract_embeddings(frame, detected)
        embed_ms = (time.perf_counter() - t_emb) * 1000.0

        for face, embedding in zip(detected, embeddings):
            x1, y1, x2, y2 = [int(v) for v in face.bbox]
            name = "Unknown"
            employee_id = None
            similarity = 0.0

            matches = face_index.search(
                embedding,
                threshold=settings.FACE_RECOGNITION_THRESHOLD,
            )
            if matches:
                employee_id, similarity = matches[0]
                employee_info = _get_employee_info(employee_id)
                name = employee_info["name"]
                if _should_emit_welcome(employee_id):
                    welcome_events.append(
                        _build_welcome_event(employee_info, frame, face.bbox)
                    )
                attendance_candidates.append((employee_id, similarity))

            faces_data.append({
                "name": name,
                "employee_id": employee_id,
                "similarity": round(similarity, 4),
                "bbox": [x1, y1, x2, y2],
                "det_score": round(face.det_score, 3),
            })

    attendance_events = _process_attendance_batch(
        attendance_service, attendance_candidates
    )
    return faces_data, attendance_events, welcome_events, detect_ms, embed_ms, embed_skipped


def _run_legacy_recognition(
    frame: np.ndarray,
    detect_frame: np.ndarray,
    scale: float,
    face_service,
    face_index,
    attendance_service,
) -> tuple[list[dict], list[dict], list[dict], float]:
    """Compatibility path for custom or mocked face_service objects."""
    t_det = time.perf_counter()
    faces = face_service.detect_faces(
        detect_frame, min_det_score=settings.FACE_DETECTION_THRESHOLD
    )
    detect_ms = (time.perf_counter() - t_det) * 1000.0

    faces_data: list[dict] = []
    welcome_events: list[dict] = []
    attendance_candidates: list[tuple[int, float]] = []

    for face in faces:
        bbox = face.bbox / scale if scale != 1.0 else face.bbox
        x1, y1, x2, y2 = int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3])

        name = "Unknown"
        employee_id = None
        similarity = 0.0

        matches = face_index.search(
            face.embedding,
            threshold=settings.FACE_RECOGNITION_THRESHOLD,
        )

        if matches:
            employee_id, similarity = matches[0]
            employee_info = _get_employee_info(employee_id)
            name = employee_info["name"]

            if _should_emit_welcome(employee_id):
                welcome_events.append(
                    _build_welcome_event(employee_info, frame, bbox)
                )
            attendance_candidates.append((employee_id, similarity))

        faces_data.append({
            "name": name,
            "employee_id": employee_id,
            "similarity": round(similarity, 4),
            "bbox": [x1, y1, x2, y2],
            "det_score": round(face.det_score, 3),
        })

    attendance_events = _process_attendance_batch(
        attendance_service, attendance_candidates
    )
    return faces_data, attendance_events, welcome_events, detect_ms


def _build_welcome_event(employee_info: dict, frame: np.ndarray, bbox: np.ndarray) -> dict:
    """Build a UI welcome payload with a cropped capture of the recognized face."""
    name = employee_info.get("name") or "bạn"
    message = employee_info.get("welcome_text") or f"Xin chào {name}. Chúc bạn một ngày tốt lành."
    captured_frame = _encode_face_capture(frame, bbox)

    return {
        "employee_id": employee_info.get("id"),
        "employee_code": employee_info.get("code"),
        "employee_name": name,
        "message": message,
        "greeting_managed": employee_info.get("greeting_managed", False),
        "image": captured_frame,
        "time": datetime.now().isoformat(),
    }


def _encode_face_capture(frame: np.ndarray, bbox: np.ndarray) -> str | None:
    """Encode a padded crop around the recognized face as base64 JPEG."""
    h, w = frame.shape[:2]
    x1, y1, x2, y2 = [int(v) for v in bbox]
    face_w = max(1, x2 - x1)
    face_h = max(1, y2 - y1)
    pad_x = int(face_w * 0.35)
    pad_y = int(face_h * 0.45)

    crop_x1 = max(0, x1 - pad_x)
    crop_y1 = max(0, y1 - pad_y)
    crop_x2 = min(w, x2 + pad_x)
    crop_y2 = min(h, y2 + pad_y)

    crop = frame[crop_y1:crop_y2, crop_x1:crop_x2]
    if crop.size == 0:
        crop = frame

    ok, buffer = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 82])
    if not ok:
        return None
    return base64.b64encode(buffer).decode("utf-8")


def _draw_overlay_inplace(
    annotated: np.ndarray, faces_data: list[dict], scale: float = 1.0
) -> np.ndarray:
    """Draw face overlays directly onto `annotated` (mutates in place)."""
    for face in faces_data:
        raw_bbox = face.get("bbox", [0, 0, 0, 0])
        if scale != 1.0:
            x1, y1, x2, y2 = [int(round(v * scale)) for v in raw_bbox]
        else:
            x1, y1, x2, y2 = [int(v) for v in raw_bbox]

        employee_id = face.get("employee_id")
        name = face.get("name") or "Unknown"
        color = (0, 255, 0) if employee_id else (0, 0, 255)

        cv2.rectangle(annotated, (x1, y1), (x2, y2), color, 2)

        label = name
        label_size, _ = cv2.getTextSize(
            label, cv2.FONT_HERSHEY_SIMPLEX, 0.6, 2
        )
        cv2.rectangle(
            annotated,
            (x1, y1 - label_size[1] - 10),
            (x1 + label_size[0], y1),
            color,
            -1,
        )
        cv2.putText(
            annotated, label, (x1, y1 - 5),
            cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 2
        )

    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cv2.putText(
        annotated, ts, (10, annotated.shape[0] - 10),
        cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1
    )
    return annotated


def _draw_overlay(frame: np.ndarray, faces_data: list[dict]) -> np.ndarray:
    """Draw the latest recognition result on a copy of a preview frame."""
    return _draw_overlay_inplace(frame.copy(), faces_data, scale=1.0)


def _get_employee_name(employee_id: int) -> str:
    return _get_employee_info(employee_id)["name"]


def _get_employee_info(employee_id: int) -> dict:
    """Fetch employee display & greeting metadata with an in-memory TTL cache."""
    ttl = settings.EMPLOYEE_CACHE_TTL_SECONDS
    now = time.monotonic()

    if ttl > 0:
        with _employee_cache_lock:
            cached = _employee_info_cache.get(employee_id)
            if cached is not None and cached[0] > now:
                return cached[1]

    db: Session = SessionLocal()
    try:
        from app.models.employee import Employee

        employee = db.query(Employee).filter(Employee.id == employee_id).first()
        if employee:
            from app.services.employee_greetings import info as greeting_info

            info = {
                "id": employee.id,
                "code": employee.employee_code,
                "name": employee.full_name,
                "greeting_managed": True,
                **greeting_info(db, employee),
            }
            if ttl > 0:
                with _employee_cache_lock:
                    _employee_info_cache[employee_id] = (now + ttl, info)
            return info
    finally:
        db.close()

    return {"id": employee_id, "code": None, "name": "Unknown"}


def _should_emit_welcome(employee_id: int) -> bool:
    now = time.time()
    last_emit = _welcome_cache.get(employee_id)
    if last_emit and now - last_emit < WELCOME_REPEAT_SECONDS:
        return False

    _welcome_cache[employee_id] = now
    return True
