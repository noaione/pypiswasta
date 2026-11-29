"""Download metrics: coalesced in-memory counters persisted to SQLite.

A download must not wait for the database writer lock. Publishing, deletion and
garbage collection all hold it, and a busy index would otherwise serialize every
file download behind them. Hits therefore accumulate per ``(package_id,
filename)`` in memory and a small background thread merges them into
``download_counts`` every few seconds.

Reads through :meth:`DownloadCounter.snapshot` merge the persisted rows with the
not-yet-flushed hits. A flush in progress can be missed by a concurrent read,
so a count may briefly appear one flush interval behind; it is never counted
twice. Buffered hits are lost only if the process exits without a clean
shutdown, which also drops the in-flight artifact writes that would accompany
them.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .db import Database

DEFAULT_FLUSH_INTERVAL_SECONDS = 5.0

_logger = logging.getLogger(__name__)


class DownloadCounter:
    """Thread-safe buffer of download hits for one application instance."""

    def __init__(self, *, enabled: bool = True, flush_interval: float = DEFAULT_FLUSH_INTERVAL_SECONDS) -> None:
        self.enabled = enabled
        self.flush_interval = flush_interval
        self._lock = threading.Lock()
        self._pending: dict[tuple[int, str], int] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def record(self, package_id: int, filename: str) -> None:
        """Count one served download; a no-op when collection is disabled."""
        if not self.enabled:
            return
        key = (package_id, filename)
        with self._lock:
            self._pending[key] = self._pending.get(key, 0) + 1

    def snapshot(self, database: Database, package_id: int) -> dict[str, int]:
        """Persisted plus buffered counts for one project, keyed by filename."""
        counts = database.download_counts(package_id)
        with self._lock:
            buffered = [(filename, count) for (pid, filename), count in self._pending.items() if pid == package_id]
        for filename, count in buffered:
            counts[filename] = counts.get(filename, 0) + count
        return counts

    def flush(self, database: Database) -> int:
        """Write every buffered hit in one transaction; return the hit count."""
        with self._lock:
            batch = self._pending
            self._pending = {}
        if not batch:
            return 0

        persisted = 0
        try:
            with database.write() as conn:
                for (package_id, filename), count in batch.items():
                    try:
                        database.add_download_count(conn, package_id, filename, count)
                    except sqlite3.IntegrityError:
                        # The project was deleted while these hits were buffered.
                        continue
                    persisted += count
        except BaseException:
            # The transaction rolled back; restore the hits so a later flush
            # (or shutdown) retries them instead of silently dropping them.
            with self._lock:
                for key, count in batch.items():
                    self._pending[key] = self._pending.get(key, 0) + count
            raise
        return persisted

    def start(self, database: Database) -> None:
        """Start the periodic flusher, unless collection is disabled."""
        if not self.enabled or self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            args=(database,),
            name="pypiswasta-download-counts",
            daemon=True,
        )
        self._thread.start()

    def stop(self, database: Database) -> None:
        """Stop the flusher and persist whatever is still buffered."""
        thread = self._thread
        if thread is not None:
            self._stop.set()
            thread.join()
            self._thread = None
        try:
            self.flush(database)
        except Exception:
            _logger.exception("could not persist buffered download counts")

    def _run(self, database: Database) -> None:
        try:
            while not self._stop.wait(self.flush_interval):
                try:
                    self.flush(database)
                except Exception:
                    # Counts are restored by flush(); retry on the next tick.
                    _logger.exception("could not persist buffered download counts")
        finally:
            # This thread owns the connection it created for its own writes.
            database.close()
