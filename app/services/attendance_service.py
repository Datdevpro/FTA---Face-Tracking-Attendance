"""Attendance business logic service."""

import json
import logging
import threading
import time as time_module
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Dict, Optional, Tuple

from sqlalchemy.orm import Session

from app.config import settings
from app.models.attendance import AttendanceRecord
from app.models.employee import Employee

logger = logging.getLogger(__name__)


class AttendanceService:
    """Manage daily check-in and deferred end-of-day check-out."""

    def __init__(self, pending_state_path: Optional[str] = None):
        self.pending_state_path = Path(
            pending_state_path or settings.ATTENDANCE_PENDING_STATE_PATH
        )
        self._state_lock = threading.RLock()
        self._pending_checkouts: Dict[str, Dict] = {}
        self._daily_status_cache: Dict[Tuple[str, int], Dict] = {}
        self._last_saved_recognized_at: Dict[str, datetime] = {}
        self._pending_dirty: bool = False
        self._load_pending_state()

    def can_skip_db_check(
        self, employee_id: int, recognized_at: Optional[datetime] = None
    ) -> bool:
        """
        Fast-path check to skip redundant DB queries when an employee's
        attendance for today is already known not to trigger any event.
        """
        ttl = settings.ATTENDANCE_CACHE_TTL_SECONDS
        if ttl <= 0:
            return False

        now = recognized_at or datetime.now()
        key = (now.date().isoformat(), employee_id)
        with self._state_lock:
            entry = self._daily_status_cache.get(key)
        if not entry:
            return False

        if (time_module.monotonic() - entry["cached_at"]) >= ttl:
            return False

        if entry["finalized"]:
            return True

        return not self._is_checkout_window(now)

    def invalidate_cache(
        self,
        employee_id: Optional[int] = None,
        attendance_date: Optional[date] = None,
    ) -> None:
        """Clear cached daily attendance status (e.g., after manual edit)."""
        with self._state_lock:
            if employee_id is None and attendance_date is None:
                self._daily_status_cache.clear()
                return
            target_date = attendance_date.isoformat() if attendance_date else None
            stale_keys = [
                key
                for key in self._daily_status_cache
                if (employee_id is None or key[1] == employee_id)
                and (target_date is None or key[0] == target_date)
            ]
            for key in stale_keys:
                self._daily_status_cache.pop(key, None)

    def _cache_daily_status(
        self, employee_id: int, attendance_date: date, finalized: bool
    ) -> None:
        date_str = attendance_date.isoformat()
        with self._state_lock:
            # Prune previous-day entries occasionally to keep cache bounded
            if len(self._daily_status_cache) > 512:
                self._daily_status_cache = {
                    k: v
                    for k, v in self._daily_status_cache.items()
                    if k[0] == date_str
                }
            self._daily_status_cache[(date_str, employee_id)] = {
                "finalized": finalized,
                "cached_at": time_module.monotonic(),
            }

    def process_recognition(
        self,
        db: Session,
        employee_id: int,
        confidence: float,
        snapshot_path: Optional[str] = None,
        recognized_at: Optional[datetime] = None,
    ) -> Optional[Dict]:
        """Process one valid live-face recognition event."""
        now = recognized_at or datetime.now()
        employee = db.query(Employee).filter(Employee.id == employee_id).first()
        if not employee or not employee.is_active:
            return None

        record = (
            db.query(AttendanceRecord)
            .filter(
                AttendanceRecord.employee_id == employee_id,
                AttendanceRecord.attendance_date == now.date(),
            )
            .first()
        )

        if record is None:
            record = AttendanceRecord(
                employee_id=employee_id,
                attendance_date=now.date(),
                check_in_time=now,
                check_in_image=snapshot_path,
                check_in_confidence=confidence,
                status=self._determine_status(now),
                source="CAMERA_AUTO",
            )
            db.add(record)
            db.commit()
            db.refresh(record)
            self._cache_daily_status(employee_id, now.date(), finalized=False)
            result = self._build_result("CHECK_IN", employee, record, now, confidence)
            self._log_event(result)
            return result

        # Existing records are ignored during the workday. A finalized checkout,
        # including one entered manually, must never be overwritten by camera events.
        if record.check_out_time is not None:
            self._cache_daily_status(employee_id, now.date(), finalized=True)
            return None

        self._cache_daily_status(employee_id, now.date(), finalized=False)
        if not self._is_checkout_window(now):
            return None

        self._set_pending_checkout(
            employee_id=employee_id,
            attendance_date=now.date(),
            recognized_at=now,
            confidence=confidence,
            snapshot_path=snapshot_path,
        )
        result = self._build_result(
            "CHECK_OUT_PENDING", employee, record, now, confidence
        )
        self._log_event(result)
        return result

    def get_pending_checkout(
        self, employee_id: int, attendance_date: date
    ) -> Optional[Dict]:
        """Return a copy of the temporary checkout shown by the UI."""
        key = self._pending_key(employee_id, attendance_date)
        with self._state_lock:
            candidate = self._pending_checkouts.get(key)
            return dict(candidate) if candidate else None

    def clear_pending_checkout(self, employee_id: int, attendance_date: date) -> None:
        key = self._pending_key(employee_id, attendance_date)
        with self._state_lock:
            removed = self._pending_checkouts.pop(key, None) is not None
            self._last_saved_recognized_at.pop(key, None)
            if removed or self._pending_dirty:
                self._save_pending_state()
                self._pending_dirty = False

    def flush_pending_state(self) -> None:
        """Persist any throttled pending checkout updates to disk."""
        with self._state_lock:
            if self._pending_dirty:
                self._save_pending_state()
                self._pending_dirty = False

    def finalize_pending_checkouts(
        self, db: Session, before_date: Optional[date] = None
    ) -> int:
        """Persist candidates from completed days and remove their temporary state."""
        cutoff = before_date or date.today()
        with self._state_lock:
            candidates = [
                (key, dict(value))
                for key, value in self._pending_checkouts.items()
                if date.fromisoformat(value["attendance_date"]) < cutoff
            ]

        if not candidates:
            return 0

        finalized_keys = []
        finalized_count = 0
        try:
            for key, candidate in candidates:
                attendance_date = date.fromisoformat(candidate["attendance_date"])
                record = (
                    db.query(AttendanceRecord)
                    .filter(
                        AttendanceRecord.employee_id == candidate["employee_id"],
                        AttendanceRecord.attendance_date == attendance_date,
                    )
                    .first()
                )
                if record and record.check_out_time is None:
                    record.check_out_time = datetime.fromisoformat(
                        candidate["recognized_at"]
                    )
                    record.check_out_confidence = candidate["confidence"]
                    record.check_out_image = candidate.get("snapshot_path")
                    finalized_count += 1
                finalized_keys.append(key)

            db.commit()
        except Exception:
            db.rollback()
            logger.exception("Failed to finalize pending attendance checkouts")
            raise

        with self._state_lock:
            for key in finalized_keys:
                self._pending_checkouts.pop(key, None)
                self._last_saved_recognized_at.pop(key, None)
            self._save_pending_state()
            self._pending_dirty = False

        if finalized_count:
            logger.info("Finalized %d pending attendance checkouts", finalized_count)
        return finalized_count

    def _is_checkout_window(self, current: datetime) -> bool:
        end_parts = settings.WORK_END_TIME.split(":")
        end_time = time(int(end_parts[0]), int(end_parts[1]))
        end_at = datetime.combine(current.date(), end_time)
        start_at = end_at - timedelta(
            minutes=settings.CHECK_OUT_WINDOW_MINUTES
        )
        return start_at <= current <= end_at

    def _determine_status(self, check_in_time: datetime) -> str:
        try:
            start_parts = settings.WORK_START_TIME.split(":")
            work_start = time(int(start_parts[0]), int(start_parts[1]))
            deadline = datetime.combine(
                check_in_time.date(), work_start
            ) + timedelta(minutes=settings.LATE_THRESHOLD_MINUTES)
            return "LATE" if check_in_time > deadline else "PRESENT"
        except (TypeError, ValueError):
            logger.exception("Invalid work schedule configuration")
            return "PRESENT"

    def _set_pending_checkout(
        self,
        employee_id: int,
        attendance_date: date,
        recognized_at: datetime,
        confidence: float,
        snapshot_path: Optional[str],
    ) -> None:
        candidate = {
            "employee_id": employee_id,
            "attendance_date": attendance_date.isoformat(),
            "recognized_at": recognized_at.isoformat(),
            "confidence": float(confidence),
            "snapshot_path": snapshot_path,
        }
        key = self._pending_key(employee_id, attendance_date)
        write_interval = settings.ATTENDANCE_PENDING_WRITE_INTERVAL_SECONDS
        with self._state_lock:
            self._pending_checkouts[key] = candidate
            last_saved = self._last_saved_recognized_at.get(key)
            should_persist = (
                write_interval <= 0
                or last_saved is None
                or abs((recognized_at - last_saved).total_seconds()) >= write_interval
            )
            if should_persist:
                self._save_pending_state()
                self._last_saved_recognized_at[key] = recognized_at
                self._pending_dirty = False
            else:
                self._pending_dirty = True

    def _load_pending_state(self) -> None:
        if not self.pending_state_path.is_file():
            return
        try:
            data = json.loads(self.pending_state_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("pending checkout state must be an object")
            self._pending_checkouts = data
        except (OSError, ValueError, json.JSONDecodeError):
            logger.exception(
                "Unable to load pending checkout state: %s",
                self.pending_state_path,
            )
            self._pending_checkouts = {}

    def _save_pending_state(self) -> None:
        self.pending_state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = self.pending_state_path.with_suffix(
            self.pending_state_path.suffix + ".tmp"
        )
        temporary_path.write_text(
            json.dumps(self._pending_checkouts, ensure_ascii=True, indent=2),
            encoding="utf-8",
        )
        temporary_path.replace(self.pending_state_path)

    @staticmethod
    def _pending_key(employee_id: int, attendance_date: date) -> str:
        return f"{attendance_date.isoformat()}:{employee_id}"

    @staticmethod
    def _build_result(
        action: str,
        employee: Employee,
        record: AttendanceRecord,
        event_time: datetime,
        confidence: float,
    ) -> Dict:
        return {
            "action": action,
            "employee_id": employee.id,
            "employee_code": employee.employee_code,
            "employee_name": employee.full_name,
            "time": event_time.isoformat(),
            "confidence": confidence,
            "status": record.status,
            "record_id": record.id,
            "pending": action == "CHECK_OUT_PENDING",
        }

    @staticmethod
    def _log_event(result: Dict) -> None:
        logger.info(
            "Attendance %s: %s (%s) at %s [confidence: %.2f]",
            result["action"],
            result["employee_name"],
            result["employee_code"],
            datetime.fromisoformat(result["time"]).strftime("%H:%M:%S"),
            result["confidence"],
        )

    def get_today_stats(self, db: Session) -> Dict:
        today = date.today()
        total_active = db.query(Employee).filter(Employee.is_active == True).count()
        today_records = (
            db.query(AttendanceRecord)
            .filter(AttendanceRecord.attendance_date == today)
            .all()
        )
        checked_in = len(today_records)
        late = sum(1 for record in today_records if record.status == "LATE")
        on_time = sum(1 for record in today_records if record.status == "PRESENT")
        return {
            "total_employees": total_active,
            "checked_in": checked_in,
            "late": late,
            "on_time": on_time,
            "absent": total_active - checked_in,
            "date": today.isoformat(),
        }

    def clear_cooldown(self, employee_id: Optional[int] = None):
        """Backward-compatible no-op; attendance no longer uses a RAM cooldown."""
        return None
