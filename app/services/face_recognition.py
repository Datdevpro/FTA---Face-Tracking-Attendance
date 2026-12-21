"""
Face Recognition Service using InsightFace (SCRFD + ArcFace).

Optimized for Jetson Orin Nano Super & desktop deployments:
- Loads ONLY detection (SCRFD) and recognition (ArcFace) ONNX models, skipping
  unused sub-models (2d106det, 1k3d68, genderage) before session creation.
- Supports TensorRT FP16 (with disk engine cache), CUDA, and CPU providers.
- Splits face detection from batched embedding extraction so the live stream
  tracker can skip redundant ArcFace inference for already-identified faces.
- Allows skipping Laplacian quality scoring during live streaming.
"""

import ctypes
import ctypes.util
import glob
import logging
import os
import site
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np

logger = logging.getLogger(__name__)

# InsightFace is imported lazily to avoid import errors during testing
_insightface = None
_dll_directory_handles = []
_preloaded_cuda_dlls = []

MAX_REC_BATCH_SIZE = 8
GPU_PROVIDERS = {"TensorrtExecutionProvider", "CUDAExecutionProvider"}


def _get_insightface():
    """Lazy import of insightface module."""
    global _insightface
    if _insightface is None:
        import insightface

        _insightface = insightface
    return _insightface


def _has_tensorrt_library() -> bool:
    """Check whether native TensorRT shared libraries (libnvinfer) exist on host."""
    if sys.platform.startswith("win"):
        return bool(
            ctypes.util.find_library("nvinfer")
            or ctypes.util.find_library("nvinfer_10")
        )

    if ctypes.util.find_library("nvinfer"):
        return True

    for pattern in (
        "/usr/lib/aarch64-linux-gnu/libnvinfer.so*",
        "/usr/lib/x86_64-linux-gnu/libnvinfer.so*",
        "/usr/local/TensorRT*/lib/libnvinfer.so*",
        "/usr/lib/libnvinfer.so*",
    ):
        if glob.glob(pattern):
            return True
    return False


def inspect_onnx_providers() -> Dict[str, Any]:
    """Inspect available ONNX Runtime providers and TensorRT availability."""
    import onnxruntime as ort

    available = list(ort.get_available_providers())
    has_trt_provider = "TensorrtExecutionProvider" in available
    has_trt_lib = _has_tensorrt_library()
    return {
        "available_providers": available,
        "has_tensorrt_provider": has_trt_provider,
        "has_tensorrt_library": has_trt_lib,
        "has_tensorrt": has_trt_provider and has_trt_lib,
        "has_cuda": "CUDAExecutionProvider" in available,
        "has_cpu": "CPUExecutionProvider" in available,
    }


def _prepare_cuda_dll_search_path(ort):
    """Make CUDA/cuDNN DLLs discoverable for ONNX Runtime on Windows."""
    if not hasattr(os, "add_dll_directory"):
        if hasattr(ort, "preload_dlls"):
            try:
                ort.preload_dlls()
            except Exception as exc:
                logger.debug(f"Skipping ort.preload_dlls() on non-Windows: {exc}")
        return

    candidate_dirs = []

    cuda_path = os.environ.get("CUDA_PATH")
    if cuda_path:
        candidate_dirs.append(Path(cuda_path) / "bin")

    for site_path in site.getsitepackages():
        nvidia_path = Path(site_path) / "nvidia"
        if not nvidia_path.exists():
            continue
        candidate_dirs.extend(
            path for path in nvidia_path.glob("*\\bin") if path.is_dir()
        )

    seen = set()
    for path in candidate_dirs:
        resolved = str(path.resolve())
        if resolved in seen or not path.exists():
            continue
        seen.add(resolved)
        _dll_directory_handles.append(os.add_dll_directory(resolved))

    path_entries = os.environ.get("PATH", "").split(os.pathsep)
    new_path_entries = [path for path in seen if path not in path_entries]
    if new_path_entries:
        os.environ["PATH"] = os.pathsep.join([*new_path_entries, *path_entries])

    if hasattr(ort, "preload_dlls"):
        ort.preload_dlls()

    for directory in seen:
        for dll_path in sorted(Path(directory).glob("cudnn*.dll")):
            try:
                _preloaded_cuda_dlls.append(ctypes.WinDLL(str(dll_path)))
            except OSError as exc:
                logger.warning(f"Could not preload CUDA DLL {dll_path}: {exc}")


def _read_onnx_io_meta(onnx_path: Path) -> Tuple[Optional[str], List[int], int]:
    """Read input name, input shape, and output count without creating an ORT session."""
    try:
        import onnx

        model = onnx.load(str(onnx_path), load_external_data=False)
        graph = model.graph
        if not graph.input:
            return None, [], len(graph.output)
        first_input = graph.input[0]
        dims = [
            dim.dim_value if dim.HasField("dim_value") else 0
            for dim in first_input.type.tensor_type.shape.dim
        ]
        return first_input.name, dims, len(graph.output)
    except Exception:
        return None, [], 0


def _locate_det_and_rec_onnx(model_dir: Path) -> Tuple[Optional[Path], Optional[Path]]:
    """
    Find only the detection and recognition ONNX files inside an InsightFace pack.

    Avoids instantiating ONNX Runtime / TensorRT sessions for unused models
    (2d106det.onnx, 1k3d68.onnx, genderage.onnx).
    """
    onnx_files = sorted(model_dir.glob("*.onnx"))
    det_file: Optional[Path] = None
    rec_file: Optional[Path] = None

    det_prefixes = ("det_", "scrfd", "retinaface")
    rec_prefixes = ("w600k_", "glintr", "webface_", "rec_", "r50", "r100", "mbf")

    for path in onnx_files:
        name = path.name.lower()
        if det_file is None and name.startswith(det_prefixes):
            det_file = path
        elif rec_file is None and name.startswith(rec_prefixes):
            rec_file = path

    if det_file is not None and rec_file is not None:
        return det_file, rec_file

    # Fallback: inspect protobuf headers without building ORT sessions
    for path in onnx_files:
        if path in (det_file, rec_file):
            continue
        _, dims, num_outputs = _read_onnx_io_meta(path)
        if det_file is None and num_outputs >= 5:
            det_file = path
            continue
        if (
            rec_file is None
            and len(dims) >= 4
            and dims[2] == dims[3]
            and dims[2] >= 112
            and dims[2] % 16 == 0
            and dims[2] not in (96, 192)
        ):
            rec_file = path

    return det_file, rec_file


class DetectedFace:
    """Lightweight face detection output (prior to embedding extraction)."""

    __slots__ = ("bbox", "kps", "det_score")

    def __init__(
        self,
        bbox: np.ndarray,
        kps: Optional[np.ndarray] = None,
        det_score: float = 0.0,
    ):
        self.bbox = bbox  # [x1, y1, x2, y2] as int32
        self.kps = kps  # 5x2 facial keypoints
        self.det_score = det_score


class FaceInfo:
    """Data class for a detected and encoded face."""

    def __init__(
        self,
        bbox: np.ndarray,
        embedding: np.ndarray,
        landmark: Optional[np.ndarray] = None,
        det_score: float = 0.0,
        quality_score: float = 0.0,
    ):
        self.bbox = bbox  # [x1, y1, x2, y2]
        self.embedding = embedding  # 512-dim normalized vector
        self.landmark = landmark  # 5 facial landmarks
        self.det_score = det_score  # Detection confidence
        self.quality_score = quality_score  # Face quality score


class FaceRecognitionService:
    """
    Face recognition service using InsightFace (SCRFD + ArcFace).

    Loads only detection and recognition models for lower memory footprint
    and faster inference on Jetson Orin Nano Super and desktop CPUs/GPUs.
    """

    def __init__(
        self,
        model_name: str = "buffalo_l",
        models_dir: str = "./data/models",
        det_size: int = 320,
        onnx_provider: str = "cpu",
        trt_fp16: bool = True,
        trt_cache_dir: Optional[str] = None,
        intra_threads: int = 0,
    ):
        self.model_name = model_name
        self.models_dir = models_dir
        self.det_size = det_size
        self.onnx_provider = onnx_provider
        self.trt_fp16 = trt_fp16
        self.trt_cache_dir = trt_cache_dir or str(Path(models_dir) / "trt_cache")
        self.intra_threads = intra_threads

        self.active_provider: Optional[str] = None
        self.active_providers: List[str] = []
        self.loaded_modules: List[str] = []
        self.tensorrt_available: bool = False
        self.cuda_available: bool = False
        self.provider_warning: Optional[str] = None

        self._app = None
        self._det_model = None
        self._rec_model = None
        self._initialized = False

    def initialize(self):
        """
        Load only the detection and recognition models from the InsightFace pack.
        Downloads the model pack automatically if not present.
        """
        if self._initialized:
            return

        logger.info(f"Loading InsightFace model: {self.model_name} (detection + recognition only)")
        start = time.time()

        insightface = _get_insightface()
        models_path = Path(self.models_dir)
        models_path.mkdir(parents=True, exist_ok=True)

        import onnxruntime as ort

        ort.set_default_logger_severity(3)
        provider_info = inspect_onnx_providers()
        available_providers = provider_info["available_providers"]
        self.tensorrt_available = provider_info["has_tensorrt"]
        self.cuda_available = provider_info["has_cuda"]
        self.provider_warning = None

        logger.info(
            "Available ONNX Runtime providers: %s (TensorRT ready: %s, CUDA ready: %s)",
            available_providers,
            self.tensorrt_available,
            self.cuda_available,
        )

        requested = (self.onnx_provider or "cpu").strip().lower()
        candidate_modes = self._resolve_candidate_modes(requested, provider_info)

        last_error: Optional[Exception] = None
        for mode in candidate_modes:
            try:
                if mode in {"tensorrt", "cuda"}:
                    _prepare_cuda_dll_search_path(ort)

                ctx_id = -1 if mode == "cpu" else 0
                self._prepare_models(insightface, ort, models_path, mode, ctx_id)
                self._warmup()

                bound_providers = self._get_bound_providers()
                if mode == "tensorrt" and "TensorrtExecutionProvider" not in bound_providers:
                    raise RuntimeError(
                        f"TensorrtExecutionProvider did not attach (bound: {bound_providers})"
                    )
                if mode == "cuda" and "CUDAExecutionProvider" not in bound_providers:
                    raise RuntimeError(
                        f"CUDAExecutionProvider did not attach (bound: {bound_providers})"
                    )

                self.active_providers = bound_providers
                self.active_provider = bound_providers[0] if bound_providers else None
                self.loaded_modules = ["detection", "recognition"]
                self._initialized = True
                elapsed = time.time() - start
                logger.info(
                    "InsightFace ready in %.2fs (model=%s, modules=%s, det_size=%d, active_provider=%s)",
                    elapsed,
                    self.model_name,
                    self.loaded_modules,
                    self.det_size,
                    self.active_provider,
                )
                return
            except Exception as exc:
                last_error = exc
                self._det_model = None
                self._rec_model = None
                self._app = None
                if mode == candidate_modes[-1]:
                    raise
                logger.warning(
                    "Initialization with mode '%s' failed (%s); falling back to next provider.",
                    mode,
                    exc,
                )

        if last_error is not None:
            raise last_error

    def _resolve_candidate_modes(
        self, requested: str, provider_info: Dict[str, Any]
    ) -> List[str]:
        """Build ordered fallback chain of runtime modes."""
        has_trt = provider_info["has_tensorrt"]
        has_cuda = provider_info["has_cuda"]

        if requested in {"tensorrt", "trt"}:
            if has_trt:
                logger.info("Requesting TensorRT FP16 inference (TensorrtExecutionProvider).")
                return [m for m in ("tensorrt", "cuda" if has_cuda else None, "cpu") if m]
            self.provider_warning = (
                "TensorRT (TensorrtExecutionProvider / libnvinfer) không khả dụng trên thiết bị này; "
                "đã chuyển sang chế độ dự phòng."
            )
            logger.warning(self.provider_warning)
            return ["cuda", "cpu"] if has_cuda else ["cpu"]

        if requested == "auto":
            modes = []
            if has_trt:
                modes.append("tensorrt")
            if has_cuda:
                modes.append("cuda")
            modes.append("cpu")
            return modes

        if requested in {"cuda", "gpu"}:
            if has_cuda:
                logger.info("Using GPU for face recognition inference (CUDAExecutionProvider).")
                return ["cuda", "cpu"]
            self.provider_warning = (
                "CUDAExecutionProvider không khả dụng trên thiết bị này; "
                "đang sử dụng CPUExecutionProvider."
            )
            logger.warning(self.provider_warning)
            return ["cpu"]

        logger.info("Using CPU for face recognition inference (CPUExecutionProvider).")
        return ["cpu"]

    def _build_session_options(self, ort, mode: str):
        """Create tuned ONNX Runtime SessionOptions for Jetson ARM64 / desktop."""
        sess_options = ort.SessionOptions()
        sess_options.graph_optimization_level = (
            ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        )
        sess_options.enable_mem_pattern = True
        sess_options.enable_cpu_mem_arena = True

        if self.intra_threads > 0:
            intra = self.intra_threads
        elif mode == "cpu":
            cpu_count = os.cpu_count() or 4
            # Leave headroom for camera capture & WebSocket JPEG encode threads.
            intra = min(4, max(1, cpu_count))
        else:
            intra = 2

        sess_options.intra_op_num_threads = intra
        sess_options.inter_op_num_threads = 1
        return sess_options

    def _build_providers_for_model(
        self,
        mode: str,
        role: str,
        onnx_path: Path,
        include_trt_profiles: bool = True,
    ) -> List[Any]:
        """Build ONNX Runtime provider list + options for detection or recognition."""
        if mode == "cpu":
            return ["CPUExecutionProvider"]

        cuda_opts = {
            "device_id": 0,
            "arena_extend_strategy": "kSameAsRequested",
        }
        if mode == "cuda":
            return [("CUDAExecutionProvider", cuda_opts), "CPUExecutionProvider"]

        # TensorRT mode with FP16 & persistent disk engine cache
        cache_subdir = (
            f"det_{self.det_size}" if role == "detection" else "rec"
        )
        cache_dir = Path(self.trt_cache_dir) / self.model_name / cache_subdir
        cache_dir.mkdir(parents=True, exist_ok=True)

        trt_opts: Dict[str, Any] = {
            "device_id": 0,
            "trt_fp16_enable": bool(self.trt_fp16),
            "trt_engine_cache_enable": True,
            "trt_engine_cache_path": str(cache_dir),
            "trt_max_workspace_size": 1 << 30,  # 1 GiB safe cap for 8GB Jetson
        }

        if include_trt_profiles:
            input_name, _, _ = _read_onnx_io_meta(onnx_path)
            if input_name:
                if role == "detection":
                    shape = f"{input_name}:1x3x{self.det_size}x{self.det_size}"
                    trt_opts["trt_profile_min_shapes"] = shape
                    trt_opts["trt_profile_opt_shapes"] = shape
                    trt_opts["trt_profile_max_shapes"] = shape
                else:
                    trt_opts["trt_profile_min_shapes"] = f"{input_name}:1x3x112x112"
                    trt_opts["trt_profile_opt_shapes"] = f"{input_name}:1x3x112x112"
                    trt_opts["trt_profile_max_shapes"] = (
                        f"{input_name}:{MAX_REC_BATCH_SIZE}x3x112x112"
                    )

        return [
            ("TensorrtExecutionProvider", trt_opts),
            ("CUDAExecutionProvider", cuda_opts),
            "CPUExecutionProvider",
        ]

    def _create_ort_session(self, ort, onnx_path: Path, mode: str, role: str):
        """Create an ORT InferenceSession, retrying TRT without explicit profiles if needed."""
        sess_options = self._build_session_options(ort, mode)
        providers = self._build_providers_for_model(
            mode, role, onnx_path, include_trt_profiles=True
        )
        try:
            return ort.InferenceSession(
                str(onnx_path),
                sess_options=sess_options,
                providers=providers,
            )
        except Exception as exc:
            if mode != "tensorrt":
                raise
            logger.warning(
                "TensorRT session with explicit shape profiles failed for %s (%s); "
                "retrying with default TensorRT options.",
                onnx_path.name,
                exc,
            )
            fallback_providers = self._build_providers_for_model(
                mode, role, onnx_path, include_trt_profiles=False
            )
            return ort.InferenceSession(
                str(onnx_path),
                sess_options=sess_options,
                providers=fallback_providers,
            )

    def _prepare_models(
        self, insightface, ort, models_path: Path, mode: str, ctx_id: int
    ):
        """Load ONLY detection & recognition models directly without unused sub-models."""
        from insightface.model_zoo.arcface_onnx import ArcFaceONNX
        from insightface.model_zoo.retinaface import RetinaFace
        from insightface.utils.storage import ensure_available

        model_dir = Path(
            ensure_available("models", self.model_name, root=str(models_path))
        )
        det_onnx, rec_onnx = _locate_det_and_rec_onnx(model_dir)

        if det_onnx is not None and rec_onnx is not None:
            logger.info(
                "Loading selective ONNX models: detection=%s, recognition=%s",
                det_onnx.name,
                rec_onnx.name,
            )
            det_session = self._create_ort_session(ort, det_onnx, mode, "detection")
            rec_session = self._create_ort_session(ort, rec_onnx, mode, "recognition")

            self._det_model = RetinaFace(model_file=str(det_onnx), session=det_session)
            self._rec_model = ArcFaceONNX(model_file=str(rec_onnx), session=rec_session)
            self._det_model.prepare(
                ctx_id=ctx_id, input_size=(self.det_size, self.det_size)
            )
            self._rec_model.prepare(ctx_id=ctx_id)
            self._app = None
            return

        # Fallback for custom packs with non-standard ONNX layout
        logger.warning(
            "Could not directly match det/rec ONNX files in %s; falling back to FaceAnalysis(allowed_modules).",
            model_dir,
        )
        providers = (
            ["CPUExecutionProvider"]
            if mode == "cpu"
            else (
                ["TensorrtExecutionProvider", "CUDAExecutionProvider", "CPUExecutionProvider"]
                if mode == "tensorrt"
                else ["CUDAExecutionProvider", "CPUExecutionProvider"]
            )
        )
        self._app = insightface.app.FaceAnalysis(
            name=self.model_name,
            root=str(models_path),
            allowed_modules=["detection", "recognition"],
            providers=providers,
        )
        self._app.prepare(ctx_id=ctx_id, det_size=(self.det_size, self.det_size))
        self._det_model = self._app.det_model
        self._rec_model = self._app.models.get("recognition")

    def _get_bound_providers(self) -> List[str]:
        """Inspect actual providers attached to the loaded detection session."""
        if self._det_model is not None and hasattr(self._det_model, "session"):
            return list(self._det_model.session.get_providers())
        return []

    def _warmup(self):
        """Run one dummy inference on det + rec models to warm up TRT/CUDA kernels."""
        if self._det_model is not None:
            dummy_frame = np.zeros((self.det_size, self.det_size, 3), dtype=np.uint8)
            self._det_model.detect(dummy_frame, max_num=1, metric="default")
        if self._rec_model is not None:
            input_w, input_h = getattr(self._rec_model, "input_size", (112, 112))
            dummy_crop = np.zeros((input_h, input_w, 3), dtype=np.uint8)
            self._rec_model.get_feat([dummy_crop])

    def detect_only(
        self,
        frame: np.ndarray,
        min_det_score: float = 0.5,
        max_num: int = 0,
    ) -> List[DetectedFace]:
        """
        Run SCRFD face detection only (no ArcFace embedding extraction).

        Filters low-confidence detections immediately before any face alignment
        or recognition inference.
        """
        if not self._initialized:
            self.initialize()

        bboxes, kpss = self._det_model.detect(
            frame, max_num=max_num, metric="default"
        )
        if bboxes is None or bboxes.shape[0] == 0:
            return []

        results: List[DetectedFace] = []
        for i in range(bboxes.shape[0]):
            det_score = float(bboxes[i, 4])
            if det_score < min_det_score:
                continue
            kps = kpss[i] if kpss is not None else None
            results.append(
                DetectedFace(
                    bbox=bboxes[i, 0:4].astype(np.int32),
                    kps=kps,
                    det_score=det_score,
                )
            )
        return results

    def extract_embeddings(
        self,
        frame: np.ndarray,
        detected_faces: Sequence[DetectedFace],
    ) -> List[np.ndarray]:
        """
        Extract L2-normalized 512-dim ArcFace embeddings for selected faces.

        Batches aligned 112x112 face crops in chunks up to MAX_REC_BATCH_SIZE
        for higher GPU/TensorRT throughput.
        """
        if not detected_faces:
            return []
        if not self._initialized:
            self.initialize()

        from insightface.utils import face_align

        input_size = getattr(self._rec_model, "input_size", (112, 112))[0]
        frame_h, frame_w = frame.shape[:2]

        aligned_crops: List[np.ndarray] = []
        for face in detected_faces:
            if face.kps is not None:
                crop = face_align.norm_crop(
                    frame, landmark=face.kps, image_size=input_size
                )
            else:
                x1, y1, x2, y2 = [int(v) for v in face.bbox]
                x1, y1 = max(0, x1), max(0, y1)
                x2, y2 = min(frame_w, x2), min(frame_h, y2)
                roi = frame[y1:y2, x1:x2]
                if roi.size == 0:
                    crop = np.zeros((input_size, input_size, 3), dtype=np.uint8)
                else:
                    crop = cv2.resize(roi, (input_size, input_size))
            aligned_crops.append(crop)

        embeddings: List[np.ndarray] = []
        for start_idx in range(0, len(aligned_crops), MAX_REC_BATCH_SIZE):
            batch = aligned_crops[start_idx : start_idx + MAX_REC_BATCH_SIZE]
            feats = np.asarray(self._rec_model.get_feat(batch), dtype=np.float32)
            if feats.ndim == 1:
                feats = feats.reshape(1, -1)
            norms = np.linalg.norm(feats, axis=1, keepdims=True)
            norms = np.maximum(norms, 1e-12)
            normalized = feats / norms
            for row in normalized:
                embeddings.append(row.astype(np.float32, copy=False))

        return embeddings

    def detect_faces(
        self,
        frame: np.ndarray,
        min_det_score: float = 0.5,
        assess_quality: bool = True,
    ) -> List[FaceInfo]:
        """
        Detect faces in a frame and extract normalized embeddings.

        Args:
            frame: BGR image (OpenCV format).
            min_det_score: Minimum detection confidence threshold.
            assess_quality: Compute blur/angle/size quality score (set False
                in live streaming to avoid unnecessary Laplacian CPU overhead).

        Returns:
            List of FaceInfo objects with bboxes and embeddings.
        """
        if not self._initialized:
            self.initialize()

        detected = self.detect_only(frame, min_det_score=min_det_score)
        if not detected:
            return []

        embeddings = self.extract_embeddings(frame, detected)
        results: List[FaceInfo] = []

        for det_face, embedding in zip(detected, embeddings):
            quality = (
                self._assess_quality(det_face, frame) if assess_quality else 0.0
            )
            results.append(
                FaceInfo(
                    bbox=det_face.bbox,
                    embedding=embedding,
                    landmark=det_face.kps,
                    det_score=det_face.det_score,
                    quality_score=quality,
                )
            )

        return results

    def extract_embedding(self, frame: np.ndarray) -> Optional[np.ndarray]:
        """
        Extract face embedding from a frame containing a face.

        Returns:
            512-dim normalized embedding vector, or None if no face detected.
        """
        faces = self.detect_faces(frame, assess_quality=False)
        if not faces:
            return None
        best_face = max(faces, key=lambda f: f.det_score)
        return best_face.embedding

    def _assess_quality(self, face, frame: np.ndarray) -> float:
        """
        Assess face quality based on multiple factors:
        - Detection confidence
        - Face size relative to frame
        - Face aspect ratio
        - Blur estimation (Laplacian variance)

        Returns:
            Quality score between 0.0 and 1.0.
        """
        scores = []

        # 1. Detection confidence (weight: 0.3)
        scores.append(float(face.det_score) * 0.3)

        # 2. Face size score (weight: 0.25)
        bbox = face.bbox
        face_width = bbox[2] - bbox[0]
        face_height = bbox[3] - bbox[1]
        frame_h, frame_w = frame.shape[:2]
        face_area_ratio = (face_width * face_height) / max(frame_w * frame_h, 1)
        if face_area_ratio < 0.01:
            size_score = 0.2
        elif face_area_ratio < 0.05:
            size_score = 0.6
        elif face_area_ratio < 0.30:
            size_score = 1.0
        else:
            size_score = 0.8
        scores.append(size_score * 0.25)

        # 3. Face aspect ratio (weight: 0.15)
        aspect = face_width / max(face_height, 1)
        if 0.65 <= aspect <= 0.85:
            aspect_score = 1.0
        elif 0.5 <= aspect <= 1.0:
            aspect_score = 0.7
        else:
            aspect_score = 0.3
        scores.append(aspect_score * 0.15)

        # 4. Blur estimation (weight: 0.3) — Laplacian variance
        x1, y1, x2, y2 = [int(v) for v in face.bbox]
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(frame_w, x2), min(frame_h, y2)
        if x2 > x1 and y2 > y1:
            face_roi = frame[y1:y2, x1:x2]
            gray = cv2.cvtColor(face_roi, cv2.COLOR_BGR2GRAY)
            laplacian_var = cv2.Laplacian(gray, cv2.CV_64F).var()
            if laplacian_var > 200:
                blur_score = 1.0
            elif laplacian_var > 100:
                blur_score = 0.8
            elif laplacian_var > 50:
                blur_score = 0.5
            else:
                blur_score = 0.2
        else:
            blur_score = 0.0
        scores.append(blur_score * 0.3)

        return min(sum(scores), 1.0)

    @staticmethod
    def compute_similarity(embedding1: np.ndarray, embedding2: np.ndarray) -> float:
        """Compute cosine similarity between two normalized face embeddings."""
        return float(np.dot(embedding1, embedding2))

    @staticmethod
    def embedding_to_bytes(embedding: np.ndarray) -> bytes:
        """Convert numpy embedding to bytes for database storage."""
        return embedding.astype(np.float32).tobytes()

    @staticmethod
    def bytes_to_embedding(data: bytes) -> np.ndarray:
        """Convert bytes back to numpy embedding."""
        return np.frombuffer(data, dtype=np.float32).copy()

    @property
    def is_initialized(self) -> bool:
        return self._initialized

    @property
    def is_using_gpu(self) -> bool:
        return self.active_provider in GPU_PROVIDERS

    @property
    def is_using_tensorrt(self) -> bool:
        return self.active_provider == "TensorrtExecutionProvider"

    @property
    def supports_split_inference(self) -> bool:
        return True
