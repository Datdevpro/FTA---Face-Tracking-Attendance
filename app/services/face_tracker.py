"""
Lightweight IoU-based face tracker for real-time attendance streaming.

Associates SCRFD detections across frames using predicted IoU matching,
smooths bounding boxes with an EMA filter, and determines when each track
actually needs an expensive ArcFace embedding + FAISS lookup.
"""

import time
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

import numpy as np


def _bbox_area(bbox: np.ndarray) -> float:
    w = max(0.0, float(bbox[2] - bbox[0]))
    h = max(0.0, float(bbox[3] - bbox[1]))
    return w * h


def compute_iou(box_a: np.ndarray, box_b: np.ndarray) -> float:
    """Compute Intersection-over-Union between two [x1, y1, x2, y2] boxes."""
    x1 = max(float(box_a[0]), float(box_b[0]))
    y1 = max(float(box_a[1]), float(box_b[1]))
    x2 = min(float(box_a[2]), float(box_b[2]))
    y2 = min(float(box_a[3]), float(box_b[3]))

    inter_w = max(0.0, x2 - x1)
    inter_h = max(0.0, y2 - y1)
    inter = inter_w * inter_h
    if inter <= 0.0:
        return 0.0

    area_a = _bbox_area(box_a)
    area_b = _bbox_area(box_b)
    union = area_a + area_b - inter
    if union <= 0.0:
        return 0.0
    return inter / union


@dataclass
class TrackedFace:
    """Persistent state for one tracked face across detection cycles."""

    track_id: int
    bbox: np.ndarray
    raw_bbox: np.ndarray
    det_score: float
    last_seen_at: float
    velocity: np.ndarray = field(default_factory=lambda: np.zeros(4, dtype=np.float32))
    employee_id: Optional[int] = None
    name: str = "Unknown"
    similarity: float = 0.0
    last_recognized_at: float = 0.0
    last_verified_at: float = 0.0
    embedding_area_ref: float = 0.0
    hits: int = 1
    missed: int = 0
    force_reverify: bool = True

    def predicted_bbox(self) -> np.ndarray:
        """Estimate current position using damped velocity."""
        return self.bbox + 0.5 * self.velocity

    def to_bbox_int(self) -> List[int]:
        return [int(round(v)) for v in self.bbox]


@dataclass
class TrackAssociation:
    """Result of associating one incoming detection with a tracked face."""

    track: TrackedFace
    detection_index: int
    needs_embedding: bool


class FaceTracker:
    """
    Tracking-by-detection face tracker with smart embedding skipping.

    - Matched tracks that already have a verified identity skip ArcFace until
      `reverify_seconds` elapses, a significant face scale jump occurs, or the
      track reappears after >= 2 missed cycles.
    - Unknown tracks throttle ArcFace retries to `unknown_retry_seconds`.
    - Tracks missed for more than `max_missed` cycles (or `max_missed_seconds`)
      are expired automatically.
    """

    def __init__(
        self,
        iou_threshold: float = 0.35,
        max_missed: int = 4,
        max_missed_seconds: float = 1.5,
        reverify_seconds: float = 3.0,
        unknown_retry_seconds: float = 0.75,
        bbox_smoothing: float = 0.65,
        scale_jump_ratio: float = 1.75,
    ):
        self.iou_threshold = float(iou_threshold)
        self.max_missed = max(0, int(max_missed))
        self.max_missed_seconds = max(0.2, float(max_missed_seconds))
        self.reverify_seconds = max(0.0, float(reverify_seconds))
        self.unknown_retry_seconds = max(0.0, float(unknown_retry_seconds))
        self.bbox_smoothing = min(1.0, max(0.1, float(bbox_smoothing)))
        self.scale_jump_ratio = max(1.1, float(scale_jump_ratio))

        self._next_track_id = 1
        self._tracks: List[TrackedFace] = []

    def reset(self) -> None:
        """Clear all active tracks."""
        self._tracks.clear()

    @property
    def active_tracks(self) -> List[TrackedFace]:
        return list(self._tracks)

    def update(
        self,
        detections: Sequence[Tuple[np.ndarray, float]],
        now: Optional[float] = None,
    ) -> List[TrackAssociation]:
        """
        Associate incoming detections with active tracks.

        Args:
            detections: Sequence of (bbox_xyxy, det_score) in frame coordinates.
            now: Optional monotonic timestamp in seconds.

        Returns:
            List of TrackAssociation for currently visible detections, in
            detection order, indicating whether each needs ArcFace inference.
        """
        timestamp = time.monotonic() if now is None else float(now)

        if not detections:
            self._age_unmatched_tracks(set(), timestamp)
            return []

        det_boxes = [np.asarray(bbox, dtype=np.float32) for bbox, _ in detections]
        det_scores = [float(score) for _, score in detections]

        # Build candidate (iou, track_idx, det_idx) pairs sorted by descending IoU.
        candidates: List[Tuple[float, int, int]] = []
        for t_idx, track in enumerate(self._tracks):
            pred_box = track.predicted_bbox()
            for d_idx, d_box in enumerate(det_boxes):
                iou = max(
                    compute_iou(pred_box, d_box),
                    compute_iou(track.raw_bbox, d_box),
                )
                if iou >= self.iou_threshold:
                    candidates.append((iou, t_idx, d_idx))

        candidates.sort(key=lambda item: item[0], reverse=True)

        matched_tracks = set()
        matched_dets = set()
        det_to_track: dict[int, TrackedFace] = {}

        for _, t_idx, d_idx in candidates:
            if t_idx in matched_tracks or d_idx in matched_dets:
                continue
            matched_tracks.add(t_idx)
            matched_dets.add(d_idx)
            track = self._tracks[t_idx]
            self._update_matched_track(track, det_boxes[d_idx], det_scores[d_idx], timestamp)
            det_to_track[d_idx] = track

        # Expire or age unmatched tracks
        self._age_unmatched_tracks(matched_tracks, timestamp)

        # Spawn new tracks for unmatched detections
        for d_idx, (d_box, d_score) in enumerate(zip(det_boxes, det_scores)):
            if d_idx in matched_dets:
                continue
            track = TrackedFace(
                track_id=self._next_track_id,
                bbox=d_box.copy(),
                raw_bbox=d_box.copy(),
                det_score=d_score,
                last_seen_at=timestamp,
                force_reverify=True,
            )
            self._next_track_id += 1
            self._tracks.append(track)
            det_to_track[d_idx] = track

        associations: List[TrackAssociation] = []
        for d_idx in range(len(detections)):
            track = det_to_track[d_idx]
            associations.append(
                TrackAssociation(
                    track=track,
                    detection_index=d_idx,
                    needs_embedding=self.needs_embedding(track, timestamp),
                )
            )
        return associations

    def needs_embedding(self, track: TrackedFace, now: Optional[float] = None) -> bool:
        """Decide whether a track requires fresh ArcFace embedding extraction."""
        timestamp = time.monotonic() if now is None else float(now)

        if track.force_reverify or track.last_recognized_at <= 0.0:
            return True

        # Trigger re-verification if face size changed dramatically (e.g. different person / zoom)
        if track.embedding_area_ref > 0.0:
            current_area = _bbox_area(track.raw_bbox)
            if current_area > 0.0:
                ratio = current_area / track.embedding_area_ref
                if ratio >= self.scale_jump_ratio or ratio <= (1.0 / self.scale_jump_ratio):
                    return True

        if track.employee_id is not None:
            return (timestamp - track.last_verified_at) >= self.reverify_seconds

        return (timestamp - track.last_recognized_at) >= self.unknown_retry_seconds

    def apply_recognition(
        self,
        track: TrackedFace,
        employee_id: Optional[int],
        name: str,
        similarity: float,
        now: Optional[float] = None,
    ) -> None:
        """Update track identity after running ArcFace + FAISS search."""
        timestamp = time.monotonic() if now is None else float(now)
        track.last_recognized_at = timestamp
        track.embedding_area_ref = _bbox_area(track.raw_bbox)
        track.force_reverify = False

        if employee_id is not None:
            track.employee_id = employee_id
            track.name = name
            track.similarity = float(similarity)
            track.last_verified_at = timestamp
        else:
            track.employee_id = None
            track.name = "Unknown"
            track.similarity = 0.0

    def _update_matched_track(
        self,
        track: TrackedFace,
        det_box: np.ndarray,
        det_score: float,
        timestamp: float,
    ) -> None:
        prev_bbox = track.bbox.copy()
        alpha = self.bbox_smoothing
        track.bbox = (alpha * det_box + (1.0 - alpha) * track.bbox).astype(np.float32)
        track.raw_bbox = det_box.copy()
        track.velocity = (0.5 * (det_box - prev_bbox) + 0.5 * track.velocity).astype(
            np.float32
        )
        # Re-verify identity if the track returned after a multi-cycle gap
        if track.missed >= 2:
            track.force_reverify = True
        track.det_score = det_score
        track.missed = 0
        track.hits += 1
        track.last_seen_at = timestamp

    def _age_unmatched_tracks(self, matched_indices: set[int], timestamp: float) -> None:
        kept: List[TrackedFace] = []
        for idx, track in enumerate(self._tracks):
            if idx in matched_indices:
                kept.append(track)
                continue
            track.missed += 1
            track.velocity = (track.velocity * 0.5).astype(np.float32)
            age = timestamp - track.last_seen_at
            if track.missed <= self.max_missed and age <= self.max_missed_seconds:
                kept.append(track)
        self._tracks = kept
