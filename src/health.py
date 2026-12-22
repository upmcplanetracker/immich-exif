"""Container health: is the sync loop alive and getting somewhere?

The service writes a small status file; ``python -m src.health`` (the image's
HEALTHCHECK) reads it and exits 0 or 1. Times are monotonic, which on Linux is
one clock for every process on the host, so NTP corrections don't matter.
"""
import json
import logging
import os
import sys
import time
from typing import Any, Dict, Tuple

DEFAULT_HEALTH_FILE = "/tmp/immich-exif-health.json"
# A running cycle must finish an asset at least this often. One asset can take
# two ExifTool commands of up to an hour each (EXIFTOOL_IDLE_TIMEOUT_SECONDS).
MAX_ASSET_SECONDS = 2.5 * 3600
# How late the next cycle may start.
WAIT_GRACE_SECONDS = 600
# This many cycles in a row in which an account could not be synced at all.
MAX_FAILED_CYCLES = 3
# Progress is written at most this often.
WRITE_EVERY_SECONDS = 30.0

logger = logging.getLogger(__name__)


def health_file() -> str:
    return os.environ.get("HEALTH_FILE") or DEFAULT_HEALTH_FILE


class Health:
    """Writes the status file. Never raises: health must not stop a sync."""

    def __init__(self, path: str):
        self._path = path
        self._failed_cycles = 0
        self._last_write = float("-inf")
        self._warned = False

    def progress(self) -> None:
        """Note that the current cycle is moving."""
        if time.monotonic() - self._last_write >= WRITE_EVERY_SECONDS:
            self._write("running", MAX_ASSET_SECONDS)

    def cycle_started(self) -> None:
        self._write("running", MAX_ASSET_SECONDS)

    def cycle_finished(self, ok: bool, next_in: float) -> None:
        """Note the result of a cycle; the next one starts in *next_in* s."""
        self._failed_cycles = 0 if ok else self._failed_cycles + 1
        self._write("waiting", next_in + WAIT_GRACE_SECONDS)

    def _write(self, state: str, valid_for: float) -> None:
        now = time.monotonic()
        self._last_write = now
        temp = self._path + ".tmp"
        try:
            with open(temp, "w", encoding="utf-8") as handle:
                json.dump({"state": state, "deadline": now + valid_for,
                           "failed_cycles": self._failed_cycles}, handle)
            os.replace(temp, self._path)
        except OSError as exc:
            if not self._warned:
                self._warned = True
                logger.warning("Cannot write health file %s (%s); the container "
                               "will be reported unhealthy", self._path, exc)


def check(path: str) -> Tuple[bool, str]:
    """Return (healthy, reason) from the status file."""
    try:
        with open(path, encoding="utf-8") as handle:
            status: Dict[str, Any] = json.load(handle)
        state, deadline = status["state"], float(status["deadline"])
        failed = int(status["failed_cycles"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return False, f"no usable status in {path}: {exc}"
    overdue = time.monotonic() - deadline
    if overdue > 0:
        return False, f"{state}, but overdue by {overdue:.0f}s"
    if failed >= MAX_FAILED_CYCLES:
        return False, f"the last {failed} cycles could not sync every account"
    return True, state


def main() -> int:
    healthy, reason = check(health_file())
    print(("healthy: " if healthy else "unhealthy: ") + reason)
    return 0 if healthy else 1


if __name__ == "__main__":
    sys.exit(main())
