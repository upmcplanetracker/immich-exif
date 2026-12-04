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
from .immich_client import ImmichApiClient
from .state_manager import StateManager


logger = logging.getLogger(__name__)

# Shown once per run when checksum updates hit byte-identical duplicates.
_DUPLICATES_HINT = (
    "%d %s of another asset owned by the same "
    "user, so Immich's stored checksum was left unchanged (Immich allows "
    "each checksum only once per user). The files themselves are fine. "
    "Remove the extra copies in Immich under Utilities -> Review duplicates "
    "(run the Duplicate Detection job first if the list is empty); the "
    "warning stops once they are gone. Set LOG_LEVEL=DEBUG to list each asset."
)


def _log_duplicates(count: int, context: str) -> None:
    """Log one WARNING summarising checksum conflicts with duplicate files."""
    if count:
        logger.warning(
            "%s: " + _DUPLICATES_HINT,
            context,
            count,
            "asset is a byte-identical duplicate"
            if count == 1
            else "assets are byte-identical duplicates",
        )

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
    ERROR = "error"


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
                first sync or checksum repair. Only assets owned by this user
                are processed.
        """
        self.client = client
        self.owner_id: Optional[str] = owner_id
        # Set once the owner is known and this account's state file has been
        # checked for entries belonging to other users.
        self._owner_scope_ready = False
        # Assets skipped in the current run because another user owns them.
        self._other_owner_skipped = 0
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
        # Shared Immich Postgres connection for checksum updates. Opened
        # lazily on the first write that changes file bytes, reused for the
        # rest of the run, and closed by close().
        self._db_conn = None
        # Set once a connection attempt fails (missing psycopg, missing
        # DB_PASSWORD, unreachable DB) so the error is logged once per run
        # instead of once per asset.
        self._checksum_disabled = False
        self._checksums_updated = 0
        self._checksums_failed = 0
        # Writes whose new checksum already belongs to another asset of the
        # same owner (byte-identical duplicates). Not counted as failures.
        self._checksum_duplicates = 0
        # One-line result of the last repair_checksums() call for the run
        # summary, or None if no repair has run.
        self._repair_result: Optional[str] = None

    # ----- Account ownership -----

    def _ensure_owner_scope(self) -> bool:
        """Resolve this account's user ID and clean its state file once.

        Immich's metadata search also returns partner assets (partner sharing
        with "Show in timeline"), and shared albums expose other users'
        assets, so every API key can see more than its own library. Each
        account must only write files its own user owns.

        State written before owner scoping may hold other users' assets;
        those entries are dropped here so they are neither re-queued nor
        re-hashed by checksum repair. If the state file records a different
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
                                and asset.get("ownerId") != self.owner_id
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
        counts as owned; run_sync and repair_checksums always set one.
        """
        return self.owner_id is None or asset.get("ownerId") == self.owner_id

    # ----- Immich checksum maintenance -----

    def close(self) -> None:
        """Close the shared database connection, if one was opened."""
        if self._db_conn is not None:
            try:
                self._db_conn.close()
            except Exception:
                logger.debug("Closing checksum DB connection failed", exc_info=True)
            self._db_conn = None

    def _checksum_conn(self):
        """Return a live psycopg connection to Immich's DB, or None.

        Reconnects if the previous connection broke (e.g. Postgres restart).
        On a configuration problem the reason is logged once and checksum
        updates are disabled for the remainder of this engine's lifetime.
        """
        if self._checksum_disabled:
            return None
        conn = self._db_conn
        if conn is not None and not conn.closed and not getattr(conn, "broken", False):
            return conn
        self.close()

        try:
            import psycopg  # type: ignore[import]
        except ImportError:
            logger.error(
                "psycopg (v3) is not installed, so Immich checksums cannot be "
                "updated after EXIF writes; Immich will report checksum "
                "mismatches. Install with: pip install 'psycopg[binary]'"
            )
            self._checksum_disabled = True
            return None

        try:
            dsn = self.exif_writer._build_pg_dsn()
        except EnvironmentError as exc:
            logger.error(
                "%s Immich checksums will not be updated after EXIF writes.", exc
            )
            self._checksum_disabled = True
            return None

        try:
            self._db_conn = psycopg.connect(dsn, autocommit=True, connect_timeout=10)
        except Exception as exc:
            logger.error(
                "Cannot connect to the Immich database for checksum updates "
                "(DB_HOSTNAME=%s): %s",
                os.environ.get("DB_HOSTNAME", "immich-postgres"),
                exc,
            )
            self._checksum_disabled = True
            return None
        return self._db_conn

    def _sync_checksum(self, asset_id: str, file_path: str) -> bool:
        """Point Immich's stored checksum at the file's new contents.

        Called whenever the last write changed the file's bytes, including a
        partially failed write, since either way the stored checksum is stale.
        """
        conn = self._checksum_conn()
        if conn is None:
            self._checksums_failed += 1
            return False
        if self.exif_writer.update_immich_checksum(file_path, asset_id, db_conn=conn):
            self._checksums_updated += 1
            return True
        if self.exif_writer.last_checksum_duplicate:
            self._checksum_duplicates += 1
        else:
            self._checksums_failed += 1
        return False

    def repair_checksums(
        self, stop_event: Optional[threading.Event] = None
    ) -> Tuple[int, int]:
        """Fix stale Immich checksums left by earlier EXIF writes.

        Only assets recorded in this account's state file (assets immich-exif
        has handled) are considered, so a file damaged by something else is
        never given a fresh checksum. When Immich has an ``integrity_report``
        table, only assets it flags as ``checksum_mismatch`` are re-hashed;
        otherwise every asset in the state file is re-hashed (the UPDATE is
        a no-op for checksums that already match).

        Assets whose new checksum already belongs to another asset of the
        same owner (byte-identical duplicates) are counted separately and
        reported once, not per asset.

        Returns:
            (checksums now matching, assets that could not be fixed, excluding
            duplicates)
        """
        if not self._ensure_owner_scope():
            logger.error("Checksum repair skipped: account owner unknown")
            self._repair_result = "skipped (account owner unknown)"
            return 0, 0

        conn = self._checksum_conn()
        if conn is None:
            logger.error("Checksum repair skipped: no database connection")
            self._repair_result = "skipped (no database connection)"
            return 0, 0

        state_ids = self.state_manager.get_asset_ids()
        schema = self.exif_writer._resolve_checksum_schema(conn)
        if schema is None:
            logger.error("Checksum repair skipped: Immich asset table not found")
            self._repair_result = "skipped (Immich asset table not found)"
            return 0, 0

        if schema.has_integrity_report:
            with conn.cursor() as cur:
                cur.execute(
                    'SELECT DISTINCT "assetId" FROM integrity_report WHERE type = %s',
                    ("checksum_mismatch",),
                )
                flagged = {str(row[0]) for row in cur.fetchall()}
            candidates = sorted(flagged & state_ids)
            logger.info(
                "Checksum repair: %d mismatches reported by Immich, %d belong to "
                "assets in this account's state file",
                len(flagged),
                len(candidates),
            )
        else:
            candidates = sorted(state_ids)
            logger.info(
                "Checksum repair: no integrity_report table; re-hashing all %d "
                "assets in this account's state file",
                len(candidates),
            )

        fixed = 0
        failed = 0
        duplicates = 0
        for index, asset_id in enumerate(candidates, start=1):
            if stop_event is not None and stop_event.is_set():
                logger.info("Stop requested; checksum repair ended early")
                break
            metadata = self.state_manager.get_asset_metadata(asset_id) or {}
            file_path = self._get_file_path(metadata.get("original_path", ""))
            if not file_path or not os.path.isfile(file_path):
                logger.warning(
                    "Checksum repair: file missing for asset %s (originalPath=%r)",
                    asset_id,
                    metadata.get("original_path"),
                )
                failed += 1
                continue
            conn = self._checksum_conn()
            if conn is not None and self.exif_writer.update_immich_checksum(
                file_path, asset_id, db_conn=conn
            ):
                fixed += 1
            elif conn is not None and self.exif_writer.last_checksum_duplicate:
                duplicates += 1
            else:
                failed += 1
            if index % 500 == 0:
                logger.info("Checksum repair progress: %d/%d", index, len(candidates))

        logger.info(
            "Checksum repair complete: %d now match, %d not fixed, "
            "%d duplicate files",
            fixed,
            failed,
            duplicates,
        )
        _log_duplicates(duplicates, "Checksum repair")
        self._repair_result = (
            f"{fixed} now match, {failed} not fixed, {duplicates} duplicate files"
        )
        return fixed, failed

    def run_sync(
        self, stop_event: Optional[threading.Event] = None
    ) -> Tuple[int, int]:
        """Run one sync cycle and return (successfully processed, errors).

        The incremental-search watermark advances only after a complete,
        error-free run. Failed or interrupted runs are retried next time.
        Dry-runs never change or save persistent sync state.
        """
        dry_run = self.exif_writer.dry_run
        run_started = time.monotonic()
        sync_started_at = (
            datetime.now(timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )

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

        try:
            assets_to_process = self._collect_candidates(last_sync, asset_album_map)
        except Exception:
            logger.exception("Asset enumeration failed; aborting this sync")
            return 0, 1

        # Never prune from an incremental result. It is not a complete list of
        # library assets, so doing so would discard valid cache entries.
        logger.info(
            "%s: %d candidate assets",
            "DRY RUN" if dry_run else "Processing",
            len(assets_to_process),
        )

        processed = 0
        skipped_unchanged = 0
        skipped_read_only = 0
        skipped_mislabeled = 0
        skipped_not_found = 0
        errors = 0
        checked = 0
        interrupted = False
        self._checksums_updated = 0
        self._checksums_failed = 0
        self._checksum_duplicates = 0

        for index, asset_id in enumerate(assets_to_process, start=1):
            if stop_event is not None and stop_event.is_set():
                interrupted = True
                logger.info(
                    "Stop requested; ending after %d of %d assets",
                    index - 1,
                    len(assets_to_process),
                )
                break

            checked += 1
            try:
                result = self._process_asset(asset_id, asset_album_map)
            except Exception:
                logger.exception("Unhandled error while processing asset %s", asset_id)
                result = ProcessResult.ERROR

            if result is ProcessResult.OK:
                processed += 1
            elif result is ProcessResult.SKIPPED:
                skipped_unchanged += 1
            elif result is ProcessResult.READ_ONLY_VIDEO:
                skipped_read_only += 1
            elif result is ProcessResult.SKIPPED_MISLABELED:
                skipped_mislabeled += 1
            elif result is ProcessResult.ASSET_NOT_FOUND:
                skipped_not_found += 1
            elif result is ProcessResult.SKIPPED_OTHER_OWNER:
                self._other_owner_skipped += 1
            elif result is ProcessResult.ERROR:
                errors += 1

            if index % 50 == 0:
                if not dry_run:
                    try:
                        self.state_manager.save()
                    except Exception:
                        logger.exception("Periodic state save failed")
                logger.info("Progress: %d/%d", index, len(assets_to_process))

        if stop_event is not None and stop_event.is_set():
            interrupted = True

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
            "Checksum repair (startup): %s\n"
            "Checksums updated after writes: %d\n"
            "Checksums not updated after writes: %d\n"
            "Checksums left unchanged (duplicate files): %d\n"
            "Errors: %d\n"
            "Interrupted: %s\n"
            "Duration: %.1f seconds",
            " (DRY RUN)" if dry_run else "",
            checked,
            len(assets_to_process),
            processed,
            skipped_unchanged,
            skipped_read_only,
            skipped_mislabeled,
            skipped_not_found,
            self._other_owner_skipped,
            self._repair_result or "not run",
            self._checksums_updated,
            self._checksums_failed,
            self._checksum_duplicates,
            errors,
            "Yes" if interrupted else "No",
            duration,
        )

        _log_duplicates(self._checksum_duplicates, "Sync")

        if dry_run:
            logger.info("DRY RUN: Persistent state was not changed.")
            return processed, errors

        # Save successful per-asset work even if another asset failed. Do not
        # advance the watermark unless every candidate was handled cleanly;
        # this ensures failed/interrupted assets are included in the next run.
        if not interrupted and errors == 0:
            self.state_manager.set_last_sync_time(sync_started_at)
        else:
            logger.warning(
                "Not advancing last_sync_time (interrupted=%s, errors=%d); "
                "unresolved assets will be retried next run",
                interrupted,
                errors,
            )

        try:
            self.state_manager.save()
        except Exception:
            logger.exception("Final state save failed")

        logger.info("Sync complete: %d processed, %d errors", processed, errors)
        return processed, errors

    def _collect_candidates(
        self, last_sync: str, asset_album_map: Dict[str, List[str]]
    ) -> List[str]:
        """Collect updated assets plus assets whose album membership changed."""
        asset_ids: set[str] = set()

        for batch in self.client.get_all_assets_paginated(last_sync):
            for asset in batch:
                asset_id = asset.get("id")
                if not asset_id:
                    continue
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

        return sorted(asset_ids)

    def _process_asset(
        self, asset_id: str, asset_album_map: Dict[str, List[str]]
    ) -> ProcessResult:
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
        if not file_path or not os.path.isfile(file_path):
            logger.warning(
                "File missing for asset %s (originalPath=%r, resolved=%r)",
                asset_id,
                metadata.get("original_path"),
                file_path,
            )
            return ProcessResult.ERROR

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
        write_ok = self.exif_writer.write_metadata(file_path, metadata, previous)
        # Checked before the failure branch: a write whose first pass
        # succeeded and second pass failed has still changed the file.
        if self.exif_writer.last_write_modified_file:
            self._sync_checksum(asset_id, file_path)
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
