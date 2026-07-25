from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import ClassifierConfig


class ClassifierBudgetExceeded(RuntimeError):
    """A classifier call group could not be reserved within its budget."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ClassifierBudgetStore:
    """Classifier attempt/error counters.

    Standalone bots retain their local JSON counter. Fleet-generated bots set
    ``classifier.budget_db_path`` and share a WAL SQLite counter, so the
    check-and-reserve operation is atomic across every market process.
    """

    def __init__(self, data_dir: Path, db_path: Path | None = None) -> None:
        self.path = data_dir / "classifier_budget.json"
        self.db_path = db_path
        self._lock = threading.RLock()
        if self.db_path is not None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._initialize_sqlite()

    def block_reason(self, config: ClassifierConfig) -> str | None:
        now = datetime.now(timezone.utc)
        if self.db_path is not None:
            with self._connect(read_only=True) as connection:
                return self._sqlite_block_reason(connection, config, now, attempts=1)
        with self._lock:
            return self._json_block_reason(self._read(), config, now, attempts=1)

    def reserve_attempts(self, config: ClassifierConfig, attempts: int = 1) -> str | None:
        """Atomically reserve all calls required for one classifier stage.

        Returning a reason instead of partially reserving is important for
        live two-pass agreement: one pass must never run when the second pass
        cannot also fit inside the same fleet-wide budget.
        """

        count = max(1, int(attempts))
        now = datetime.now(timezone.utc)
        if self.db_path is not None:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                reason = self._sqlite_block_reason(connection, config, now, attempts=count)
                if reason is not None:
                    return reason
                self._sqlite_increment(connection, "attempts_by_hour", self._hour_key(now), count)
                self._sqlite_increment(connection, "attempts_by_day", self._day_key(now), count)
                return None
        with self._lock:
            raw = self._read()
            reason = self._json_block_reason(raw, config, now, attempts=count)
            if reason is not None:
                return reason
            self._json_increment(raw, "attempts_by_hour", self._hour_key(now), count)
            self._json_increment(raw, "attempts_by_day", self._day_key(now), count)
            self._write(raw)
            return None

    def record_attempt(self) -> None:
        """Compatibility helper for older callers; new code reserves a stage."""

        now = datetime.now(timezone.utc)
        if self.db_path is not None:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                self._sqlite_increment(connection, "attempts_by_hour", self._hour_key(now), 1)
                self._sqlite_increment(connection, "attempts_by_day", self._day_key(now), 1)
            return
        with self._lock:
            raw = self._read()
            self._json_increment(raw, "attempts_by_hour", self._hour_key(now), 1)
            self._json_increment(raw, "attempts_by_day", self._day_key(now), 1)
            self._write(raw)

    def record_error(self) -> None:
        now = datetime.now(timezone.utc)
        if self.db_path is not None:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                self._sqlite_increment(connection, "errors_by_hour", self._hour_key(now), 1)
            return
        with self._lock:
            raw = self._read()
            self._json_increment(raw, "errors_by_hour", self._hour_key(now), 1)
            self._write(raw)

    def mark_notified_once(self, reason: str, window: str) -> bool:
        now = datetime.now(timezone.utc)
        key = self._hour_key(now) if window == "hour" else self._day_key(now)
        if self.db_path is not None:
            with self._connect() as connection:
                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO notifications(reason, window_key, notified_at)
                    VALUES(?, ?, ?)
                    """,
                    (reason, key, now.isoformat()),
                )
                return cursor.rowcount > 0
        with self._lock:
            raw = self._read()
            notified = raw.setdefault("notified", {})
            reason_notified = notified.setdefault(reason, [])
            if key in reason_notified:
                return False
            reason_notified.append(key)
            self._write(raw)
            return True

    def status(self, config: ClassifierConfig) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        hour_key = self._hour_key(now)
        day_key = self._day_key(now)
        if self.db_path is not None:
            with self._connect(read_only=True) as connection:
                attempts_hour = self._sqlite_value(connection, "attempts_by_hour", hour_key)
                attempts_day = self._sqlite_value(connection, "attempts_by_day", day_key)
                errors_hour = self._sqlite_value(connection, "errors_by_hour", hour_key)
        else:
            with self._lock:
                raw = self._read()
                attempts_hour = int(raw.get("attempts_by_hour", {}).get(hour_key, 0))
                attempts_day = int(raw.get("attempts_by_day", {}).get(day_key, 0))
                errors_hour = int(raw.get("errors_by_hour", {}).get(hour_key, 0))
        return {
            "backend": "sqlite" if self.db_path is not None else "json",
            "path": str(self.db_path or self.path),
            "hour_key": hour_key,
            "day_key": day_key,
            "attempts_this_hour": attempts_hour,
            "attempts_today": attempts_day,
            "errors_this_hour": errors_hour,
            "max_escalations_per_hour": config.max_escalations_per_hour,
            "max_escalations_per_day": config.max_escalations_per_day,
            "max_classifier_errors_per_hour": config.max_classifier_errors_per_hour,
            "remaining_this_hour": _remaining(config.max_escalations_per_hour, attempts_hour),
            "remaining_today": _remaining(config.max_escalations_per_day, attempts_day),
            "block_reason": self.block_reason(config),
        }

    def _initialize_sqlite(self) -> None:
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS counters (
                    bucket TEXT NOT NULL,
                    window_key TEXT NOT NULL,
                    value INTEGER NOT NULL,
                    PRIMARY KEY(bucket, window_key)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS notifications (
                    reason TEXT NOT NULL,
                    window_key TEXT NOT NULL,
                    notified_at TEXT NOT NULL,
                    PRIMARY KEY(reason, window_key)
                )
                """
            )

    def _connect(self, *, read_only: bool = False) -> sqlite3.Connection:
        assert self.db_path is not None
        if read_only:
            connection = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=5.0)
        else:
            connection = sqlite3.connect(self.db_path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def _sqlite_block_reason(
        self,
        connection: sqlite3.Connection,
        config: ClassifierConfig,
        now: datetime,
        *,
        attempts: int,
    ) -> str | None:
        errors = self._sqlite_value(connection, "errors_by_hour", self._hour_key(now))
        hour_attempts = self._sqlite_value(connection, "attempts_by_hour", self._hour_key(now))
        day_attempts = self._sqlite_value(connection, "attempts_by_day", self._day_key(now))
        return _reason_for_counts(config, errors, hour_attempts, day_attempts, attempts)

    @staticmethod
    def _sqlite_value(connection: sqlite3.Connection, bucket: str, key: str) -> int:
        row = connection.execute(
            "SELECT value FROM counters WHERE bucket=? AND window_key=?",
            (bucket, key),
        ).fetchone()
        return int(row["value"]) if row is not None else 0

    @staticmethod
    def _sqlite_increment(connection: sqlite3.Connection, bucket: str, key: str, amount: int) -> None:
        connection.execute(
            """
            INSERT INTO counters(bucket, window_key, value) VALUES(?, ?, ?)
            ON CONFLICT(bucket, window_key) DO UPDATE SET value=value + excluded.value
            """,
            (bucket, key, amount),
        )

    def _json_block_reason(
        self,
        raw: dict[str, Any],
        config: ClassifierConfig,
        now: datetime,
        *,
        attempts: int,
    ) -> str | None:
        errors = int(raw.get("errors_by_hour", {}).get(self._hour_key(now), 0))
        hour_attempts = int(raw.get("attempts_by_hour", {}).get(self._hour_key(now), 0))
        day_attempts = int(raw.get("attempts_by_day", {}).get(self._day_key(now), 0))
        return _reason_for_counts(config, errors, hour_attempts, day_attempts, attempts)

    @staticmethod
    def _json_increment(raw: dict[str, Any], bucket: str, key: str, amount: int) -> None:
        values = raw.setdefault(bucket, {})
        values[key] = int(values.get(key, 0)) + amount

    def _read(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}

    def _write(self, raw: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(raw, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")

    @staticmethod
    def _hour_key(now: datetime) -> str:
        return now.strftime("%Y%m%d%H")

    @staticmethod
    def _day_key(now: datetime) -> str:
        return now.strftime("%Y%m%d")


def _reason_for_counts(
    config: ClassifierConfig,
    errors: int,
    hour_attempts: int,
    day_attempts: int,
    requested_attempts: int,
) -> str | None:
    if config.max_classifier_errors_per_hour > 0 and errors >= config.max_classifier_errors_per_hour:
        return "classifier_error_cap_exceeded"
    if (
        config.max_escalations_per_hour > 0
        and hour_attempts + requested_attempts > config.max_escalations_per_hour
    ):
        return "classifier_budget_exhausted_hourly"
    if (
        config.max_escalations_per_day > 0
        and day_attempts + requested_attempts > config.max_escalations_per_day
    ):
        return "classifier_budget_exhausted_daily"
    return None


def _remaining(limit: int, used: int) -> int | None:
    return max(0, limit - used) if limit > 0 else None


__all__ = [
    "ClassifierBudgetExceeded",
    "ClassifierBudgetStore",
]
