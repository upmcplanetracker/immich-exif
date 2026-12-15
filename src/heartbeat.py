"""Log a "still active" line when nothing else has been logged for a while."""
import logging
import threading
import time
from datetime import datetime
from typing import Callable, Optional

HEARTBEAT_SECONDS = 3600.0

logger = logging.getLogger(__name__)


def format_time(timestamp: float) -> str:
    """Return *timestamp* as local date, time and zone name."""
    return datetime.fromtimestamp(timestamp).astimezone().strftime(
        "%Y-%m-%d %H:%M:%S %Z")


def format_remaining(seconds: float) -> str:
    """Return a duration as "5h 0m", or "12m" below an hour (rounded up)."""
    minutes = -int(-max(seconds, 0) // 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m" if hours else f"{minutes}m"


class Heartbeat(logging.Handler):
    """Root-logger handler plus a timer thread.

    Every record that passes through restarts the quiet period. The
    heartbeat is logged at INFO, so LOG_LEVEL=WARNING or higher hides it.
    """

    def __init__(self, interval: float = HEARTBEAT_SECONDS,
                 clock: Callable[[], float] = time.time,
                 monotonic: Callable[[], float] = time.monotonic):
        super().__init__()
        self._interval = interval
        self._clock = clock
        self._monotonic = monotonic
        self._last_record = monotonic()
        self._cycle = 0
        self._next_run: Optional[float] = None
        self._stopped = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="heartbeat", daemon=True)

    def emit(self, record: logging.LogRecord) -> None:
        self._last_record = self._monotonic()

    def running(self, cycle: int) -> None:
        """Note that sync cycle number *cycle* is in progress."""
        self._cycle, self._next_run = cycle, None

    def waiting(self, next_run: float) -> None:
        """Note that the next cycle starts at epoch time *next_run*."""
        self._next_run = next_run

    def message(self) -> str:
        now = self._clock()
        text = f"Still active at {format_time(now)}"
        next_run = self._next_run
        if next_run is None:
            return f"{text}; sync cycle #{self._cycle} is running"
        return (f"{text}; next run at {format_time(next_run)} "
                f"(in {format_remaining(next_run - now)})")

    def check(self) -> float:
        """Log if the quiet period is over; return seconds until the next one."""
        remaining = self._interval - (self._monotonic() - self._last_record)
        if remaining > 0:
            return remaining
        # Reset here too: a filtered-out INFO record never reaches emit().
        self._last_record = self._monotonic()
        logger.info(self.message())
        return self._interval

    def start(self) -> None:
        logging.getLogger().addHandler(self)
        self._thread.start()

    def stop(self) -> None:
        self._stopped.set()
        if self._thread.is_alive():
            self._thread.join(timeout=5)
        logging.getLogger().removeHandler(self)

    def _run(self) -> None:
        delay = self._interval
        while not self._stopped.wait(delay):
            delay = self.check()
