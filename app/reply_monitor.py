from __future__ import annotations

from pathlib import Path
import threading
from typing import Any, Callable

from .config import reply_monitor_interval_seconds
from .db import Database


class BackgroundReplyMonitor:
    """Production-only background monitor with thread-owned SQLite state.

    The Web app owns its request-thread Database.  This worker deliberately
    opens a separate Database connection inside the thread that runs a poll,
    then closes it before sleeping.  TEST reply sync remains a foreground,
    explicit route and never depends on this worker.
    """

    def __init__(self, database_path: str | Path, engine_factory: Callable[[Database], Any], *, interval_seconds: int | None = None):
        if engine_factory is None:
            raise TypeError("BackgroundReplyMonitor requires a database path and worker-owned engine factory.")
        self.database_path = str(database_path)
        self.engine_factory = engine_factory
        self.interval_seconds = interval_seconds or reply_monitor_interval_seconds()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_run: dict[str, Any] = {}

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="outreach-reply-monitor", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)

    def run_once(self) -> dict[str, Any]:
        """Run one production-only poll using a connection owned by this call."""
        db = Database(self.database_path)
        try:
            engine = self.engine_factory(db)
            return self._run_once_with_engine(engine, db=db)
        finally:
            db.close()

    def _run_once_with_engine(self, engine: Any, *, db: Database | None = None) -> dict[str, Any]:
        database = db or engine.db
        # Production monitoring is never an implicit enablement path. A
        # disabled pilot performs no IMAP or tracking poll in this worker.
        if not engine.production_pilot_enabled():
            result = {"campaigns": 0, "matched": 0, "errors": [], "skipped": "PRODUCTION_PILOT_DISABLED"}
            self.last_run = result
            return result
        campaigns = database.fetchall(
            "SELECT id FROM campaigns WHERE production_approved_at IS NOT NULL AND production_paused_at IS NULL"
        )
        result: dict[str, Any] = {"campaigns": 0, "matched": 0, "errors": []}
        for row in campaigns:
            try:
                result["matched"] += int(engine.monitor_production_inbox(str(row["id"])).get("matched", 0))
                result["campaigns"] += 1
            except Exception as exc:  # monitoring errors must not kill the worker
                result["errors"].append({"campaign_id": row["id"], "error": type(exc).__name__})
        try:
            result["tracking_sync"] = engine.sync_tracking_gateway()
        except Exception as exc:
            result["errors"].append({"tracking": type(exc).__name__})
        self.last_run = result
        return result

    def _run(self) -> None:
        # Run once immediately so an explicitly enabled Production Pilot can
        # catch up after sleep. The worker's Database is created in this thread.
        while not self._stop.is_set():
            self.run_once()
            self._stop.wait(self.interval_seconds)
