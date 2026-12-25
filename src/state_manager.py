"""Persistent sync state for the Immich EXIF writer.

State lives in one SQLite database per Immich user. Everything is held in
memory and save() writes only the entries that changed, in one transaction, so
an interrupted save leaves the previous state intact. (v1.2.0 and earlier
rewrote one JSON file in full every time; such a file is imported once, then
renamed to '<name>.migrated'.)

A state file that cannot be *read* (I/O or permission error) stops the
account instead of starting empty, because the empty state would then be
saved over the real one. The same goes for one whose existence can't be checked
(stale network mount): only a definite "no such file" counts as a first run. A file that reads but is not valid state is moved
aside (quarantined) first, so nothing is overwritten.
"""

import copy
import json
import logging
import math
import os
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime
from typing import Any, Dict, Optional, Set
from urllib.request import pathname2url

from .config import env_bool
from .exif_writer import NO_IPTC_EXTENSIONS, VIDEO_EXTENSIONS, XMP_ONLY_EXTENSIONS
from .face_fetcher import face_names


logger = logging.getLogger(__name__)

# Version of the JSON files this can import.
_STATE_VERSION = 3
# Layout of the SQLite database, stored in PRAGMA user_version.
_DB_VERSION = 1
_DB_SCHEMA = (
    # value and metadata are JSON.
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS assets (id TEXT PRIMARY KEY, metadata TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS pending "
    "(id TEXT PRIMARY KEY, reason TEXT NOT NULL, path TEXT)",
)
_META_KEYS = ("last_sync_time", "last_full_scan", "owner_id", "tag_rules", "stats")

# Which set of "where does this tag go" rules wrote the files. Raised when the
# rules change so that load() can requeue what the old ones silently dropped.
# 3: compressed metadata in JPEG XL files is written too.
_TAG_RULES = 3

_DEFAULT_STATE: Dict[str, Any] = {
    "version": _STATE_VERSION,
    "last_sync_time": None,
    # When every asset was last listed, rather than just the changed ones.
    "last_full_scan": None,
    # Immich user ID this state file belongs to. None for state written by
    # versions before owner scoping; the sync engine fills it in after a
    # one-time cleanup of entries owned by other users.
    "owner_id": None,
    "asset_metadata": {},
    # Optional field, like "pending": see _TAG_RULES.
    "tag_rules": _TAG_RULES,
    # Assets to retry on the next run whatever the watermark says:
    # {asset_id: {"reason": "error" | "file_missing" | "not_reached" | "faces",
    #             "path": resolved local path or None}}
    # Optional field: older versions ignore it, so no schema bump.
    "pending": {},
    "stats": {
        "total_synced": 0,
        "last_sync_duration": 0.0,
        "errors": 0,
    },
}


_PENDING_REASONS = {"error", "file_missing", "not_reached", "faces"}


# Bookkeeping keys inside an asset entry, next to its metadata.
# _not_found: Immich said the asset is gone; the rest is what we last wrote.
# _unwritten: [size, mtime_ns] of a file that can't take metadata. The entry's
#             metadata was NOT written; _written holds what was, if anything.
# _file:      [size, mtime_ns] of the file after we last wrote or checked it, to
#             notice when something else replaces it. Not used for sidecars.
NOT_FOUND_KEY = "_not_found"
FILE_KEY = "_file"
UNWRITTEN_KEY = "_unwritten"
WRITTEN_KEY = "_written"


class StateLoadError(Exception):
    """The state file exists but could not be read; do not overwrite it."""


def _valid_timestamp(value: Any) -> bool:
    """True if *value* is an ISO 8601 string Immich will accept."""
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def database_path(state_file_path: str) -> str:
    """Return the database that belongs to a (JSON) state file path."""
    return os.path.splitext(state_file_path)[0] + ".sqlite3"


def file_exists(path: str) -> bool:
    """Like os.path.exists, but an I/O error raises instead of meaning "no".

    Raises:
        StateLoadError: the folder can't be read right now.
    """
    try:
        os.stat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise StateLoadError(f"Could not access state file {path}: {exc}") from exc
    return True


class StateManager:
    """Load, query, and safely persist per-asset sync metadata."""

    def __init__(
        self,
        state_file_path: str = "/app/state/sync_state.json",
        dry_run: Optional[bool] = None,
    ):
        """
        Args:
            state_file_path: Path of the older JSON file. The database sits
                next to it with the extension .sqlite3.

        Raises:
            StateLoadError: the state exists but could not be read.
            RuntimeError: the state was written by a newer version.
        """
        self.state_file_path = state_file_path
        self.database_path = database_path(state_file_path)
        # What save() has to write. _rewrite: everything, not just _changed_*.
        self._rewrite = True
        self._changed_assets: Set[str] = set()
        self._changed_pending: Set[str] = set()
        self.dry_run = env_bool("EXIF_DRY_RUN", False) if dry_run is None else dry_run
        self._state: Dict[str, Any] = copy.deepcopy(_DEFAULT_STATE)
        self.load()

    def load(self) -> None:
        """Load the database, or import the JSON file an older version left.

        Invalid files are moved aside, never overwritten.
        """
        if file_exists(self.database_path):
            loaded = self._read_database()
            if loaded is not None:
                self._adopt(loaded)
                return
            # An empty database is an import that was killed before its commit:
            # the JSON file is still there.
        if self._import_json() and not self.dry_run:
            # Commit first: a kill before the rename just imports again.
            try:
                self.save()
            except Exception as exc:
                raise StateLoadError(
                    f"Could not create {self.database_path}: {exc}") from exc
            try:
                os.replace(self.state_file_path, self.state_file_path + ".migrated")
            except OSError as exc:
                logger.warning("Could not rename %s: %s", self.state_file_path, exc)
            logger.info("Imported %s into %s", self.state_file_path, self.database_path)

    def _connect(self, read_only: bool = False) -> sqlite3.Connection:
        if read_only:
            uri = f"file:{pathname2url(os.path.abspath(self.database_path))}?mode=ro"
            return sqlite3.connect(uri, uri=True, timeout=10, isolation_level=None)
        return sqlite3.connect(self.database_path, timeout=10, isolation_level=None)

    def _read_database(self) -> Optional[Dict[str, Any]]:
        """Return the database as a dict shaped like the JSON file.

        Returns None if it held nothing usable: damaged (moved aside), or
        created by a save that never committed.
        """
        def parse(text: Any) -> Any:
            try:
                return json.loads(text)
            except (TypeError, ValueError):
                return None  # dropped by _adopt, like any malformed entry

        try:
            with closing(self._connect(read_only=self.dry_run)) as db:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version > _DB_VERSION:
                    raise RuntimeError(
                        f"State database v{version} is newer than supported "
                        f"v{_DB_VERSION}; refusing to overwrite it")
                check = db.execute("PRAGMA quick_check(1)").fetchone()[0]
                if check != "ok":
                    raise sqlite3.DatabaseError(check)
                if version == 0:
                    logger.info("State database %s is empty", self.database_path)
                    return None
                loaded = {key: parse(value)
                          for key, value in db.execute("SELECT key, value FROM meta")}
                loaded["asset_metadata"] = {
                    asset_id: parse(text) for asset_id, text
                    in db.execute("SELECT id, metadata FROM assets")}
                loaded["pending"] = {
                    asset_id: {"reason": reason, "path": path}
                    for asset_id, reason, path
                    in db.execute("SELECT id, reason, path FROM pending")}
        except sqlite3.OperationalError as exc:
            # Locked, I/O error, no permission: the data may be fine.
            raise StateLoadError(
                f"Could not read state database {self.database_path}: {exc}") from exc
        except sqlite3.DatabaseError as exc:
            self._quarantine_corrupt_file(exc, self.database_path)
            return None
        self._rewrite = False
        return loaded

    def _import_json(self) -> bool:
        """Load an older version's JSON file. Returns False if there is none
        or it was invalid (and has been moved aside)."""
        try:
            with open(self.state_file_path, "r", encoding="utf-8") as state_file:
                loaded = json.load(state_file)
        except FileNotFoundError:
            logger.info("No existing state file at %s", self.state_file_path)
            return False
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            self._quarantine_corrupt_file(exc)
            return False
        except OSError as exc:
            # Starting empty here would save the empty state over the real
            # file at the end of the run. Skip the account instead.
            raise StateLoadError(
                f"Could not read state file {self.state_file_path}: {exc}"
            ) from exc

        if not isinstance(loaded, dict):
            self._quarantine_corrupt_file("not a JSON object")
            return False

        file_version = loaded.get("version", 1)
        if not isinstance(file_version, int) or isinstance(file_version, bool):
            self._quarantine_corrupt_file(f"invalid schema version {file_version!r}")
            return False

        if file_version > _STATE_VERSION:
            raise RuntimeError(
                f"State file schema v{file_version} is newer than supported "
                f"v{_STATE_VERSION}; refusing to overwrite it"
            )

        if file_version < _STATE_VERSION:
            self._state = copy.deepcopy(_DEFAULT_STATE)
            self._load_stats(loaded.get("stats"))
            self._keep_copy(f".v{file_version}.bak")
            logger.warning(
                "State schema v%d -> v%d: clearing cached asset metadata and "
                "last sync time to force a full re-sync. This also repairs "
                "assets that may have been marked synced during an old dry-run.",
                file_version,
                _STATE_VERSION,
            )
            return True

        if not isinstance(loaded.get("asset_metadata", {}), dict):
            self._quarantine_corrupt_file("asset_metadata is not an object")
            return False
        self._adopt(loaded)
        return True

    def _adopt(self, loaded: Dict[str, Any]) -> None:
        """Copy the usable parts of *loaded* into memory."""
        asset_metadata = loaded.get("asset_metadata", {})
        last_sync_time = loaded.get("last_sync_time")
        if last_sync_time is not None and not _valid_timestamp(last_sync_time):
            # Immich would reject it with 400 on every run.
            logger.warning(
                "State last_sync_time %r is not a valid timestamp; doing a full "
                "scan", last_sync_time)
            last_sync_time = None
        self._state["last_sync_time"] = last_sync_time
        last_full_scan = loaded.get("last_full_scan")
        if _valid_timestamp(last_full_scan):
            self._state["last_full_scan"] = last_full_scan

        owner_id = loaded.get("owner_id")
        self._state["owner_id"] = owner_id if isinstance(owner_id, str) else None

        # Drop malformed entries one by one instead of failing every run on
        # them (or discarding the whole cache). They are queued, because an
        # incremental search doesn't return assets that haven't changed.
        dropped = []
        for asset_id, entry in asset_metadata.items():
            albums = entry.get("albums") if isinstance(entry, dict) else None
            if not isinstance(entry, dict) or not (
                albums is None or (isinstance(albums, list)
                                   and all(isinstance(a, str) for a in albums))
            ):
                dropped.append(asset_id)
                continue
            self._state["asset_metadata"][asset_id] = entry
        if dropped:
            self._rewrite = True
            logger.warning("Dropped %d malformed asset entries from state; those "
                           "assets will be rechecked", len(dropped))

        pending = loaded.get("pending")
        if isinstance(pending, dict):
            for asset_id, info in pending.items():
                # An unknown reason (from a newer version) still means "retry".
                info = info if isinstance(info, dict) else {}
                reason, path = info.get("reason"), info.get("path")
                self._state["pending"][asset_id] = {
                    "reason": reason if reason in _PENDING_REASONS else "not_reached",
                    "path": path if isinstance(path, str) else None,
                }
        for asset_id in dropped:
            if asset_id not in self._state["pending"]:
                self.set_pending(asset_id, "not_reached")

        self._load_stats(loaded.get("stats"))
        rules = loaded.get("tag_rules")
        if rules != _TAG_RULES:
            self._rewrite = True
            if rules != 2:
                self._requeue_dropped_tags()
            self._requeue_jpeg_xl()

        logger.info("Loaded state: %d assets, %d pending retry",
                    len(self._state["asset_metadata"]),
                    len(self._state["pending"]))

    def _requeue_dropped_tags(self) -> None:
        """Correct entries that older versions recorded as written but weren't.

        ExifTool can't store IPTC keywords in HEIC and similar formats, nor
        the tags once used for video favorites and GPS, and says nothing about
        it. Older versions therefore recorded albums, favorites and GPS those
        files never received. Forget exactly those values, so they count as
        changes. Assets with lost albums or favorites are queued now; GPS and
        GIF dates (usually in the file already, or rarely needed) wait for the
        asset's next change or a full scan, to avoid rewriting every video.

        Also rechecks assets marked "not found": a reverse proxy's 404 page
        used to be enough to drop one permanently.
        """
        queued = 0
        for asset_id, entry in list(self._state["asset_metadata"].items()):
            requeue = False
            if entry.get(NOT_FOUND_KEY):
                del self._state["asset_metadata"][asset_id]
                requeue = True
            else:
                ext = os.path.splitext(str(entry.get("original_path")).lower())[1]
                is_video = ext in VIDEO_EXTENSIONS
                if ext in NO_IPTC_EXTENSIONS and entry.get("albums"):
                    entry["albums"] = []
                    requeue = True
                if is_video and entry.get("is_favorite"):
                    entry["is_favorite"] = False
                    requeue = True
                if is_video or ext in XMP_ONLY_EXTENSIONS:
                    entry["latitude"] = entry["longitude"] = None
                if ext in XMP_ONLY_EXTENSIONS:
                    entry["date_time"] = ""
            if requeue:
                queued += 1
                if asset_id not in self._state["pending"]:
                    self.set_pending(asset_id, "not_reached")
        if queued:
            logger.warning(
                "Rechecking %d assets once: older versions could not write album "
                "names to HEIC, AVIF, WebP, GIF, JXL and CR3 files, or favorites "
                "to videos, but recorded them as written", queued)

    def _requeue_jpeg_xl(self) -> None:
        """Recheck JPEG XL files once.

        Up to v1.2.6 the image couldn't write to one with compressed metadata,
        as most have, but recorded it as written. Which ones these were isn't
        known, so all count as not written. What a file already holds is found
        there and not written again.
        """
        queued = 0
        for asset_id, entry in list(self._state["asset_metadata"].items()):
            path = str(entry.get("original_path"))
            if (not path.lower().endswith(".jxl") or NOT_FOUND_KEY in entry
                    or UNWRITTEN_KEY in entry):
                continue
            kept = {k: v for k, v in entry.items() if k != FILE_KEY}
            self.set_asset_metadata(asset_id, {
                **kept, UNWRITTEN_KEY: None,
                WRITTEN_KEY: {"original_path": entry.get("original_path")}})
            queued += 1
            if asset_id not in self._state["pending"]:
                self.set_pending(asset_id, "not_reached")
        if queued:
            logger.warning(
                "Rechecking %d JPEG XL files once: v1.2.6 and older could not write "
                "to those with compressed metadata, but recorded them as written",
                queued)

    def _load_stats(self, stats: Any) -> None:
        """Copy numeric stats, ignoring anything that isn't a number."""
        if not isinstance(stats, dict):
            return
        for key, default in _DEFAULT_STATE["stats"].items():
            value = stats.get(key)
            if (isinstance(value, (int, float)) and not isinstance(value, bool)
                    and math.isfinite(value)):
                self._state["stats"][key] = type(default)(value)

    def _keep_copy(self, suffix: str) -> None:
        """Copy the current file to <path><suffix> once (not in dry-run)."""
        if self.dry_run:
            return
        copy_path = self.state_file_path + suffix
        if os.path.exists(copy_path):
            return
        try:
            shutil.copy2(self.state_file_path, copy_path)
            logger.info("Kept a copy of the old state file at %s", copy_path)
        except OSError as exc:
            logger.warning("Could not copy old state file to %s: %s", copy_path, exc)

    def _quarantine_corrupt_file(self, error: Any,
                                 path: Optional[str] = None) -> None:
        """Move an invalid state file aside so it is never overwritten.

        In dry-run the file is left in place (dry-run changes nothing on
        disk); state then starts empty in memory only.
        """
        path = path or self.state_file_path
        if self.dry_run:
            logger.error("State file %s is invalid (%s); DRY RUN: leaving it in "
                         "place and using empty in-memory state",
                         path, error)
            return
        stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")
        quarantine_path = f"{path}.corrupt-{stamp}"
        counter = 1
        while os.path.exists(quarantine_path):
            quarantine_path = f"{path}.corrupt-{stamp}-{counter}"
            counter += 1
        try:
            os.replace(path, quarantine_path)
        except OSError as rename_error:
            # Can't move it aside: refuse rather than overwrite it later.
            raise StateLoadError(
                f"State file {path} is invalid ({error}) and "
                f"could not be moved aside ({rename_error})"
            ) from rename_error
        try:
            # Left behind, it would be applied to the next database.
            os.replace(path + "-journal", quarantine_path + "-journal")
        except OSError:
            pass  # normally there is none
        logger.error(
            "State file was invalid (%s); moved it to %s. A full re-sync will follow.",
            error,
            quarantine_path,
        )

    def save(self) -> None:
        """Commit everything changed since the last save, or nothing at all.

        In dry-run mode the database is never touched.
        """
        if self.dry_run:
            logger.debug("DRY RUN: state save suppressed")
            return

        os.makedirs(os.path.dirname(self.database_path) or ".", exist_ok=True)
        # Create it ourselves so that it is readable by its owner only.
        os.close(os.open(self.database_path, os.O_CREAT | os.O_RDWR, 0o600))

        assets, pending = self._state["asset_metadata"], self._state["pending"]
        with closing(self._connect()) as db:
            # EXTRA also flushes the folder, so a commit survives a power cut.
            db.execute("PRAGMA synchronous=EXTRA")
            # Closing the connection without a commit rolls back.
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA user_version").fetchone()[0] == 0:
                # New, or deleted since we loaded it. Only the changes would
                # look like a complete state in which most assets are unknown.
                self._rewrite = True
            changed_assets = assets if self._rewrite else self._changed_assets
            changed_pending = pending if self._rewrite else self._changed_pending
            for statement in _DB_SCHEMA:
                db.execute(statement)
            if self._rewrite:
                db.execute("DELETE FROM assets")
                db.execute("DELETE FROM pending")
            db.executemany(
                "DELETE FROM assets WHERE id = ?",
                ((i,) for i in changed_assets if i not in assets))
            db.executemany(
                "INSERT OR REPLACE INTO assets VALUES (?, ?)",
                ((i, json.dumps(assets[i], default=str))
                 for i in changed_assets if i in assets))
            db.executemany(
                "DELETE FROM pending WHERE id = ?",
                ((i,) for i in changed_pending if i not in pending))
            db.executemany(
                "INSERT OR REPLACE INTO pending VALUES (?, ?, ?)",
                ((i, pending[i]["reason"], pending[i]["path"])
                 for i in changed_pending if i in pending))
            db.executemany(
                "INSERT OR REPLACE INTO meta VALUES (?, ?)",
                ((key, json.dumps(self._state[key])) for key in _META_KEYS))
            db.execute(f"PRAGMA user_version={_DB_VERSION}")
            db.execute("COMMIT")
        self._rewrite = False
        self._changed_assets.clear()
        self._changed_pending.clear()

    def get_last_sync_time(self) -> Optional[str]:
        return self._state.get("last_sync_time")

    def set_last_sync_time(self, timestamp: str) -> None:
        self._state["last_sync_time"] = timestamp

    def get_last_full_scan(self) -> Optional[str]:
        return self._state["last_full_scan"]

    def set_last_full_scan(self, timestamp: str) -> None:
        self._state["last_full_scan"] = timestamp

    def get_owner_id(self) -> Optional[str]:
        """Return the Immich user ID this state belongs to, if recorded."""
        return self._state.get("owner_id")

    def set_owner_id(self, owner_id: str) -> None:
        self._state["owner_id"] = owner_id

    def reset_assets(self) -> None:
        """Forget all cached assets and the sync watermark (forces a full re-sync)."""
        self._state["asset_metadata"] = {}
        self._state["pending"] = {}
        self._state["last_sync_time"] = None
        self._rewrite = True

    # ----- retry queue -----
    def get_pending(self) -> Dict[str, Dict[str, Any]]:
        """Return a copy of {asset_id: {"reason", "path"}} to retry."""
        return copy.deepcopy(self._state["pending"])

    def get_pending_entry(self, asset_id: str) -> Optional[Dict[str, Any]]:
        """Return one asset's entry in the retry queue, if it has one.

        For use per asset: copying the whole queue each time makes a run that
        continues a large interrupted one take hours longer.
        """
        return self._state["pending"].get(asset_id)

    def set_pending(self, asset_id: str, reason: str,
                    path: Optional[str] = None) -> None:
        if reason not in _PENDING_REASONS:
            raise ValueError(f"Unknown pending reason {reason!r}")
        self._state["pending"][asset_id] = {"reason": reason, "path": path}
        self._changed_pending.add(asset_id)

    def clear_pending(self, asset_id: str) -> None:
        if self._state["pending"].pop(asset_id, None) is not None:
            self._changed_pending.add(asset_id)

    def get_asset_metadata(self, asset_id: str) -> Optional[Dict[str, Any]]:
        return self._state["asset_metadata"].get(asset_id)

    def get_written_metadata(self, asset_id: str) -> Dict[str, Any]:
        """Return what was last really written to the asset's file.

        Differs from get_asset_metadata() for a file that was skipped as
        unwriteable: diffing against its skipped values would leave them out
        of the file for good once it can be written.
        """
        entry = self.get_asset_metadata(asset_id) or {}
        if UNWRITTEN_KEY in entry:
            return entry.get(WRITTEN_KEY) or {}
        return entry

    def set_unwritten(self, asset_id: str, metadata: Dict[str, Any],
                      signature: Optional[list]) -> None:
        """Record that *metadata* could not be put in the file as it is now."""
        written = {k: v for k, v in self.get_written_metadata(asset_id).items()
                   if k != NOT_FOUND_KEY}
        self.set_asset_metadata(asset_id, {
            **metadata, UNWRITTEN_KEY: signature, WRITTEN_KEY: written or None})

    def set_file_signature(self, asset_id: str, signature: list) -> None:
        """Record what the asset's file looks like now."""
        self.set_asset_metadata(asset_id, {
            **(self.get_asset_metadata(asset_id) or {}), FILE_KEY: signature})

    def mark_not_found(self, asset_id: str) -> None:
        """Remember that Immich no longer has the asset, keeping its history
        so our keywords can still be managed if it comes back."""
        entry = self.get_asset_metadata(asset_id) or {}
        self.set_asset_metadata(asset_id, {**entry, NOT_FOUND_KEY: True})

    def clear_not_found(self, asset_id: str) -> None:
        """The asset is back: forget the marker (and an entry that held only it)."""
        entry = self.get_asset_metadata(asset_id) or {}
        if entry.pop(NOT_FOUND_KEY, None):
            self._changed_assets.add(asset_id)
            if not entry:
                self._state["asset_metadata"].pop(asset_id, None)

    def get_asset_ids(self) -> Set[str]:
        """Return IDs currently represented in the cache."""
        return set(self._state["asset_metadata"].keys())

    def set_asset_metadata(self, asset_id: str, metadata: Dict[str, Any]) -> None:
        self._state["asset_metadata"][asset_id] = copy.deepcopy(metadata)
        self._changed_assets.add(asset_id)

    def remove_asset_metadata(self, asset_id: str) -> None:
        if self._state["asset_metadata"].pop(asset_id, None) is not None:
            self._changed_assets.add(asset_id)
        self.clear_pending(asset_id)

    def prune_assets(self, known_ids: Set[str]) -> int:
        """Remove cached IDs absent from a *complete* library inventory.

        Do not call this with the results of an incremental search: those results
        are not a complete inventory. The sync engine intentionally does not
        prune automatically for that reason.
        """
        current_ids = self.get_asset_ids()
        stale_ids = current_ids - known_ids
        for asset_id in stale_ids:
            self.remove_asset_metadata(asset_id)
        if stale_ids:
            logger.info("Pruned %d stale asset entries from state", len(stale_ids))
        return len(stale_ids)

    def has_metadata_changed(
        self, asset_id: str, new_metadata: Dict[str, Any]
    ) -> bool:
        previous = self.get_asset_metadata(asset_id)
        if previous is None:
            return True

        fields = (
            "albums",
            "is_favorite",
            "description",
            "latitude",
            "longitude",
            "date_time",
            "original_path",
        )
        for field in fields:
            old_value = previous.get(field)
            new_value = new_metadata.get(field)
            if field == "albums":
                if sorted(old_value or []) != sorted(new_value or []):
                    return True
            elif old_value != new_value:
                return True

        # Faces are compared only when the caller fetched them
        # (ENCODE_FACES=1). None means "not fetched", so turning face
        # encoding off never makes assets look changed. Only the named
        # people count, matching what ExifWriter writes.
        new_faces = new_metadata.get("faces")
        if new_faces is not None:
            if face_names(previous.get("faces")) != face_names(new_faces):
                return True
        return False

    def update_stats(
        self,
        total_synced_delta: int = 0,
        duration: float = 0.0,
        errors_delta: int = 0,
    ) -> None:
        stats = self._state["stats"]
        stats["total_synced"] += total_synced_delta
        stats["last_sync_duration"] = duration
        stats["errors"] += errors_delta

    def get_stats(self) -> Dict[str, Any]:
        return copy.deepcopy(self._state["stats"])
