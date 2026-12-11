import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone, tzinfo
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests

from .exif_writer import ExifWriter
from .face_fetcher import fetch_asset_faces
from .immich_client import ImmichApiClient, ImmichResponseError
from .state_manager import StateManager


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

    return instant.astimezone(tz).isoformat()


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
    ):
        """
        Args:
            owner_id: Immich user ID of the account behind ``client``'s API
                key. If omitted, it is looked up via ``/api/users/me`` on the
                first sync. Only assets owned by this user are processed.
        """
        self.client = client
        self.owner_id: Optional[str] = owner_id
        # Set once the owner is known and this account's state file has been
        # checked for entries belonging to other users.
        self._owner_scope_ready = False
        # Assets skipped in the current run because another user owns them.
        self._other_owner_skipped = 0
        # Asset IDs found this run by the search or the album diff (as
        # opposed to only being in the pending queue).
        self._fresh_candidates: set[str] = set()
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

        self._other_owner_skipped = 0
        if not self._ensure_owner_scope():
            logger.error("Account owner unknown; skipping this sync to avoid "
                         "writing files owned by other users")
            return 0, 1

        last_sync = self.state_manager.get_last_sync_time()
        if last_sync is None:
            last_sync = "1800-01-01T00:00:00.000Z"
            logger.info("First sync: fetching all assets")
        else:
            logger.info("Incremental sync since %s", last_sync)

        try:
            asset_album_map = self.client.build_asset_album_map(
                owner_id=self.owner_id
            )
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
        last_save = time.monotonic()
        for index, asset_id in enumerate(assets_to_process, start=1):
            if stop_event is not None and stop_event.is_set():
                interrupted = True
                remaining = assets_to_process[index - 1:]
                logger.info(
                    "Stop requested; ending after %d of %d assets (%d queued "
                    "for the next run)",
                    index - 1, len(assets_to_process), len(remaining),
                )
                if not dry_run:
                    pending = self.state_manager.get_pending()
                    for left in remaining:
                        if left not in pending:
                            self.state_manager.set_pending(left, "not_reached")
                break

            checked += 1
            try:
                result = self._process_asset(asset_id, asset_album_map)
            except Exception:
                logger.exception("Unhandled error while processing asset %s", asset_id)
                result = ProcessResult.ERROR

            counts[result] += 1
            if result is ProcessResult.SKIPPED_OTHER_OWNER:
                self._other_owner_skipped += 1
            if not dry_run:
                if result in _DONE_RESULTS:
                    self.state_manager.clear_pending(asset_id)
                elif result is ProcessResult.ERROR:
                    self.state_manager.set_pending(asset_id, "error")
                # FILE_MISSING sets its own entry (with the path).

            if not dry_run and (
                index % PERIODIC_SAVE_EVERY == 0
                or time.monotonic() - last_save >= PERIODIC_SAVE_SECONDS
            ):
                try:
                    self.state_manager.save()
                    last_save = time.monotonic()
                except Exception:
                    logger.exception("Periodic state save failed")
            if index % PERIODIC_SAVE_EVERY == 0:
                logger.info("Progress: %d/%d", index, len(assets_to_process))

        if stop_event is not None and stop_event.is_set():
            interrupted = True

        processed = counts[ProcessResult.OK]
        errors = counts[ProcessResult.ERROR]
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
        pending_count = len(self.state_manager.get_pending())
        if pending_count:
            logger.info("%d assets queued for retry next run", pending_count)

        try:
            self.state_manager.save()
        except Exception:
            logger.exception("Final state save failed")

        logger.info("Sync complete: %d processed, %d errors", processed, errors)
        return processed, errors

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

        for batch in self.client.get_all_assets_paginated(last_sync):
            for asset in batch:
                if not isinstance(asset, dict):
                    raise ImmichResponseError(
                        f"Search result entry is not an object: {asset!r}")
                asset_id = asset.get("id")
                if not asset_id:
                    continue
                if self.owner_id is not None:
                    _require_owner_id(asset)
                if not self._owned_by_account(asset):
                    # Partner asset (Immich partner sharing): not ours to write.
                    self._other_owner_skipped += 1
                    continue
                asset_ids.add(asset_id)

        # Check both current album members and cached assets. The second group
        # is important: it detects an asset removed from its last album.
        cached_ids = self.state_manager.get_asset_ids()
        for asset_id in cached_ids | set(asset_album_map):
            previous = self.state_manager.get_asset_metadata(asset_id) or {}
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
        pending = self.state_manager.get_pending().get(asset_id)
        if (
            pending is not None
            and pending.get("reason") == "file_missing"
            and pending.get("path")
            and asset_id not in self._fresh_candidates
            and not os.path.isfile(pending["path"])
        ):
            # Unchanged in Immich and its file is still absent: skip the API
            # call. (A change in Immich puts it back in the search results.)
            logger.debug("Still missing: %s (asset %s)", pending["path"], asset_id)
            return ProcessResult.FILE_MISSING

        try:
            asset = self.client.get_asset_by_id(asset_id)
        except requests.exceptions.HTTPError as exc:
            if exc.response is not None and exc.response.status_code in (400, 404):
                # Asset was deleted from Immich or is otherwise permanently
                # inaccessible. Record the skip so it doesn't reappear next
                # run, but do not count it as an error.
                logger.warning(
                    "Asset %s not found (HTTP %d) — skipping permanently",
                    asset_id,
                    exc.response.status_code,
                )
                # Write a tombstone so _collect_candidates' album-membership
                # check doesn't re-queue this asset on the next run.
                if not self.exif_writer.dry_run:
                    self.state_manager.set_asset_metadata(
                        asset_id, {"_not_found": True}
                    )
                return ProcessResult.ASSET_NOT_FOUND
            logger.exception("Fetching asset %s failed", asset_id)
            return ProcessResult.ERROR
        except Exception:
            logger.exception("Fetching asset %s failed", asset_id)
            return ProcessResult.ERROR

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

        metadata = self._map_asset_to_metadata(asset, asset_album_map)

        if self.exif_writer.encode_faces:
            faces = fetch_asset_faces(
                asset_id=asset_id,
                api_key=self.client._pool.current(),
                base_url=self.client.api_url,
            )
            if faces is None:
                # Lookup failed: keep what we recorded last time so a
                # transient error never erases names already in the file.
                faces = (self.state_manager.get_asset_metadata(asset_id) or {}).get(
                    "faces"
                )
            metadata["faces"] = faces

        if not self.state_manager.has_metadata_changed(asset_id, metadata):
            return ProcessResult.SKIPPED

        file_path = self._get_file_path(metadata.get("original_path", ""))
        if not file_path:
            # Unresolvable or unsafe path: needs a config fix, retry later.
            logger.warning(
                "Cannot resolve a local path for asset %s (originalPath=%r)",
                asset_id, metadata.get("original_path"),
            )
            return ProcessResult.ERROR
        if not os.path.isfile(file_path):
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

        if self.exif_writer.is_read_only_video(file_path):
            logger.info("Metadata write skipped (read-only video): %s", file_path)
            if not self.exif_writer.dry_run:
                self.state_manager.set_asset_metadata(asset_id, metadata)
            return ProcessResult.READ_ONLY_VIDEO

        if self.exif_writer.is_mislabeled_webp(file_path):
            logger.warning(
                "Metadata write skipped (RIFF/WebP file mislabeled as %s): %s",
                os.path.splitext(file_path)[1] or "<no ext>",
                file_path,
            )
            if not self.exif_writer.dry_run:
                self.state_manager.set_asset_metadata(asset_id, metadata)
            return ProcessResult.SKIPPED_MISLABELED

        previous = self.state_manager.get_asset_metadata(asset_id)
        # Immich's stored checksum is deliberately left as it is: it must keep
        # matching the file as uploaded, or phone apps stop recognising the
        # photo as backed up and upload it again as a new asset.
        write_ok = self.exif_writer.write_metadata(file_path, metadata, previous)
        if not write_ok:
            if getattr(self.exif_writer, "last_write_skipped_format", False):
                if not self.exif_writer.dry_run:
                    self.state_manager.set_asset_metadata(asset_id, metadata)
                return ProcessResult.SKIPPED_MISLABELED
            logger.error("EXIF write failed for %s", file_path)
            return ProcessResult.ERROR

        if not self.exif_writer.dry_run:
            self.state_manager.set_asset_metadata(asset_id, metadata)

        return ProcessResult.OK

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
