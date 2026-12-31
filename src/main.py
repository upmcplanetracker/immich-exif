import errno
import fcntl
import glob
import json
import logging
import logging.handlers
import os
import re
import signal
import sys
import threading
import time
import traceback
from typing import IO, List, Mapping, Optional

from . import __version__
from .config import Config
from .exif_writer import ExifWriter
from .health import Health, health_file
from .heartbeat import Heartbeat, format_time
from .http_safety import RedactingFormatter, redact
from .immich_client import ImmichApiClient, SyncInterrupted
from .state_manager import (
    StateLoadError,
    StateManager,
    database_path,
    file_exists,
)
from .sync_engine import SETTLE_SECONDS, SyncEngine

# Rotate the log file instead of letting it grow without bound.
LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUP_COUNT = 5

# Immich user IDs are UUIDs. They become part of a file name, so anything
# else from the API is refused rather than used as a path.
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


def setup_logging(config: Config) -> logging.Logger:
    log_to_file = config.log_to_file

    fmt = '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    level = getattr(logging, config.log_level.upper())
    formatter = RedactingFormatter(fmt, config.immich_api_keys)

    console = logging.StreamHandler()
    console.setLevel(level)
    console.setFormatter(formatter)

    root = logging.getLogger()
    root.setLevel(level)
    for handler in list(root.handlers):
        root.removeHandler(handler)

    if log_to_file:
        log_dir = os.path.dirname(config.log_file)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)

        file_handler = logging.handlers.RotatingFileHandler(
            config.log_file, maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT, encoding='utf-8')
        file_handler.setLevel(level)
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
    else:
        # Console-only logging: no file or log-directory is created.
        root.addHandler(console)

    # Also retain console output when file logging is enabled.
    if log_to_file:
        root.addHandler(console)

    return logging.getLogger(__name__)


# Settings that older versions read and this one ignores, with the reason.
_REMOVED_SETTINGS = {
    "CHECKSUM_REPAIR": (
        "CHECKSUM_REPAIR is no longer supported and is ignored. It set Immich's "
        "stored checksums to the edited files, which makes phone apps think "
        "those photos were never backed up and upload them again."
    ),
    "DB_*": (
        "DB_* settings are no longer used: immich-exif no longer connects to "
        "Immich's database. You can remove DB_USERNAME, DB_PASSWORD, "
        "DB_HOSTNAME, DB_DATABASE_NAME and DB_PORT."
    ),
}


def removed_setting_warnings(environ: Mapping[str, str]) -> List[str]:
    """Return one warning per removed setting that is still configured.

    CHECKSUM_REPAIR only warns when it is turned on; DB_PASSWORD stands for
    the whole group of database settings.
    """
    warnings: List[str] = []
    repair = environ.get("CHECKSUM_REPAIR", "").strip().lower()
    if repair in {"1", "true", "yes", "on"}:
        warnings.append(_REMOVED_SETTINGS["CHECKSUM_REPAIR"])
    if environ.get("DB_PASSWORD"):
        warnings.append(_REMOVED_SETTINGS["DB_*"])
    return warnings


def _state_path_for_account(base_path: str, account_number: int) -> str:
    """Positional state path used before state files were keyed by user."""
    if account_number == 1:
        return base_path
    root, extension = os.path.splitext(base_path)
    return f"{root}.account-{account_number}{extension or '.json'}"


def _state_path_for_owner(base_path: str, owner_id: str) -> str:
    """State path for one Immich user: <root>.user-<owner_id><ext>.

    Keyed by user, not by the key's position in IMMICH_API_KEYS, so
    reordering, adding or removing keys never hands one user's state to
    another (which forced a full re-sync and lost keyword tracking).
    """
    if not _SAFE_ID_RE.match(owner_id):
        raise ValueError(f"Refusing unexpected Immich user ID {owner_id!r}")
    root, extension = os.path.splitext(base_path)
    return f"{root}.user-{owner_id}{extension or '.json'}"


def _stored_owner(path: str) -> Optional[str]:
    """Return the owner_id recorded in a state file.

    Returns "" when the file records no owner (pre-owner-scoping), and None
    when it is missing or not valid state (never migrated).

    Raises:
        StateLoadError: it could not be read. Treating that as missing would
            start this user from empty state and never migrate the file.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (FileNotFoundError, ValueError):
        return None
    except OSError as exc:
        raise StateLoadError(f"Could not read state file {path}: {exc}") from exc
    if not isinstance(data, dict):
        return None
    owner = data.get("owner_id")
    return owner if isinstance(owner, str) and owner else ""


def resolve_state_path(base_path: str, owner_id: str, account_number: int,
                       dry_run: bool, logger: logging.Logger,
                       sidecar: bool = False) -> str:
    """Return this user's state file, migrating a positional one once.

    A positional file (sync_state.json, sync_state.account-N.json) is
    adopted if it records this user, or if it records no user and sits at
    this key's position (the pre-owner-scoping layout). It is renamed, so
    the next run finds it by user. In dry-run nothing is renamed; the old
    file is read in place.

    Sidecars have state of their own: what is in the photos says nothing about
    what is in the .xmp files, and each picks up where it was on switching.
    """
    target = _state_path_for_owner(base_path, owner_id)
    if sidecar:
        root, extension = os.path.splitext(target)
        return f"{root}.sidecar{extension}"
    if file_exists(target) or file_exists(database_path(target)):
        return target

    root, extension = os.path.splitext(base_path)
    legacy = [base_path] + sorted(
        glob.glob(f"{glob.escape(root)}.account-*{extension or '.json'}"))
    source = next(
        (p for p in legacy if os.path.exists(p) and _stored_owner(p) == owner_id),
        None,
    )
    if source is None:
        positional = _state_path_for_account(base_path, account_number)
        if os.path.exists(positional) and _stored_owner(positional) == "":
            source = positional
    if source is None:
        return target

    if dry_run:
        logger.info("DRY RUN: would rename state file %s -> %s", source, target)
        return source
    os.rename(source, target)
    logger.info("Migrated state file %s -> %s (state files are now keyed by "
                "Immich user)", source, target)
    return target


def lock_state(base_path: str, logger: logging.Logger) -> Optional[IO[str]]:
    """Take the single-instance lock for this state folder.

    Two containers sharing a state folder would overwrite each other's state
    and delete each other's temp files in the middle of a write. The kernel
    drops the lock when the process ends, however it ends.

    Returns:
        The open lock file (keep it), or None where the filesystem has no locks.

    Raises:
        RuntimeError: another instance holds the lock.
    """
    os.makedirs(os.path.dirname(base_path) or ".", exist_ok=True)
    handle = open(base_path + ".lock", "a", encoding="utf-8")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        if exc.errno in (errno.EWOULDBLOCK, errno.EACCES):
            raise RuntimeError(
                f"Another immich-exif is already using {base_path}") from exc
        logger.warning("No file locking on the state folder (%s); make sure "
                       "only one immich-exif uses it", exc)
        return None
    return handle


def remove_stale_state_temps(base_path: str, logger: logging.Logger) -> None:
    """Delete temp files left in the state folder by a killed save."""
    state_dir = os.path.dirname(base_path) or "."
    for path in glob.glob(os.path.join(glob.escape(state_dir), ".sync-state-*.tmp")):
        try:
            os.unlink(path)
            logger.info("Removed leftover temp state file %s", path)
        except OSError as exc:
            logger.warning("Could not remove leftover temp file %s: %s", path, exc)


def main() -> int:
    """Run the sync loop. Returns the process exit code (1 on fatal error)."""
    logger = None
    exif_writer = None
    heartbeat = None
    state_lock = None
    exit_code = 0
    stop_event = threading.Event()

    def _on_signal(signum, _frame):
        name = signal.Signals(signum).name
        if logger:
            logger.info("Received %s; stopping after the current asset/account", name)
        stop_event.set()

    try:
        config = Config()
        logger = setup_logging(config)
        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)

        api_keys = config.immich_api_keys
        logger.info("=" * 60)
        logger.info("Immich EXIF Writer %s starting", __version__)
        logger.info("URL: %s", config.immich_url)
        if config.path_mappings:
            logger.info(
                "Path mappings: %s",
                ", ".join(f"{src} -> {dst}" for src, dst in config.path_mappings),
            )
        else:
            logger.info("Path mappings: none (using direct Immich paths)")
        logger.info("Sync interval: %ds", config.sync_interval)
        logger.info("Immich accounts configured: %d", len(api_keys))
        logger.info("Base state file: %s", config.state_file)
        logger.info(
            "Dry run: %s   Keep backups: %s   Encode faces: %s   XMP sidecars: %s",
            config.dry_run, config.keep_backups, config.encode_faces,
            config.xmp_sidecar,
        )
        logger.info("Full scan interval: %s", f"{config.full_scan_interval}s"
                    if config.full_scan_interval else "never")
        for message in removed_setting_warnings(os.environ):
            logger.warning(message)
        logger.info("=" * 60)

        if not config.dry_run:
            state_lock = lock_state(config.state_file, logger)
            remove_stale_state_temps(config.state_file, logger)
        exif_writer = ExifWriter(
            dry_run=config.dry_run,
            keep_backups=config.keep_backups,
            encode_faces=config.encode_faces,
            sidecar=config.xmp_sidecar,
            keep_keywords=config.keep_keywords,
        )
        logger.info("ExifTool %s", exif_writer.check_exiftool())
        health = Health(health_file())
        run_number = 0
        heartbeat = Heartbeat()
        heartbeat.start()

        while not stop_event.is_set():
            run_number += 1
            cycle_start = time.time()
            cycle_processed = 0
            cycle_errors = 0
            heartbeat.running(run_number)
            health.cycle_started()

            logger.info("-" * 60)
            logger.info(
                "Starting sync cycle #%d for %d account(s)",
                run_number,
                len(api_keys),
            )

            synced_owners: set[str] = set()
            covered_accounts = 0  # synced, or a second key of one that was

            # Each key is a separate user identity, not a failover credential.
            for account_number, api_key in enumerate(api_keys, start=1):
                if stop_event.is_set():
                    break

                state_path = None
                account_name = f'account-{account_number}'
                client = None
                engine = None

                try:
                    # Pass exactly one key to this account's client.
                    client = ImmichApiClient(
                        config.immich_url, [api_key], stop_event=stop_event)

                    # Resolve the Immich display name for this key once up front
                    # so every subsequent log line identifies the account by name
                    # rather than a positional index.
                    # The user ID decides which files this key may write
                    # and which state file it uses, so without it the
                    # account is skipped.
                    try:
                        user_info = client.get_current_user()
                    except SyncInterrupted:
                        break
                    except Exception as exc:
                        logger.error(
                            "Account %d: could not look up "
                            "its Immich user (%s). The key needs the user.read "
                            "permission. Skipping this account this cycle.",
                            account_number, exc,
                        )
                        cycle_errors += 1
                        continue
                    owner_id = (user_info or {}).get('id')
                    if not isinstance(owner_id, str) or not owner_id:
                        logger.error(
                            "Account %d: Immich returned no user ID; skipping "
                            "this account this cycle", account_number)
                        cycle_errors += 1
                        continue
                    account_name = (
                        user_info.get('name')
                        or user_info.get('email')
                        or account_name
                    )
                    if owner_id in synced_owners:
                        logger.warning(
                            "Account %d/%d [%s]: another key already synced this "
                            "user; remove the extra key",
                            account_number, len(api_keys), account_name)
                        covered_accounts += 1
                        continue
                    state_path = resolve_state_path(
                        config.state_file, owner_id, account_number,
                        config.dry_run, logger, config.xmp_sidecar,
                    )

                    logger.info(
                        "Account %d/%d [%s] starting (state=%s)",
                        account_number,
                        len(api_keys),
                        account_name,
                        state_path,
                    )

                    try:
                        state_manager = StateManager(
                            state_file_path=state_path, dry_run=config.dry_run)
                    except StateLoadError as exc:
                        logger.error(
                            "Account %d/%d [%s]: %s. Skipping this account "
                            "rather than overwriting its state; fix the file's "
                            "permissions or storage.",
                            account_number, len(api_keys), account_name, exc,
                        )
                        cycle_errors += 1
                        continue
                    engine = SyncEngine(
                        client,
                        exif_writer,
                        state_manager,
                        path_mappings=config.path_mappings,
                        owner_id=owner_id,
                        full_scan_interval=config.full_scan_interval,
                        on_progress=health.progress,
                        settle_seconds=SETTLE_SECONDS,
                    )

                    account_start = time.time()
                    processed, errors = engine.run_sync(stop_event=stop_event)
                    synced_owners.add(owner_id)
                    covered_accounts += engine.completed
                    duration = time.time() - account_start

                    state_manager.update_stats(
                        total_synced_delta=processed,
                        duration=duration,
                        errors_delta=errors,
                    )
                    try:
                        state_manager.save()
                    except Exception as exc:
                        logger.error(
                            "State save failed for account %d [%s]: %s",
                            account_number,
                            account_name,
                            exc,
                        )
                        errors += 1

                    cycle_processed += processed
                    cycle_errors += errors
                    logger.info(
                        "Account %d/%d [%s] complete: %d processed, %d errors, %.1fs",
                        account_number,
                        len(api_keys),
                        account_name,
                        processed,
                        errors,
                        duration,
                    )

                except Exception as exc:
                    cycle_errors += 1
                    logger.error(
                        "Account %d/%d [%s] failed: %s",
                        account_number,
                        len(api_keys),
                        account_name,
                        exc,
                    )
                    logger.error(traceback.format_exc())
                    # A failed account must not prevent the next account syncing.
                finally:
                    if engine is not None:
                        engine.close()
                    if client is not None:
                        try:
                            client.close()
                        except Exception:
                            logger.exception(
                                "Could not close account %d client",
                                account_number,
                            )

            logger.info(
                "SYNC CYCLE #%d COMPLETE: %d processed, %d errors, %.1fs",
                run_number,
                cycle_processed,
                cycle_errors,
                time.time() - cycle_start,
            )

            if stop_event.is_set():
                break
            health.cycle_finished(
                covered_accounts == len(api_keys), config.sync_interval)
            next_run = time.time() + config.sync_interval
            heartbeat.waiting(next_run)
            logger.info("Next full account cycle at %s", format_time(next_run))
            stop_event.wait(config.sync_interval)

    except Exception as exc:
        # Non-zero so systemd (Restart=on-failure) and `podman ps` see it.
        exit_code = 1
        if logger:
            logger.error("Fatal error: %s", exc)
            logger.error(traceback.format_exc())
        else:
            # No logger yet, and the message can quote IMMICH_URL.
            print(redact(f"Fatal error during startup: {exc}\n{traceback.format_exc()}"),
                  file=sys.stderr)
    finally:
        if heartbeat is not None:
            heartbeat.stop()
        if exif_writer is not None:
            try:
                exif_writer.close()
            except Exception:
                pass
        if state_lock is not None:
            state_lock.close()
        if logger:
            logger.info("Shutdown complete")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
