import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone, tzinfo
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests

from .exif_writer import ExifWriter, recover_interrupted_write
from .face_fetcher import fetch_asset_faces
from .immich_client import (
    ImmichApiClient,
    ImmichAuthError,
    ImmichResponseError,
    ImmichServerError,
    SyncInterrupted,
    enumerate_all,
    is_immich_not_found,
)
from .state_manager import FILE_KEY, NOT_FOUND_KEY, UNWRITTEN_KEY, StateManager


logger = logging.getLogger(__name__)

# The next run searches for assets updated after (watermark - overlap).
# Covers Immich setting updatedAt from a database transaction that commits
# after our search started, and the 1 s resolution of the HTTP Date header.
WATERMARK_OVERLAP = timedelta(minutes=2)
# Warn when the container clock and the Immich server disagree by more.
CLOCK_SKEW_WARNING = timedelta(seconds=60)
# Save progress at least this often (and every PERIODIC_SAVE_EVERY assets)
# so a killed container redoes little work.
PERIODIC_SAVE_SECONDS = 30.0
PERIODIC_SAVE_EVERY = 50
# After this many API failures in a row, check whether the server still
# answers. Each failure costs several retries, so working through a large
# library with Immich down would take days.
MAX_CONSECUTIVE_API_FAILURES = 5
# Likewise for face lookups (Immich down, or no face.read permission): stop
# asking for the rest of the run.
MAX_CONSECUTIVE_FACE_FAILURES = 5

# Leave a file alone for this long after its last change. Something may still
# be copying it into an External Library: ExifTool would replace it with a
# tagged copy of the part that has arrived, and the rest would be lost.
SETTLE_SECONDS = 60.0

# Fixed-offset zone names as Immich stores them in exifInfo.timeZone,
# e.g. "UTC+7", "UTC-5", "UTC+5:30", "UTC+05:30" (also "GMT+…" or a bare
# "+07:00"). IANA names such as "Asia/Bangkok" are handled separately.
_FIXED_OFFSET_RE = re.compile(
    r"^(?:UTC|GMT)?\s*([+-])(\d{1,2})(?::?(\d{2}))?$", re.IGNORECASE
)


def _parse_iso(value: Any) -> Optional[datetime]:
    """Parse an Immich ISO 8601 timestamp; return None if it isn't one."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None


def _parse_time_zone(name: str) -> Optional[tzinfo]:
    """Turn an Immich exifInfo.timeZone value into a tzinfo.

    Accepts "UTC"/"GMT", fixed offsets ("UTC+7", "UTC-03:30", "+07:00") and
    IANA names ("Asia/Bangkok"). Returns None when the name is not
    recognised or the IANA database is unavailable.
    """
    name = name.strip()
    if name.upper() in ("UTC", "GMT", "Z"):
        return timezone.utc
    match = _FIXED_OFFSET_RE.match(name)
    if match:
        sign, hours, minutes = match.groups()
        delta = timedelta(hours=int(hours), minutes=int(minutes or 0))
        if delta >= timedelta(hours=24):
            return None
        return timezone(-delta if sign == "-" else delta)
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def _localize_date_time(
    date_time_original: Any, time_zone: Any, local_date_time: Any = None
) -> str:
    """Return the capture time as local wall clock, for writing to EXIF.

    Immich's API returns exifInfo.dateTimeOriginal in UTC, with the
    original zone kept separately in exifInfo.timeZone. Writing the UTC
    value as-is shifts the photo's wall clock and claims a +00:00 offset
    (issue #12). This converts the instant back to the asset's own zone:

    * timeZone known  -> "2025-02-18T10:22:20+07:00" (local time + offset)
    * timeZone set but not resolvable -> offset taken from Immich's
      localDateTime (which Immich computed with that zone)
    * no timeZone -> naive "2025-02-18T03:22:20". Immich stores such files'
      wall clock as if it were UTC, so this is the original wall clock and
      no offset is invented.

    Values that do not parse are returned unchanged so the writer's own
    validation (and warning) still applies.
    """
    if not date_time_original:
        return ""
    instant = _parse_iso(date_time_original)
    if instant is None:
        return str(date_time_original)
    if instant.tzinfo is None:
        # Immich always sends UTC; treat a naive value the same way.
        instant = instant.replace(tzinfo=timezone.utc)

    tz_name = str(time_zone).strip() if time_zone else ""
    if not tz_name:
        return instant.astimezone(timezone.utc).replace(tzinfo=None).isoformat()

    tz = _parse_time_zone(tz_name)
    if tz is None:
        local = _parse_iso(local_date_time)
        if local is not None:
            # localDateTime is the local wall clock serialised with a "Z";
            # the difference to the UTC instant is the zone's offset.
            offset = local.replace(tzinfo=None) - instant.astimezone(
                timezone.utc
            ).replace(tzinfo=None)
            if abs(offset) < timedelta(hours=24):
                tz = timezone(offset)
    if tz is None:
        logger.warning(
            "Unrecognised time zone %r; writing capture date as UTC", tz_name
        )
        tz = timezone.utc

    try:
        return instant.astimezone(tz).isoformat()
    except OverflowError:
        # Year 1 or 9999 pushed out of range by the offset.
        return instant.isoformat()


def _file_signature(path: str) -> Optional[List[int]]:
    """Return [size, mtime_ns], which changes when a file is replaced."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return [info.st_size, info.st_mtime_ns]


class ProcessResult(Enum):
    OK = "ok"
    SKIPPED = "skipped"
    READ_ONLY_VIDEO = "read_only_video"
    SKIPPED_MISLABELED = "skipped_mislabeled"
    ASSET_NOT_FOUND = "asset_not_found"
    # Asset belongs to another Immich user (partner sharing or a shared
    # album). Each API key only writes the files its own user owns.
    SKIPPED_OTHER_OWNER = "skipped_other_owner"
    # The file Immich reports is not present here (library not mounted, NFS
    # down, mapping wrong). Retried via the pending queue, not an error.
    FILE_MISSING = "file_missing"
    # Changed moments ago, so it may still be being copied. Not an error.
    STILL_CHANGING = "still_changing"
    # Only its face names are outstanding and face lookups are failing.
    FACES_PENDING = "faces_pending"
    ERROR = "error"


# Results after which an asset no longer needs retrying.
_DONE_RESULTS = {
    ProcessResult.OK,
    ProcessResult.SKIPPED,
    ProcessResult.READ_ONLY_VIDEO,
    ProcessResult.SKIPPED_MISLABELED,
    ProcessResult.ASSET_NOT_FOUND,
    ProcessResult.SKIPPED_OTHER_OWNER,
}


def _require_owner_id(asset: Dict[str, Any]) -> Any:
    """Return asset['ownerId'], raising if Immich didn't send one.

    Treating a missing ownerId as "someone else's asset" would skip every
    asset silently if the API ever changed shape.
    """
    owner = asset.get("ownerId")
    if not owner:
        raise ImmichResponseError(
            f"Asset {asset.get('id')!r} in search results has no ownerId")
    return owner


class SyncEngine:
    def __init__(
        self,
        client: ImmichApiClient,
        exif_writer: ExifWriter,
        state_manager: StateManager,
        path_mappings: Optional[List[Tuple[str, str]]] = None,
        owner_id: Optional[str] = None,
        full_scan_interval: int = 0,
        on_progress: Optional[Callable[[], None]] = None,
        settle_seconds: float = 0,
    ):
        """
        Args:
            full_scan_interval: Seconds after which a run lists every asset
                instead of only those Immich reports as changed. 0 is never.
            on_progress: Called after each asset (for the health check).
            settle_seconds: Put off files changed less than this long ago.
            owner_id: Immich user ID of the account behind ``client``'s API
                key. If omitted, it is looked up via ``/api/users/me`` on the
                first sync. Only assets owned by this user are processed.
        """
        self.client = client
        self.owner_id: Optional[str] = owner_id
        self.full_scan_interval = full_scan_interval
        self.settle_seconds = settle_seconds
        self._on_progress = on_progress or (lambda: None)
        # Whether the last run_sync() got through its list (or was asked to
        # stop). Assets that failed one by one don't count against it.
        self.completed = False
        # Set once the owner is known and this account's state file has been
        # checked for entries belonging to other users.
        self._owner_scope_ready = False
        # Assets skipped in the current run because another user owns them.
        self._other_owner_skipped = 0
        # Failures in a row this run; see MAX_CONSECUTIVE_*.
        self._api_failures = 0
        self._face_failures = 0
        # Assets whose faces could not be fetched this run.
        self._faces_unknown: set[str] = set()
        # Asset IDs found this run by the search or the album diff (as
        # opposed to only being in the pending queue).
        self._fresh_candidates: set[str] = set()
        # Those found by the search, i.e. changed in Immich itself.
        self._updated_assets: set[str] = set()
        self.exif_writer = exif_writer
        self.state_manager = state_manager
        # Keep the persistence layer aligned with the writer even when tests
        # or callers pass an explicit dry_run constructor argument.
        self.state_manager.dry_run = self.exif_writer.dry_run
        self.path_mappings: List[Tuple[str, str]] = sorted(
            [
                (os.path.normpath(src.replace("\\", "/")), os.path.abspath(dst))
                for src, dst in (path_mappings or [])
            ],
            key=lambda pair: len(pair[0]),
            reverse=True,
        )

    # ----- Account ownership -----

    def _ensure_owner_scope(self) -> bool:
        """Resolve this account's user ID and clean its state file once.

        Immich's metadata search also returns partner assets (partner sharing
        with "Show in timeline"), and shared albums expose other users'
        assets, so every API key can see more than its own library. Each
        account must only write files its own user owns.

        State written before owner scoping may hold other users' assets;
        those entries are dropped here so they are not re-queued. If the state file records a different
        owner (for example, keys were reordered), its asset cache and sync
        watermark are cleared to force a clean full sync.

        Returns:
            True if the owner is known and the state is clean. False if the
            owner could not be determined or the cleanup failed; the caller
            must then skip this account rather than risk writing other users'
            files.
        """
        if self._owner_scope_ready:
            return True

        if self.owner_id is None:
            try:
                self.owner_id = (self.client.get_current_user() or {}).get("id")
            except Exception as exc:
                logger.error(
                    "Could not look up the Immich user for this API key (%s). "
                    "The key needs the user.read permission so immich-exif only "
                    "writes that user's own files; add it under User Settings -> "
                    "API Keys. Skipping this account.",
                    exc,
                )
                logger.debug("User lookup failure details", exc_info=True)
                return False
            if not self.owner_id:
                logger.error("Immich did not return a user ID for this API key")
                return False

        stored_owner = self.state_manager.get_owner_id()
        if stored_owner is not None and stored_owner != self.owner_id:
            logger.warning(
                "State file %s belongs to Immich user %s, not %s (were API keys "
                "reordered?). Clearing its asset cache for a full re-sync.",
                self.state_manager.state_file_path,
                stored_owner,
                self.owner_id,
            )
            self.state_manager.reset_assets()
        elif stored_owner is None:
            cached_ids = self.state_manager.get_asset_ids()
            if cached_ids:
                logger.info(
                    "Checking %d cached assets for entries owned by other users "
                    "(one-time upgrade)",
                    len(cached_ids),
                )
                foreign: set[str] = set()
                try:
                    for batch in self.client.get_all_assets_paginated(None):
                        for asset in batch:
                            asset_id = asset.get("id")
                            if (
                                asset_id in cached_ids
                                and _require_owner_id(asset) != self.owner_id
                            ):
                                foreign.add(asset_id)
                except Exception:
                    logger.exception(
                        "Asset enumeration failed during the ownership check")
                    return False
                for asset_id in foreign:
                    self.state_manager.remove_asset_metadata(asset_id)
                logger.info(
                    "Removed %d cached assets owned by other users from state",
                    len(foreign),
                )

        self.state_manager.set_owner_id(self.owner_id)
        self._owner_scope_ready = True
        return True

    def _owned_by_account(self, asset: Dict[str, Any]) -> bool:
        """Return True if ``asset`` belongs to this account's Immich user.

        With no owner configured (direct construction in tests) every asset
        counts as owned; run_sync always sets one.
        """
        return self.owner_id is None or asset.get("ownerId") == self.owner_id

    def close(self) -> None:
        """Release resources held for this account. Nothing to release now
        that Immich's database is no longer used; kept for callers."""

    def run_sync(
        self, stop_event: Optional[threading.Event] = None
    ) -> Tuple[int, int]:
        """Run one sync cycle and return (successfully processed, errors).

        Every candidate that is not finished (error, missing file, or not
        reached before a stop) goes into the state's pending queue and is
        retried next run. That lets the incremental-search watermark advance
        after every run whose asset enumeration completed, so one failing
        asset no longer makes every later run rescan everything.

        The watermark comes from the Immich server's clock (HTTP Date
        header) captured before the search, minus WATERMARK_OVERLAP, so a
        container clock that runs ahead of the server cannot skip updates.
        Dry-runs never change or save persistent sync state.
        """
        dry_run = self.exif_writer.dry_run
        run_started = time.monotonic()

        self.completed = False
        self._other_owner_skipped = 0
        self._api_failures = self._face_failures = 0
        self._faces_unknown = set()
        if not self._ensure_owner_scope():
            logger.error("Account owner unknown; skipping this sync to avoid "
                         "writing files owned by other users")
            return 0, 1

        # Prove progress can be recorded before touching any photo. Otherwise a
        # full or read-only state folder means every run rewrites them all.
        try:
            self.state_manager.save()
        except Exception:
            logger.exception("Cannot write state file %s; not syncing this account",
                             self.state_manager.database_path)
            return 0, 1

        last_sync = self._usable_watermark()
        full_scan = last_sync is None or self._full_scan_due()
        if full_scan:
            logger.info("%s: checking all assets",
                        "First sync" if last_sync is None else "Scheduled full scan")
            last_sync = "1800-01-01T00:00:00.000Z"
        else:
            logger.info("Incremental sync since %s", last_sync)

        try:
            asset_album_map = self.client.build_asset_album_map(
                owner_id=self.owner_id
            )
        except SyncInterrupted:
            logger.info("Stop requested during the album scan; nothing was changed")
            self.completed = True
            return 0, 0
        except Exception:
            logger.exception("Cannot build asset-album map; aborting this sync")
            return 0, 1

        if not asset_album_map:
            logger.debug("Asset-album map is empty")

        # Taken after the album scan and before the search: anything updated
        # later than this is found by the next run.
        next_watermark = self._capture_watermark()

        try:
            assets_to_process = self._collect_candidates(last_sync, asset_album_map)
        except SyncInterrupted:
            logger.info("Stop requested during the asset search; nothing was changed")
            self.completed = True
            return 0, 0
        except Exception:
            logger.exception("Asset enumeration failed; aborting this sync")
            return 0, 1

        # Never prune from an incremental result. It is not a complete list of
        # library assets, so doing so would discard valid cache entries.
        logger.info(
            "%s: %d candidate assets (%d from the retry queue)",
            "DRY RUN" if dry_run else "Processing",
            len(assets_to_process),
            len(set(assets_to_process) - self._fresh_candidates),
        )

        counts = {result: 0 for result in ProcessResult}
        checked = 0
        interrupted = False
        run_errors = 0  # problems with the run itself, not one asset
        last_save = time.monotonic()

        def end_early(why: str, done: int) -> None:
            """Queue every asset after the first *done* for the next run."""
            remaining = assets_to_process[done:]
            logger.info("%s; ending after %d of %d assets (%d queued for the next run)",
                        why, done, len(assets_to_process), len(remaining))
            if not dry_run:
                pending = self.state_manager.get_pending()
                for left in remaining:
                    if left not in pending:
                        self.state_manager.set_pending(left, "not_reached")

        for index, asset_id in enumerate(assets_to_process, start=1):
            if stop_event is not None and stop_event.is_set():
                interrupted = True
                end_early("Stop requested", index - 1)
                break

            try:
                result = self._process_asset(asset_id, asset_album_map)
            except SyncInterrupted:
                interrupted = True
                end_early("Stop requested", index - 1)
                break
            except Exception:
                logger.exception("Unhandled error while processing asset %s", asset_id)
                result = ProcessResult.ERROR

            checked += 1
            counts[result] += 1
            if result is ProcessResult.SKIPPED_OTHER_OWNER:
                self._other_owner_skipped += 1
            if not dry_run:
                if result in _DONE_RESULTS:
                    if asset_id in self._faces_unknown:
                        # Everything else is done; only the names are left.
                        self.state_manager.set_pending(asset_id, "faces")
                    else:
                        self.state_manager.clear_pending(asset_id)
                elif result is ProcessResult.ERROR:
                    self.state_manager.set_pending(asset_id, "error")
                elif result is ProcessResult.STILL_CHANGING:
                    self.state_manager.set_pending(asset_id, "not_reached")
                # FILE_MISSING sets its own entry (with the path), and
                # FACES_PENDING keeps the one it has.

            self._on_progress()
            if self._server_is_down():
                run_errors += 1
                end_early("Immich is not answering", index)
                break

            if not dry_run and (
                index % PERIODIC_SAVE_EVERY == 0
                or time.monotonic() - last_save >= PERIODIC_SAVE_SECONDS
            ):
                try:
                    self.state_manager.save()
                    last_save = time.monotonic()
                except Exception:
                    # Writing on would be work the next run has to repeat.
                    logger.exception("Periodic state save failed")
                    run_errors += 1
                    end_early("State can no longer be saved", index)
                    break
            if index % PERIODIC_SAVE_EVERY == 0:
                logger.info("Progress: %d/%d", index, len(assets_to_process))

        if stop_event is not None and stop_event.is_set():
            interrupted = True

        self.completed = not run_errors
        processed = counts[ProcessResult.OK]
        errors = counts[ProcessResult.ERROR] + run_errors
        duration = time.monotonic() - run_started
        logger.info(
            "SYNC RUN SUMMARY%s\n"
            "Assets checked: %d/%d candidates\n"
            "Processed successfully: %d\n"
            "Skipped (unchanged): %d\n"
            "Skipped (read-only video): %d\n"
            "Skipped (mislabeled/unwriteable): %d\n"
            "Skipped (not found / deleted): %d\n"
            "Skipped (owned by another user): %d\n"
            "File missing (retried next run): %d\n"
            "File still changing (retried next run): %d\n"
            "Face names outstanding (retried next run): %d\n"
            "Errors (retried next run): %d\n"
            "Interrupted: %s\n"
            "Duration: %.1f seconds",
            " (DRY RUN)" if dry_run else "",
            checked,
            len(assets_to_process),
            processed,
            counts[ProcessResult.SKIPPED],
            counts[ProcessResult.READ_ONLY_VIDEO],
            counts[ProcessResult.SKIPPED_MISLABELED],
            counts[ProcessResult.ASSET_NOT_FOUND],
            self._other_owner_skipped,
            counts[ProcessResult.FILE_MISSING],
            counts[ProcessResult.STILL_CHANGING],
            len(self._faces_unknown),
            errors,
            "Yes" if interrupted else "No",
            duration,
        )

        if dry_run:
            logger.info("DRY RUN: Persistent state was not changed.")
            return processed, errors

        # Enumeration completed and every unfinished asset is queued, so the
        # watermark can move even if some assets failed or the run stopped.
        self.state_manager.set_last_sync_time(next_watermark)
        if full_scan:
            self.state_manager.set_last_full_scan(next_watermark)
        pending_count = len(self.state_manager.get_pending())
        if pending_count:
            logger.info("%d assets queued for retry next run", pending_count)

        try:
            self.state_manager.save()
        except Exception:
            logger.exception("Final state save failed")
            self.completed = False

        logger.info("Sync complete: %d processed, %d errors", processed, errors)
        return processed, errors

    def _usable_watermark(self) -> Optional[str]:
        """Return the stored watermark, or None if a full scan is needed.

        A run made while the clock was wrong (a host booting with a dead RTC
        battery, before NTP) can store a time in the future. Everything
        changed until then would be skipped without a trace.
        """
        stored = self.state_manager.get_last_sync_time()
        when = _parse_iso(stored)
        if when is None:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        server_now = getattr(self.client, "last_server_time", None)
        if isinstance(server_now, datetime):
            now = max(now, server_now)
        if when > now:
            logger.warning("Last sync time %s is in the future (was a clock "
                           "wrong?); doing a full scan", stored)
            return None
        return stored

    def _full_scan_due(self) -> bool:
        """True if the periodic check of every asset is due.

        It picks up what never marks an asset as changed in Immich, such as
        naming a person, and anything an incremental search missed.
        """
        if not self.full_scan_interval:
            return False
        last = _parse_iso(self.state_manager.get_last_full_scan())
        if last is None:
            return True
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - last).total_seconds()
        # Negative: recorded while the clock was wrong.
        return age < 0 or age >= self.full_scan_interval

    def _server_is_down(self) -> bool:
        """After several API failures in a row, ask the server one plain
        question. If it answers, the assets were the problem: carry on."""
        if self._api_failures < MAX_CONSECUTIVE_API_FAILURES:
            return False
        try:
            self.client.get_current_user()
        except SyncInterrupted:
            return False  # the caller's loop handles the stop
        except Exception as exc:
            logger.error("Immich failed %d assets in a row and a test request "
                         "(%s)", self._api_failures, exc)
            return True
        self._api_failures = 0
        return False

    def _capture_watermark(self) -> str:
        """Return the next run's updatedAfter value as an ISO 8601 string.

        Uses the earlier of the Immich server's clock (Date header of its
        latest response) and the local clock, minus WATERMARK_OVERLAP.
        """
        local_now = datetime.now(timezone.utc)
        server_now = getattr(self.client, "last_server_time", None)
        base = local_now
        if isinstance(server_now, datetime):
            skew = local_now - server_now
            if abs(skew) > CLOCK_SKEW_WARNING:
                logger.warning(
                    "Container clock differs from the Immich server by %.0fs; "
                    "using the earlier of the two for the sync watermark. Check "
                    "NTP on both hosts.", skew.total_seconds())
            base = min(local_now, server_now)
        else:
            logger.debug("No server Date header seen; using the local clock "
                         "for the sync watermark")
        return (
            (base - WATERMARK_OVERLAP)
            .astimezone(timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )

    def _collect_candidates(
        self, last_sync: str, asset_album_map: Dict[str, List[str]]
    ) -> List[str]:
        """Collect updated assets, assets whose album membership changed,
        and assets queued for retry by earlier runs."""
        asset_ids: set[str] = set()

        found = enumerate_all(
            lambda: self.client.get_all_assets_paginated(last_sync))
        for asset_id, asset in found.items():
            if self.owner_id is not None:
                _require_owner_id(asset)
            if not self._owned_by_account(asset):
                # Partner asset (Immich partner sharing): not ours to write.
                self._other_owner_skipped += 1
                continue
            asset_ids.add(asset_id)

        self._updated_assets = set(asset_ids)

        # Check both current album members and cached assets. The second group
        # is important: it detects an asset removed from its last album.
        cached_ids = self.state_manager.get_asset_ids()
        for asset_id in cached_ids | set(asset_album_map):
            previous = self.state_manager.get_asset_metadata(asset_id) or {}
            if previous.get(NOT_FOUND_KEY):
                # Gone from Immich. If it returns, the search reports it.
                continue
            previous_albums = sorted(previous.get("albums") or [])
            current_albums = sorted(asset_album_map.get(asset_id, []))
            if previous_albums != current_albums:
                asset_ids.add(asset_id)

        self._fresh_candidates = set(asset_ids)
        asset_ids |= set(self.state_manager.get_pending())
        return sorted(asset_ids)

    def _process_asset(
        self, asset_id: str, asset_album_map: Dict[str, List[str]]
    ) -> ProcessResult:
        pending = self.state_manager.get_pending_entry(asset_id)
        if (
            pending is not None
            and pending.get("reason") == "file_missing"
            and pending.get("path")
            and asset_id not in self._updated_assets
            and not self._file_present(pending["path"])
        ):
            # Unchanged in Immich and its file is still absent: skip the API
            # call. (A change in Immich puts it back in the search results.
            # Album changes can wait: they are applied when the file is back.)
            logger.debug("Still missing: %s (asset %s)", pending["path"], asset_id)
            return ProcessResult.FILE_MISSING
        if (
            pending is not None
            and pending.get("reason") == "faces"
            and asset_id not in self._fresh_candidates
            and self.exif_writer.encode_faces
            and self._face_failures >= MAX_CONSECUTIVE_FACE_FAILURES
        ):
            self._faces_unknown.add(asset_id)
            return ProcessResult.FACES_PENDING

        try:
            asset = self.client.get_asset_by_id(asset_id)
        except requests.exceptions.HTTPError as exc:
            if is_immich_not_found(exc.response):
                self._api_failures = 0
                # Asset was deleted from Immich or is otherwise permanently
                # inaccessible. Record the skip so it doesn't reappear next
                # run, but do not count it as an error.
                logger.warning(
                    "Asset %s not found (HTTP %d) — skipping permanently",
                    asset_id,
                    exc.response.status_code,
                )
                # Leave a tombstone so _collect_candidates' album-membership
                # check doesn't re-queue this asset on the next run.
                if not self.exif_writer.dry_run:
                    self.state_manager.mark_not_found(asset_id)
                return ProcessResult.ASSET_NOT_FOUND
            self._api_failures += 1
            logger.exception("Fetching asset %s failed", asset_id)
            return ProcessResult.ERROR
        except SyncInterrupted:
            raise
        except (ImmichServerError, ImmichAuthError) as exc:
            self._api_failures += 1
            logger.error("Fetching asset %s failed: %s", asset_id, exc)
            return ProcessResult.ERROR
        except Exception:
            self._api_failures += 1
            logger.exception("Fetching asset %s failed", asset_id)
            return ProcessResult.ERROR
        self._api_failures = 0

        if not self._owned_by_account(asset):
            # Safety net: candidates are already filtered, but never write a
            # file owned by another user. Drop any stale state entry too.
            logger.debug(
                "Asset %s is owned by user %s, not %s; skipping",
                asset_id, asset.get("ownerId"), self.owner_id,
            )
            if not self.exif_writer.dry_run:
                self.state_manager.remove_asset_metadata(asset_id)
            return ProcessResult.SKIPPED_OTHER_OWNER

        if asset.get("isTrashed"):
            # Its albums no longer list it, which would read as "take the album
            # names out of the file". Restoring it puts it back in the search.
            logger.debug("Asset %s is in Immich's trash; skipping", asset_id)
            if not self.exif_writer.dry_run:
                self.state_manager.mark_not_found(asset_id)
            return ProcessResult.ASSET_NOT_FOUND

        if not self.exif_writer.dry_run:
            self.state_manager.clear_not_found(asset_id)
        previous = self.state_manager.get_asset_metadata(asset_id) or {}
        written = self.state_manager.get_written_metadata(asset_id)

        metadata = self._map_asset_to_metadata(asset, asset_album_map)
        # Never read "Immich doesn't know (yet)" as "delete it from the photo".
        # exifInfo is absent until Immich has read the file, and a field that
        # isn't sent at all (as opposed to null) was renamed or dropped by a
        # newer version. A capture date can be changed in Immich but not removed.
        exif = asset.get("exifInfo") or {}
        for field, holder, key in (
            ("is_favorite", asset, "isFavorite"),
            ("description", exif, "description"),
            ("latitude", exif, "latitude"),
            ("longitude", exif, "longitude"),
            ("date_time", exif, "dateTimeOriginal"),
        ):
            if key not in holder:
                metadata[field] = previous.get(field, metadata[field])
        metadata["date_time"] = metadata["date_time"] or previous.get("date_time") or ""

        if self.exif_writer.encode_faces:
            faces = self._fetch_faces(asset_id)
            if faces is None:
                # Keep what we recorded last time so a failed lookup never
                # erases names already in the file, and ask again next run.
                self._faces_unknown.add(asset_id)
                faces = previous.get("faces")
            metadata["faces"] = faces
        else:
            # Names written while ENCODE_FACES was on are still in the file.
            metadata["faces"] = previous.get("faces")

        changed = (self.state_manager.has_metadata_changed(asset_id, metadata)
                   or self._sidecar_is_gone(metadata))
        file_path = self._get_file_path(metadata["original_path"])
        sidecar = getattr(self.exif_writer, "sidecar", False)

        # Has something else replaced or edited the file since we wrote it?
        known = written.get(FILE_KEY)
        on_disk = _file_signature(file_path) if file_path and not sidecar else None
        replaced = known is not None and on_disk is not None and on_disk != known
        # Until Immich has read the new file too, its description, date and
        # location may be older than what the file says now.
        recheck = replaced and self._immich_has_read(asset, on_disk)

        if not changed and not recheck and UNWRITTEN_KEY not in previous:
            if known is None and on_disk is not None and not self.exif_writer.dry_run:
                # Written before signatures were kept: start from here.
                self.state_manager.set_file_signature(asset_id, on_disk)
            return ProcessResult.SKIPPED

        old_path = written.get("original_path")
        if file_path and old_path and old_path != metadata["original_path"]:
            old_file = self._get_file_path(old_path)
            if old_file:
                self.exif_writer.follow_move(old_file, file_path)
        if not changed and not recheck and (
            not file_path or self._target_signature(file_path) == previous[UNWRITTEN_KEY]
        ):
            # Still the same file that could not take metadata before.
            return ProcessResult.SKIPPED
        if not file_path:
            # Unresolvable or unsafe path: needs a config fix, retry later.
            logger.warning(
                "Cannot resolve a local path for asset %s (originalPath=%r)",
                asset_id, metadata.get("original_path"),
            )
            return ProcessResult.ERROR
        if not self._file_present(file_path):
            logger.warning(
                "File missing for asset %s (originalPath=%r, resolved=%r); "
                "will recheck next run",
                asset_id,
                metadata.get("original_path"),
                file_path,
            )
            if not self.exif_writer.dry_run:
                self.state_manager.set_pending(asset_id, "file_missing", file_path)
            return ProcessResult.FILE_MISSING

        # A sidecar can describe any file, whatever its format.
        if not sidecar and self.exif_writer.is_read_only_video(file_path):
            logger.info("Metadata write skipped (read-only video): %s", file_path)
            self._record_unwritten(asset_id, metadata, file_path)
            return ProcessResult.READ_ONLY_VIDEO

        if not sidecar and self.exif_writer.is_mislabeled_webp(file_path):
            logger.warning(
                "Metadata write skipped (RIFF/WebP file mislabeled as %s): %s",
                os.path.splitext(file_path)[1] or "<no ext>",
                file_path,
            )
            self._record_unwritten(asset_id, metadata, file_path)
            return ProcessResult.SKIPPED_MISLABELED

        if not sidecar and self._is_still_changing(file_path):
            logger.info("%s changed less than %.0fs ago and may still be being "
                        "copied; will retry next run", file_path, self.settle_seconds)
            return ProcessResult.STILL_CHANGING

        # Immich's stored checksum is deliberately left as it is: it must keep
        # matching the file as uploaded, or phone apps stop recognising the
        # photo as backed up and upload it again as a new asset.
        if recheck:
            logger.info("%s was replaced or edited since it was written; adding "
                        "back what is missing", file_path)
        write_ok = self.exif_writer.write_metadata(
            file_path, metadata, written, recheck=recheck)
        if not write_ok:
            if getattr(self.exif_writer, "last_write_skipped_format", False):
                self._record_unwritten(asset_id, metadata, file_path)
                return ProcessResult.SKIPPED_MISLABELED
            logger.error("EXIF write failed for %s", file_path)
            return ProcessResult.ERROR

        if not self.exif_writer.dry_run:
            if not sidecar:
                # Replaced, but not checked yet: keep the old one, so that it
                # still counts as replaced once Immich has read the file.
                metadata[FILE_KEY] = (
                    known if replaced and not recheck else _file_signature(file_path))
            self.state_manager.set_asset_metadata(asset_id, metadata)

        return ProcessResult.OK

    @staticmethod
    def _immich_has_read(asset: Dict[str, Any], signature: List[int]) -> bool:
        """True if Immich took its metadata from the file as it is now.

        Immich stores the file's modification time whenever it reads the
        metadata: in a library scan if that time changed, or on "Refresh
        metadata".
        """
        read_at = _parse_iso(asset.get("fileModifiedAt"))
        if read_at is None:
            return False
        if read_at.tzinfo is None:
            read_at = read_at.replace(tzinfo=timezone.utc)
        return abs(read_at.timestamp() - signature[1] / 1e9) < 1

    def _record_unwritten(
        self, asset_id: str, metadata: Dict[str, Any], file_path: str
    ) -> None:
        """Skip this file until it is replaced, without claiming it was written."""
        if not self.exif_writer.dry_run:
            self.state_manager.set_unwritten(
                asset_id, metadata, self._target_signature(file_path))

    def _sidecar_is_gone(self, metadata: Dict[str, Any]) -> bool:
        """True if the photo is there but its sidecar isn't: deleted, or left
        behind when Immich moved the photo."""
        if not getattr(self.exif_writer, "sidecar", False):
            return False
        path = self._get_file_path(metadata.get("original_path", ""))
        return (path is not None and os.path.isfile(path)
                and not os.path.lexists(self.exif_writer.target_path(path)))

    def _target_signature(self, file_path: str) -> Optional[List[int]]:
        """Signature of the file that is written: the photo or its sidecar."""
        if getattr(self.exif_writer, "sidecar", False):
            file_path = self.exif_writer.target_path(file_path)
        return _file_signature(file_path)

    def _is_still_changing(self, path: str) -> bool:
        if not self.settle_seconds or self.exif_writer.dry_run:
            return False
        try:
            age = time.time() - os.stat(path).st_mtime
        except OSError:
            return False  # the write reports it
        # A date in the future is a wrong clock, not a copy in progress.
        return 0 <= age < self.settle_seconds

    def _file_present(self, path: str) -> bool:
        """True if the photo is there, restoring it first if a killed ExifTool
        left it under its backup name."""
        return os.path.isfile(path) or (
            not self.exif_writer.dry_run and recover_interrupted_write(path))

    def _fetch_faces(self, asset_id: str) -> Optional[List[Dict[str, Any]]]:
        """Return the asset's faces, or None if they could not be looked up."""
        if self._face_failures >= MAX_CONSECUTIVE_FACE_FAILURES:
            return None
        faces = fetch_asset_faces(
            asset_id=asset_id,
            api_key=self.client._pool.current(),
            base_url=self.client.api_url,
        )
        if faces is not None:
            self._face_failures = 0
            return faces
        self._face_failures += 1
        if self._face_failures == MAX_CONSECUTIVE_FACE_FAILURES:
            logger.error(
                "%d face lookups failed in a row (is face.read missing from the "
                "API key?). Not asking again this run; those assets stay queued.",
                self._face_failures)
        return None

    @staticmethod
    def _map_asset_to_metadata(
        asset: Dict[str, Any], asset_album_map: Dict[str, List[str]]
    ) -> Dict[str, Any]:
        asset_id = asset.get("id", "")
        exif = asset.get("exifInfo") or {}
        return {
            "albums": list(asset_album_map.get(asset_id, [])),
            "is_favorite": bool(asset.get("isFavorite", False)),
            "description": exif.get("description") or "",
            "latitude": exif.get("latitude"),
            "longitude": exif.get("longitude"),
            "date_time": _localize_date_time(
                exif.get("dateTimeOriginal"),
                exif.get("timeZone"),
                asset.get("localDateTime"),
            ),
            "original_path": asset.get("originalPath") or "",
            # Populated by _process_asset when encode_faces is enabled;
            # None here so the key is always present in the persisted state
            # dict, which keeps has_metadata_changed stable across
            # ENCODE_FACES=0/1 transitions.
            "faces": None,
        }

    @staticmethod
    def _is_within_root(root_dir: str, candidate_path: str) -> bool:
        root_real = os.path.realpath(root_dir)
        cand_real = os.path.realpath(candidate_path)
        try:
            return os.path.commonpath((root_real, cand_real)) == root_real
        except ValueError:
            return False

    def _get_file_path(self, original_path: str) -> Optional[str]:
        """Resolve Immich's originalPath to a local file path safely."""
        if not original_path:
            return None

        normalized = os.path.normpath(str(original_path).replace("\\", "/"))

        for src_prefix, dst_root in self.path_mappings:
            prefix_slash = src_prefix.rstrip("/") + "/"
            if normalized == src_prefix:
                relative = ""
            elif normalized.startswith(prefix_slash):
                relative = normalized[len(prefix_slash) :]
            else:
                continue

            candidate = os.path.realpath(os.path.join(dst_root, relative))
            if not self._is_within_root(dst_root, candidate):
                logger.error(
                    "Refusing path outside mapped root %s: %r",
                    dst_root,
                    original_path,
                )
                return None
            return candidate

        if not os.path.isabs(normalized):
            logger.warning(
                "Relative originalPath %r has no matching PATH_MAPPINGS entry",
                original_path,
            )
            return None

        return os.path.realpath(normalized)
