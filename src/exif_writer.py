# EXIF writer using a persistent ExifTool subprocess.
#
# SAFETY-RELEVANT BEHAVIOR:
#   * EXIF_DRY_RUN=1 (default 0) — log every intended command, write nothing.
#   * EXIF_KEEP_BACKUPS=1 (default 1) — retain a <file>_original backup. It is
#     made as a hard link before ExifTool runs, so the photo is never absent
#     from its own path (ExifTool's own backup renames it away first).
#   * A write is flushed to disk before it is reported as done, so the state
#     file can't outlive it in a power cut.
#   * Keywords: only keywords that are BOTH on disk AND in
#     previous_metadata['albums'] are removable. Anything else is preserved.
#   * ExifTool drops tags a format can't hold without an error, so each format
#     gets tags it can store: album keywords go to XMP:Subject where IPTC is
#     not possible (HEIC, AVIF, WebP, GIF, JXL, CR3, videos), video favorites
#     to XMP:Rating, video GPS to QuickTime:GPSCoordinates.
#   * XMP_SIDECAR=1 (default 0) — write '<file>.xmp' next to each photo instead
#     and never open the photo for writing.
#   * GPS: written with abs(value) + explicit N/S/E/W Ref tags.
#   * Dates: ISO 8601 is normalized to EXIF 'YYYY:MM:DD HH:MM:SS'. Photos keep
#     their local wall clock plus OffsetTime*; QuickTime dates are written
#     in UTC, as the QuickTime spec requires.
#   * JPEG data stored under a HEIC-family extension is staged as a .jpg
#     during metadata writes, then atomically put back under its original name.
#   * Non-.webp files containing RIFF/WebP data are skipped with a warning.
#   * Format mismatches or corrupt file headers rejected by ExifTool are
#     reported as skipped-unwriteable so they do not stall sync progress.
#   * A pass that ExifTool reports as "unchanged" (the values were already
#     there) counts as done; the next pass still runs.
#   * ExifTool dying or hanging mid-command raises instead of blocking; the
#     process is replaced for the next file.
#   * If the current keywords/names cannot be read from the file, the write
#     fails (and is retried) instead of guessing; adds are idempotent.
#   * Immich's stored checksum is never touched. It must keep matching the
#     file as uploaded, or phone apps stop recognising the photo as backed up
#     and upload it again (see README, "Why Immich's checksum is left alone").
#   * Faces (ENCODE_FACES=1, default 0): only XMP:PersonInImage is written.
#     MWG RegionInfo is never written or cleared — a half-cleared RegionInfo
#     crashes Immich's AssetExtractMetadata job (hasTaggedFaces).
import logging
import os
import select
import shutil
import tempfile
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from exiftool import ExifToolHelper
from exiftool import exiftool as _exiftool_module
from exiftool.exceptions import ExifToolExecuteError

from .config import env_bool as _env_bool
from .face_fetcher import face_names


logger = logging.getLogger(__name__)


PHOTO_EXTENSIONS = {
    '.jpg', '.jpeg', '.jpe',
    '.png',
    '.gif',
    '.webp',
    '.tiff', '.tif',
    '.heic', '.heif', '.hif',
    '.avif',
    '.jxl',
    '.dng',
    '.cr2', '.cr3',
    '.nef', '.nrw',
    '.arw', '.sr2',
    '.rw2',
    '.orf', '.ori',
    '.raf',
    '.pef',
    '.srw',
    '.x3f',
    '.erf',
    '.mef',
    '.mos',
    '.mrw',
    '.rwl',
    '.iiq',
    '.gpr',
    '.psd',
}

READ_ONLY_VIDEO_EXTENSIONS = {
    '.mkv',
    '.webm',
    '.avi',
    '.mpg',
    '.mpeg',
    '.m2ts',
    '.mts',
    '.ts',
}

VIDEO_EXTENSIONS = {
    '.mp4',
    '.mov', '.qt',
    '.m4v', '.m4a',
    '.3gp', '.3gpp',
    '.3g2', '.3gp2',
    *READ_ONLY_VIDEO_EXTENSIONS,
}

HEIC_FAMILY_EXTENSIONS = {'.heic', '.heif', '.hif'}

# Photo formats ExifTool can't store IPTC in. It reports success anyway, so
# keywords for these go to XMP:Subject.
NO_IPTC_EXTENSIONS = HEIC_FAMILY_EXTENSIONS | {
    '.avif', '.webp', '.gif', '.jxl', '.cr3', '.xmp',
}

# Formats that hold XMP but no EXIF: GPS and dates go to XMP too.
XMP_ONLY_EXTENSIONS = {'.gif', '.xmp'}

# Same name Immich, digiKam and darktable use.
SIDECAR_SUFFIX = '.xmp'
_EMPTY_SIDECAR = """<?xpacket begin='\ufeff' id='W5M0MpCehiHzreSzNTczkc9d'?>
<x:xmpmeta xmlns:x='adobe:ns:meta/'>
<rdf:RDF xmlns:rdf='http://www.w3.org/1999/02/22-rdf-syntax-ns#'>
</rdf:RDF>
</x:xmpmeta>
<?xpacket end='w'?>"""
# Written to x:xmptk of sidecars we create. Any other program that edits one
# puts its own name there, and from then on the file is treated as theirs.
SIDECAR_TOOLKIT = 'immich-exif'

# About 55 m. Coordinates this close to those in a video are the same place.
SAME_PLACE_DEGREES = 0.0005

# Give up on an ExifTool command after this long without any output. Large
# videos on slow storage are silent for many minutes, so this is generous.
EXIFTOOL_IDLE_TIMEOUT_SECONDS = 3600.0

# ExifTool writes to '<file>_exiftool_tmp' and refuses to start if one is
# already there. One older than this was left by a killed run.
STALE_EXIFTOOL_TMP_SECONDS = 600


class KeywordReadError(Exception):
    """The current list-tag values could not be read from a file."""


class ExifToolProcessError(Exception):
    """The ExifTool process died or stopped answering mid-command."""


def _read_until(fd: int, b_endswith: bytes, block_size: int) -> bytes:
    """Read *fd* until the data ends with *b_endswith* (ignoring whitespace).

    Replaces PyExifTool's reader, which never checks for end-of-file: when
    ExifTool is killed (out of memory, for example) it spins forever at 100%
    CPU and the sync never continues.

    Raises:
        ExifToolProcessError: end-of-file, or no output for
            EXIFTOOL_IDLE_TIMEOUT_SECONDS.
    """
    data = bytearray()
    tail = len(b_endswith) + 4
    while not bytes(data[-tail:]).strip().endswith(b_endswith):
        ready, _, _ = select.select([fd], [], [], EXIFTOOL_IDLE_TIMEOUT_SECONDS)
        if not ready:
            raise ExifToolProcessError(
                f"no output from ExifTool for {EXIFTOOL_IDLE_TIMEOUT_SECONDS:.0f}s")
        chunk = os.read(fd, block_size)
        if not chunk:
            raise ExifToolProcessError("ExifTool exited unexpectedly")
        data += chunk
    return bytes(data)


# PyExifTool offers no hook for this. tests/test_boundaries_2.py kills a real
# ExifTool process, so an upgrade that renames the function fails CI.
_exiftool_module._read_fd_endswith = _read_until


def _fsync_file(path: str) -> None:
    """Flush *path*'s data to disk. Raises OSError on failure."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path: str) -> None:
    """Flush a directory entry change (rename) to disk; best effort."""
    try:
        fd = os.open(path or '.', os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_copy(src: str, dst: str) -> None:
    """Copy *src* to *dst* so *dst* is either absent or complete.

    A plain copy interrupted part-way leaves a truncated *dst*; for the
    ``_original`` backup that truncated file would then be kept forever as
    "the original".
    """
    directory = os.path.dirname(dst) or '.'
    fd, tmp = tempfile.mkstemp(
        prefix='.' + os.path.basename(dst) + '.', suffix='.part', dir=directory)
    os.close(fd)
    try:
        shutil.copy2(src, tmp)
        _fsync_file(tmp)
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _fsync_dir(directory)


def _ensure_backup(file_path: str) -> bool:
    """Make sure '<file>_original' exists; never replace an existing one.

    A hard link is instant, takes no space until the photo is rewritten, and
    leaves the photo in place. Filesystems without hard links get a copy.

    Returns:
        True if this call created the backup.
    """
    backup_path = file_path + '_original'
    try:
        os.link(file_path, backup_path)
    except FileExistsError:
        logger.debug("Keeping existing backup: %s", backup_path)
        return False
    except OSError as e:
        # lstat, not exists(): exists() answers False on an I/O error, which
        # would replace the one true original.
        try:
            os.lstat(backup_path)
            return False
        except FileNotFoundError:
            pass
        logger.debug("Hard link not possible for %s (%s); copying", file_path, e)
        _atomic_copy(file_path, backup_path)
    else:
        _fsync_dir(os.path.dirname(backup_path))
    logger.info("Original file backup created: %s", backup_path)
    return True


def _is_own_sidecar(path: str) -> bool:
    """True if we made this sidecar and nothing else has edited it since."""
    try:
        with open(path, 'rb') as handle:
            head = handle.read(1024)
    except OSError:
        return False
    return f"x:xmptk='{SIDECAR_TOOLKIT}'".encode() in head


def _is_readable(path: str) -> bool:
    """Read *path* to the end; False on any I/O error.

    Tells a damaged file (ExifTool will never write it) from storage that is
    failing right now (retry later).
    """
    try:
        with open(path, 'rb') as handle:
            while handle.read(1024 * 1024):
                pass
    except OSError as e:
        logger.warning("Could not read %s: %s", path, e)
        return False
    return True


def recover_interrupted_write(file_path: str) -> bool:
    """Put back a photo that a killed ExifTool left without its own name.

    ExifTool's own backup mode (used by v1.2.0 and earlier) renames the photo to
    '<file>_original' and then its temp file to '<file>'. Killed in between,
    both side files exist and the photo is gone from its path. Only that exact
    combination is touched: a backup alone means the photo was deleted.

    Returns:
        True if *file_path* was restored. The backup is kept.
    """
    original, tmp = file_path + '_original', file_path + '_exiftool_tmp'
    if os.path.lexists(file_path) or not (
            os.path.isfile(original) and os.path.isfile(tmp)):
        return False
    try:
        try:
            os.link(original, file_path)
        except FileExistsError:
            return True
        except OSError:
            _atomic_copy(original, file_path)
        os.unlink(tmp)
    except OSError as e:
        logger.error("Could not restore %s from its backup: %s", file_path, e)
        return os.path.isfile(file_path)
    logger.warning("Restored %s from its _original backup after an "
                   "interrupted write", file_path)
    return True


class ExifWriter:
    def __init__(self, dry_run: Optional[bool] = None,
                 keep_backups: Optional[bool] = None,
                 encode_faces: Optional[bool] = None,
                 sidecar: Optional[bool] = None):
        self._dry_run = (_env_bool('EXIF_DRY_RUN', False)
                         if dry_run is None else dry_run)
        self._keep_backups = (_env_bool('EXIF_KEEP_BACKUPS', True)
                              if keep_backups is None else keep_backups)
        # ENCODE_FACES defaults to 0 (disabled) — opt-in to avoid unexpected
        # writes for users who haven't fetched face data yet.
        self._encode_faces = (_env_bool('ENCODE_FACES', False)
                              if encode_faces is None else encode_faces)
        self._sidecar = (_env_bool('XMP_SIDECAR', False)
                         if sidecar is None else sidecar)
        self._et: Optional[ExifToolHelper] = None
        self.last_write_skipped_format: bool = False
        # True only when the most recent write_metadata() call changed the
        # bytes of the target file.
        self.last_write_modified_file: bool = False
        # Internal: whether the last _perform_write_passes() run changed the
        # file it was given (which may be a staging copy, not the original).
        self._last_passes_modified: bool = False
        # Extra arguments for every write command.
        self._write_args: List[str] = []
        if self._dry_run:
            logger.warning(
                "ExifWriter running in DRY-RUN mode — no files will be modified.")
        elif self._sidecar:
            logger.info("ExifWriter: writing .xmp sidecars; photos and videos "
                        "are never modified")
        elif not self._keep_backups:
            logger.warning(
                "ExifWriter running WITHOUT backups — originals will be "
                "overwritten after successful staged writes.")
        if self._encode_faces:
            logger.info("ExifWriter: face encoding enabled (ENCODE_FACES=1)")

    @property
    def dry_run(self) -> bool:
        return self._dry_run

    @property
    def keep_backups(self) -> bool:
        return self._keep_backups

    @property
    def encode_faces(self) -> bool:
        return self._encode_faces

    @property
    def sidecar(self) -> bool:
        return self._sidecar

    def target_path(self, file_path: str) -> str:
        """The file that receives *file_path*'s metadata."""
        return file_path + SIDECAR_SUFFIX if self._sidecar else file_path

    # ----- lifecycle -----
    def _get_et(self) -> ExifToolHelper:
        if self._et is None:
            self._et = ExifToolHelper(
                common_args=['-m', '-charset', 'iptc=UTF8'])
        return self._et

    def close(self) -> None:
        if self._et is not None:
            try:
                self._et.terminate()
            except Exception as e:
                logger.debug("ExifTool terminate failed: %s", e)
            self._et = None

    def _discard_et(self) -> None:
        """Kill the current ExifTool process; the next command starts a new one.

        Used after it died or lost sync, when a polite terminate() could
        block on a process that no longer answers.
        """
        et, self._et = self._et, None
        process = getattr(et, '_process', None)
        if process is None:
            return
        try:
            process.kill()
            process.wait(timeout=5)
        except Exception as e:
            logger.debug("Killing ExifTool failed: %s", e)
        for pipe in (process.stdin, process.stdout, process.stderr):
            try:
                pipe.close()
            except OSError:
                pass  # stdin may still hold a command for the dead process
        # Stops PyExifTool's destructor from talking to the dead process.
        et._running = False

    # ----- public API -----
    @staticmethod
    def is_supported_file(file_path: str) -> bool:
        if not os.path.exists(file_path):
            return False
        ext = os.path.splitext(file_path.lower())[1]
        return ext in PHOTO_EXTENSIONS or ext in VIDEO_EXTENSIONS

    @staticmethod
    def is_video(file_path: str) -> bool:
        return os.path.splitext(file_path.lower())[1] in VIDEO_EXTENSIONS

    @staticmethod
    def is_read_only_video(file_path: str) -> bool:
        return os.path.splitext(file_path.lower())[1] in READ_ONLY_VIDEO_EXTENSIONS

    @staticmethod
    def is_mislabeled_webp(file_path: str) -> bool:
        """Return True if a non-.webp file actually contains a RIFF/WebP container."""
        ext = os.path.splitext(file_path.lower())[1]
        if ext == '.webp':
            return False
        try:
            with open(file_path, 'rb') as f:
                header = f.read(12)
            return (
                len(header) >= 12
                and header[:4] == b'RIFF'
                and header[8:12] == b'WEBP'
            )
        except OSError as e:
            logger.warning("Could not inspect file header for %s: %s", file_path, e)
            return False

    @staticmethod
    def _is_jpeg_content(file_path: str) -> bool:
        """Identify JPEG data by its file signature, independent of extension."""
        try:
            with open(file_path, 'rb') as image_file:
                return image_file.read(3) == b'\xff\xd8\xff'
        except OSError as e:
            logger.warning("Could not inspect image signature for %s: %s",
                           file_path, e)
            return False

    def _needs_jpeg_extension_override(self, file_path: str) -> bool:
        ext = os.path.splitext(file_path.lower())[1]
        return (
            ext in HEIC_FAMILY_EXTENSIONS
            and self._is_jpeg_content(file_path)
        )

    @staticmethod
    def _is_format_or_structure_rejection(stderr_text: Optional[str]) -> bool:
        """Detect ExifTool errors caused by mislabeled formats or corrupt headers.

        Covers both hard format mismatches (wrong magic bytes, unknown type) and
        structural corruption that ExifTool cannot repair: truncated IFD/directory
        chains, unreadable image data blocks, etc.  Any match here causes the file
        to be skipped rather than logged as an actionable ERROR.
        """
        if not stderr_text:
            return False
        lower = stderr_text.lower()
        markers = (
            'not a valid ',
            'looks more like a ',
            'bad format ',
            'format error in file',
            'file format error',
            'file is empty',
            'error reading file',
            # ExifTool emits "Error reading image data" for corrupt TIFF/JPEG blobs
            'error reading image data',
            'unknown file type',
            'corrupt ',
            'corrupted ',
            # Truncated IFD chains (e.g. "Truncated ExifIFD directory")
            'truncated ',
        )
        return any(marker in lower for marker in markers)

    @classmethod
    def _is_permanent_rejection(cls, file_path: str,
                                stderr_text: Optional[str]) -> bool:
        """True if the file itself is bad, rather than the disk under it."""
        return (cls._is_format_or_structure_rejection(stderr_text)
                and _is_readable(file_path))

    @staticmethod
    def _is_unchanged_without_error(
        result: Optional[str], stderr_text: Optional[str]
    ) -> bool:
        """Return True when ExifTool reports 0 updated / unchanged with no error.

        Warnings don't count as errors: running the same command again would
        give the same answer, so retrying forever gains nothing.
        """
        if stderr_text and any(line.strip().lower().startswith('error')
                               for line in stderr_text.splitlines()):
            return False
        if not result or not isinstance(result, str):
            return False
        lower = result.lower()
        return '0 image files updated' in lower and 'unchanged' in lower

    @staticmethod
    def _log_write_warnings(file_path: str, stderr_text: Any) -> None:
        """Log warnings from a command that succeeded.

        ExifTool skips a tag it can't write (bad value, wrong format), writes
        the rest and exits 0, so this is the only trace of the lost tag.
        """
        lines = [line.strip() for line in str(stderr_text or '').splitlines()
                 if line.strip() and '[minor]' not in line.lower()]
        if lines:
            logger.warning("ExifTool warning for %s: %s", file_path, ' | '.join(lines))

    def write_metadata(self, file_path: str, metadata: Dict[str, Any],
                       previous_metadata: Optional[Dict[str, Any]] = None) -> bool:
        self.last_write_skipped_format = False
        self.last_write_modified_file = False

        if self._sidecar:
            return self._write_sidecar(file_path, metadata, previous_metadata or {})

        if not self.is_supported_file(file_path):
            # Unsupported extension (e.g. .bmp) — not an error, just a skip.
            # Set the flag so callers (sync_engine) can distinguish "skipped
            # intentionally" from "tried and failed".
            self.last_write_skipped_format = True
            logger.debug("Unsupported file type, skipping: %s", file_path)
            return False

        if self.is_read_only_video(file_path):
            logger.info(
                "Metadata write skipped (read-only video container): %s",
                file_path,
            )
            return True

        if self.is_mislabeled_webp(file_path):
            logger.warning(
                "Metadata write skipped (RIFF/WebP file mislabeled as %s): %s",
                os.path.splitext(file_path)[1] or "<no ext>",
                file_path,
            )
            return True

        is_video_file = self.is_video(file_path)
        previous = previous_metadata or {}

        try:
            params = self._build_params(
                file_path, metadata, previous, is_video_file)
        except KeywordReadError as e:
            if self._is_permanent_rejection(
                    file_path, self._extract_stderr(e.__cause__)):
                self.last_write_skipped_format = True
                logger.warning("Skipping unreadable file %s: %s", file_path, e)
                return False
            # Without the file's current values, adds could duplicate and
            # removals would be skipped. Fail so the asset is retried.
            logger.error("Not writing %s: %s", file_path, e)
            return False
        tag_dict = self._build_tag_dict(metadata, previous, is_video_file)

        if not params and not tag_dict:
            logger.debug("No EXIF changes needed for %s", file_path)
            return True

        if self._dry_run:
            if params:
                logger.info("[DRY RUN] exiftool %s %s", params, file_path)
            if tag_dict:
                logger.info("[DRY RUN] exiftool set_tags %s %s", tag_dict, file_path)
            if self._needs_jpeg_extension_override(file_path):
                logger.info(
                    "[DRY RUN] Would stage JPEG content under a temporary .jpg "
                    "name while preserving original path: %s",
                    file_path,
                )
            return True

        if self._needs_jpeg_extension_override(file_path):
            return self._write_jpeg_with_extension_override(
                file_path, params, tag_dict
            )

        if not self._clear_stale_exiftool_tmp(file_path):
            return False

        return self._write_in_place(
            file_path, params, tag_dict, backup=self._keep_backups)

    def _write_sidecar(self, file_path: str, metadata: Dict[str, Any],
                       previous: Dict[str, Any]) -> bool:
        """Write to '<file>.xmp', creating it or adding to an existing one.

        An existing sidecar may be Immich's or a photo editor's: everything we
        didn't write stays, as it does inside photos, and it is backed up like
        a photo. Our own are not: they can be made again.
        """
        sidecar = self.target_path(file_path)
        is_new = not os.path.lexists(sidecar)
        if is_new:
            # Also after the photo was moved or the sidecar deleted: nothing
            # we wrote before is in this one.
            previous = {}
        elif not self._dry_run and not self._clear_stale_exiftool_tmp(sidecar):
            return False
        try:
            params = self._build_params(sidecar, metadata, previous, False)
        except KeywordReadError as e:
            if self._is_permanent_rejection(sidecar, self._extract_stderr(e.__cause__)):
                self.last_write_skipped_format = True
            logger.error("Not writing %s: %s", sidecar, e)
            return False
        tag_dict = self._build_tag_dict(metadata, previous, False, xmp_only=True)
        if not params and not tag_dict:
            return True
        if self._dry_run:
            logger.info("[DRY RUN] exiftool %s %s %s", params, tag_dict, sidecar)
            return True
        ours = is_new or _is_own_sidecar(sidecar)
        self._write_args = [f'-XMP-x:XMPToolkit={SIDECAR_TOOLKIT}'] if ours else []
        try:
            if is_new:
                return self._create_sidecar(file_path, sidecar, params, tag_dict)
            return self._write_in_place(
                sidecar, params, tag_dict, backup=self._keep_backups and not ours)
        finally:
            self._write_args = []

    def _create_sidecar(self, file_path: str, sidecar: str, params: List[str],
                        tag_dict: Dict[str, Any]) -> bool:
        """Make a sidecar that didn't exist, complete or not at all."""
        # Complete it under another name, so no half-made sidecar is ever seen.
        # Fixed name, for the reason given in _staging_path().
        directory, name = os.path.split(sidecar)
        staging = os.path.join(directory, f'.{name}.immich-exif-staging{SIDECAR_SUFFIX}')
        try:
            for leftover in (staging, staging + '_exiftool_tmp'):
                if os.path.lexists(leftover):
                    os.unlink(leftover)
            with open(staging, 'x', encoding='utf-8') as handle:
                handle.write(_EMPTY_SIDECAR)
            shutil.copymode(file_path, staging)
            if not self._perform_write_passes(
                    staging, params, tag_dict, force_overwrite=True):
                return False
            _fsync_file(staging)
            try:
                # Unlike a rename, fails if Immich made one in the meantime.
                os.link(staging, sidecar)
            except FileExistsError:
                logger.warning("%s appeared while writing it; will retry", sidecar)
                return False
            except OSError:
                os.rename(staging, sidecar)  # no hard links here
            _fsync_dir(directory)
            self.last_write_modified_file = True
            return True
        except OSError as e:
            logger.error("Could not create %s: %s", sidecar, e)
            return False
        finally:
            if os.path.lexists(staging):
                try:
                    os.unlink(staging)
                except OSError as e:
                    logger.warning("Could not remove %s: %s", staging, e)

    def _write_in_place(self, file_path: str, params: List[str],
                        tag_dict: Dict[str, Any], backup: bool) -> bool:
        """Back up *file_path* if asked to, edit it, and flush it to disk."""
        backup_created = False
        if backup:
            try:
                backup_created = _ensure_backup(file_path)
            except OSError as e:
                logger.error("Not writing %s: could not back it up: %s", file_path, e)
                return False

        ok = self._perform_write_passes(
            file_path, params, tag_dict, force_overwrite=True
        )
        # A failed second pass can follow a successful first pass, so the
        # file may have changed even when ok is False.
        self.last_write_modified_file = self._last_passes_modified

        if backup_created and not self._last_passes_modified:
            self._drop_unused_backup(file_path)
        if self._last_passes_modified:
            try:
                _fsync_file(file_path)
            except OSError as e:
                logger.error("Could not flush %s to disk: %s", file_path, e)
                return False
            _fsync_dir(os.path.dirname(file_path))
        return ok

    @staticmethod
    def _drop_unused_backup(file_path: str) -> None:
        """Remove a backup made for a write that then changed nothing.

        A hard-linked one is only removed while it is still the same file as
        the photo; anything else is kept.
        """
        backup_path = file_path + '_original'
        try:
            photo, backup = os.stat(file_path), os.stat(backup_path)
            if (photo.st_dev, photo.st_ino) == (backup.st_dev, backup.st_ino):
                os.unlink(backup_path)
        except OSError as e:
            logger.debug("Leaving backup %s: %s", backup_path, e)

    @staticmethod
    def _clear_stale_exiftool_tmp(file_path: str) -> bool:
        """Remove a '<file>_exiftool_tmp' left behind by a killed run.

        ExifTool refuses to write while that file exists, so a leftover one
        would fail every retry. A recent one may belong to a write still in
        progress elsewhere and is left alone (the write fails and is retried).

        Returns:
            True if the write can go ahead.
        """
        tmp_path = file_path + '_exiftool_tmp'
        try:
            age = time.time() - os.path.getmtime(tmp_path)
        except FileNotFoundError:
            return True
        except OSError as e:
            logger.error("Could not inspect %s: %s", tmp_path, e)
            return False
        if age < STALE_EXIFTOOL_TMP_SECONDS:
            logger.error(
                "ExifTool temp file %s is only %.0fs old; another write may be "
                "in progress. Will retry next run.", tmp_path, age)
            return False
        try:
            os.unlink(tmp_path)
        except OSError as e:
            logger.error("Could not remove stale %s: %s", tmp_path, e)
            return False
        logger.warning("Removed stale ExifTool temp file from an interrupted "
                       "run: %s", tmp_path)
        return True

    @staticmethod
    def _staging_path(file_path: str) -> str:
        """Fixed hidden .jpg name next to *file_path* for staged writes.

        Fixed rather than random so a copy orphaned by a killed run is
        replaced on the retry instead of piling up in the library (where an
        External Library scan could import it as a new photo).
        """
        directory, name = os.path.split(file_path)
        return os.path.join(directory, f'.{name}.immich-exif-staging.jpg')

    def _write_jpeg_with_extension_override(
        self,
        file_path: str,
        params: List[str],
        tag_dict: Dict[str, Any],
    ) -> bool:
        directory = os.path.dirname(file_path) or '.'
        temp_path: Optional[str] = None

        try:
            temp_path = self._staging_path(file_path)
            # ExifTool's own temp for the staging copy, if a run was killed.
            for leftover in (temp_path, temp_path + '_exiftool_tmp'):
                if os.path.lexists(leftover):
                    logger.warning("Removing leftover staging file %s", leftover)
                    os.unlink(leftover)

            shutil.copy2(file_path, temp_path)

            logger.info(
                "Detected JPEG content with HEIC-family extension; staging "
                "metadata write as JPEG: %s -> %s",
                file_path, temp_path,
            )

            if not self._perform_write_passes(
                temp_path, params, tag_dict, force_overwrite=True
            ):
                if not self.last_write_skipped_format:
                    logger.error(
                        "Staged JPEG metadata write failed; original left untouched: %s",
                        file_path,
                    )
                return False

            if self._keep_backups:
                # Like ExifTool, keep the first backup: it is the file as it
                # was before immich-exif ever wrote to it (see README,
                # "Stopping immich-exif").
                _ensure_backup(file_path)

            # Flush the new bytes before the rename so a power cut can't
            # leave an empty file under the original name.
            _fsync_file(temp_path)
            os.replace(temp_path, file_path)
            temp_path = None
            _fsync_dir(directory)
            self.last_write_modified_file = True
            logger.info(
                "JPEG metadata write committed; original filename preserved: %s",
                file_path,
            )
            return True

        except Exception:
            logger.exception(
                "Could not complete staged JPEG write for %s; "
                "original file was not intentionally modified",
                file_path,
            )
            return False
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.unlink(temp_path)
                except OSError as e:
                    logger.warning(
                        "Could not remove temporary file %s: %s", temp_path, e
                    )

    def _perform_write_passes(
        self,
        file_path: str,
        params: List[str],
        tag_dict: Dict[str, Any],
        force_overwrite: bool,
    ) -> bool:
        """Run the existing scalar-tag and multiline-description write passes.

        Sets ``self._last_passes_modified`` to True if any pass changed
        *file_path* (ExifTool writes are atomic per command, so a pass that
        reports failure leaves the file untouched).
        """
        ok = True
        self._last_passes_modified = False

        if params:
            cli_params = self._write_args + params
            if force_overwrite:
                cli_params = ['-overwrite_original'] + cli_params
            cli_params.append(file_path)

            try:
                logger.debug("ExifTool execute %s", cli_params)
                result = self._get_et().execute(*cli_params)
            except Exception as e:
                if not isinstance(e, ExifToolExecuteError):
                    self._discard_et()
                stderr_val = self._extract_stderr(e)
                if self._is_permanent_rejection(file_path, stderr_val):
                    self.last_write_skipped_format = True
                    logger.warning(
                        "Skipping unwriteable/mislabeled file %s: %s",
                        file_path,
                        stderr_val.strip(),
                    )
                    return False
                self._log_execute_exception(
                    operation="metadata write",
                    file_path=file_path,
                    cli_params=cli_params,
                    exception=e,
                )
                ok = False
            else:
                stderr_val = getattr(self._get_et(), '_last_stderr', None)
                self._log_write_warnings(file_path, stderr_val)
                if self._is_unchanged_without_error(result, stderr_val):
                    # The values were already in the file (e.g. clearing a
                    # tag that is absent, or a retry after an interrupted
                    # run). This pass is done; the description pass must
                    # still run.
                    logger.debug("ExifTool left %s unchanged (values already "
                                 "present)", file_path)
                elif self._is_failure(result):
                    if self._is_permanent_rejection(file_path, stderr_val):
                        self.last_write_skipped_format = True
                        logger.warning(
                            "Skipping unwriteable/mislabeled file %s: %s",
                            file_path,
                            str(stderr_val).strip(),
                        )
                        return False
                    logger.error(
                        "ExifTool reported failure for %s — stdout: %r stderr: %r",
                        file_path,
                        result if isinstance(result, str) else None,
                        stderr_val,
                    )
                    ok = False
                else:
                    self._last_passes_modified = True

        if tag_dict and ok:
            cli_params: List[str] = list(self._write_args)
            try:
                description = next(iter(tag_dict.values()))
                with tempfile.NamedTemporaryFile(
                    mode='w', encoding='utf-8', newline='', suffix='.txt'
                ) as description_file:
                    description_file.write(description)
                    description_file.flush()

                    if force_overwrite:
                        cli_params.append('-overwrite_original')
                    for tag in tag_dict:
                        cli_params.append(f'-{tag}<={description_file.name}')
                    cli_params.append(file_path)

                    logger.debug(
                        "ExifTool description write using temporary file %s "
                        "for tags %s on %s",
                        description_file.name, list(tag_dict), file_path,
                    )
                    result = self._get_et().execute(*cli_params)
                    stderr_val = getattr(self._get_et(), '_last_stderr', None)
                    self._log_write_warnings(file_path, stderr_val)
                    if self._is_unchanged_without_error(result, stderr_val):
                        logger.debug("ExifTool left %s unchanged on description "
                                     "write (already present)", file_path)
                    elif self._is_failure(result):
                        if self._is_permanent_rejection(file_path, stderr_val):
                            self.last_write_skipped_format = True
                            logger.warning(
                                "Skipping unwriteable/mislabeled file on description "
                                "write %s: %s",
                                file_path,
                                str(stderr_val).strip(),
                            )
                            return False
                        logger.error(
                            "ExifTool description write failed for %s — "
                            "stdout: %r stderr: %r",
                            file_path, result,
                            stderr_val,
                        )
                        ok = False
                    else:
                        self._last_passes_modified = True
            except Exception as e:
                if not isinstance(e, ExifToolExecuteError):
                    self._discard_et()
                stderr_val = self._extract_stderr(e)
                if self._is_permanent_rejection(file_path, stderr_val):
                    self.last_write_skipped_format = True
                    logger.warning(
                        "Skipping unwriteable/mislabeled file on description "
                        "write %s: %s",
                        file_path,
                        stderr_val.strip(),
                    )
                    return False
                self._log_execute_exception(
                    operation="description write",
                    file_path=file_path,
                    cli_params=cli_params,
                    exception=e,
                    tags=list(tag_dict),
                )
                ok = False

        if ok:
            logger.debug("EXIF updated for %s", file_path)
        return ok

    @staticmethod
    def _extract_stderr(exception: Optional[BaseException]) -> Optional[str]:
        """Return the stderr carried by *exception* itself.

        Never the helper's last stderr: that belongs to an earlier command,
        possibly on another file, and could mark this one unwriteable.
        """
        stderr = getattr(exception, 'stderr', None)
        if stderr is None:
            return None
        return str(stderr)

    # ----- ExifTool exception diagnostics -----
    def _log_execute_exception(
        self,
        operation: str,
        file_path: str,
        cli_params: List[str],
        exception: Exception,
        tags: Optional[List[str]] = None,
    ) -> None:
        et = self._et
        process_status = getattr(et, '_last_status', None)
        process_stdout = getattr(et, '_last_stdout', None)
        process_stderr = getattr(et, '_last_stderr', None)

        status = getattr(exception, 'status', None)
        stdout = getattr(exception, 'stdout', None)
        stderr = getattr(exception, 'stderr', None)

        if status is None:
            status = process_status
        if stdout is None:
            stdout = process_stdout
        if stderr is None:
            stderr = process_stderr

        logger.error(
            "ExifTool %s raised on %s: %s",
            operation, file_path, exception,
        )
        logger.error(
            "ExifTool failure diagnostics for %s — "
            "exit status: %r; stdout: %r; stderr: %r; "
            "exception type: %s; exception args: %r; "
            "CLI arguments: %r; tags: %r",
            file_path, status, stdout, stderr,
            type(exception).__name__, exception.args, cli_params, tags,
        )

    # ----- output inspection -----
    @staticmethod
    def _is_failure(result: Optional[str]) -> bool:
        if result is None:
            return False
        s = result.strip()
        if not s:
            return False

        lower = s.lower()
        if "weren't updated" in lower or 'could not be' in lower:
            return True

        if 'updated' in lower:
            for token in lower.replace('\n', ' ').split():
                if token.isdigit():
                    return int(token) == 0

        if 'unchanged' in lower:
            return False

        if 'error' in lower:
            return True

        return False

    # ----- parameter building -----
    def _build_params(self, file_path: str, metadata: Dict[str, Any],
                      previous: Dict[str, Any], is_video: bool) -> List[str]:
        params: List[str] = []
        params.extend(self._keyword_params(file_path, metadata, previous, is_video))
        params.extend(self._favorite_params(metadata, previous, is_video))
        xmp_only = os.path.splitext(file_path.lower())[1] in XMP_ONLY_EXTENSIONS
        location = self._location_params(metadata, previous, is_video, xmp_only)
        if not (is_video and location and self._video_is_at(
                file_path, metadata.get('latitude'), metadata.get('longitude'))):
            params.extend(location)
        params.extend(self._datetime_params(metadata, previous, is_video, xmp_only))
        params.extend(self._face_params(file_path, metadata, previous, is_video))
        return params

    def _video_is_at(self, file_path: str, latitude: Any, longitude: Any) -> bool:
        """True if the video already holds this location.

        Phones record it themselves. Rewriting a large file to repeat it would
        only cost time and, with backups on, the video's size again.
        """
        if latitude is None or longitude is None:
            return False
        try:
            row = self._get_et().get_tags(
                file_path, tags=['Composite:GPSLatitude#', 'Composite:GPSLongitude#'])[0]
            return (abs(float(row['GPSLatitude']) - float(latitude)) < SAME_PLACE_DEGREES
                    and abs(float(row['GPSLongitude']) - float(longitude))
                    < SAME_PLACE_DEGREES)
        except (KeyError, TypeError, ValueError, ExifToolExecuteError):
            return False  # no location in the file, or not a readable one
        except Exception as e:
            logger.debug("Could not read the location of %s: %s", file_path, e)
            self._discard_et()
            return False

    def _build_tag_dict(self, metadata: Dict[str, Any], previous: Dict[str, Any],
                        is_video: bool, xmp_only: bool = False) -> Dict[str, Any]:
        cur = metadata.get('description', '') or ''
        prev = previous.get('description', '') or ''
        if cur == prev:
            return {}
        if is_video:
            return {'QuickTime:Description': cur}
        if xmp_only:
            return {'XMP:Description': cur}
        return {'EXIF:ImageDescription': cur, 'XMP:Description': cur}

    @staticmethod
    def _sanitize_arg_value(val: Any) -> str:
        if val is None:
            return ''
        return ' '.join(str(val).splitlines()).strip()

    def _keyword_params(self, file_path: str, metadata: Dict[str, Any],
                        previous: Dict[str, Any], is_video: bool) -> List[str]:
        current = [
            cleaned for item in (metadata.get('albums') or [])
            if (cleaned := self._sanitize_arg_value(item))
        ]
        prev = [
            cleaned for item in (previous.get('albums') or [])
            if (cleaned := self._sanitize_arg_value(item))
        ]

        if current == prev:
            return []

        tag = ('XMP:Subject' if is_video or self._lacks_iptc(file_path)
               else 'IPTC:Keywords')
        return self._list_tag_params(file_path, tag, current, prev)

    def _lacks_iptc(self, file_path: str) -> bool:
        """True if ExifTool can't store IPTC in this photo.

        JPEG data under a .heic name is written as JPEG, so it can.
        """
        ext = os.path.splitext(file_path.lower())[1]
        return (ext in NO_IPTC_EXTENSIONS
                and not self._needs_jpeg_extension_override(file_path))

    def _list_tag_params(self, file_path: str, tag: str,
                         current: List[str], prev: List[str]) -> List[str]:
        """Add/remove params for a list tag, preserving values we never wrote.

        Only values that are BOTH on disk AND in *prev* (what immich-exif
        wrote last time) are removed; values added by other tools stay.
        Values already on disk are not added again.

        Raises:
            KeywordReadError: the file's current values could not be read.
        """
        existing = self._read_keywords(file_path, tag)

        prev_set = set(prev)
        cur_set = set(current)
        exist_set = set(existing)

        ours_on_disk = exist_set & prev_set
        to_remove = sorted(ours_on_disk - cur_set)
        to_add = sorted(cur_set - exist_set)

        params: List[str] = []
        for kw in to_remove:
            clean_kw = self._sanitize_arg_value(kw)
            if clean_kw:
                params.append(f'-{tag}-={clean_kw}')
        for kw in to_add:
            clean_kw = self._sanitize_arg_value(kw)
            if clean_kw:
                # '-=' then '+=' is ExifTool's idiom for "add unless already
                # present", so a value is never stored twice even if the
                # file changed after it was read.
                params.append(f'-{tag}-={clean_kw}')
                params.append(f'-{tag}+={clean_kw}')
        return params

    def _read_keywords(self, file_path: str, tag: str) -> List[str]:
        if self._sidecar and not os.path.lexists(file_path):
            return []  # a sidecar that is about to be created
        tags_to_read = [tag]
        if tag == 'XMP:Subject':
            tags_to_read.append('XMP-dc:Subject')

        try:
            # JSONQ quotes every value. Plain JSON turns an album named
            # "2024.10" into the number 2024.1, which then never matches.
            result = self._get_et().get_tags(
                file_path, tags=tags_to_read,
                params=['-api', 'StructFormat=JSONQ'])
        except Exception as e:
            if not isinstance(e, ExifToolExecuteError):
                self._discard_et()
            raise KeywordReadError(
                f"could not read {tag} from the file: {e}") from e
        if not result or not isinstance(result[0], dict):
            raise KeywordReadError(
                f"ExifTool returned no tag data for {tag}: {result!r}")
        row = result[0]

        candidates = tags_to_read + [t.split(':', 1)[-1] for t in tags_to_read]
        seen: set[str] = set()
        keywords: List[str] = []
        for candidate in candidates:
            value = row.get(candidate)
            if value is None:
                continue
            if isinstance(value, str):
                items = [value] if value else []
            else:
                try:
                    items = [str(v) for v in value if v]
                except TypeError:
                    items = [str(value)]
            for item in items:
                if item not in seen:
                    seen.add(item)
                    keywords.append(item)
        return keywords

    @staticmethod
    def _favorite_params(metadata: Dict[str, Any], previous: Dict[str, Any],
                         is_video: bool) -> List[str]:
        cur = bool(metadata.get('is_favorite', False))
        prev = bool(previous.get('is_favorite', False))
        if cur == prev:
            return []
        # QuickTime:Rating is a content advisory and rejects 5, so videos use
        # XMP too. '-=5' removes only our own 5, not a rating set since.
        return ['-XMP:Rating=5' if cur else '-XMP:Rating-=5']

    @staticmethod
    def _location_params(metadata: Dict[str, Any], previous: Dict[str, Any],
                         is_video: bool = False,
                         xmp_only: bool = False) -> List[str]:
        lat, lon = metadata.get('latitude'), metadata.get('longitude')
        p_lat, p_lon = previous.get('latitude'), previous.get('longitude')
        if lat == p_lat and lon == p_lon:
            return []

        if lat is not None and lon is not None:
            try:
                lat_f, lon_f = float(lat), float(lon)
            except (TypeError, ValueError):
                logger.warning("Invalid GPS values lat=%r lon=%r; skipping",
                               lat, lon)
                return []
            if not (-90 <= lat_f <= 90 and -180 <= lon_f <= 180):
                logger.warning("GPS out of range lat=%r lon=%r; skipping",
                               lat, lon)
                return []
            if is_video:
                return [f'-QuickTime:GPSCoordinates={lat_f}, {lon_f}']
            if xmp_only:
                return [f'-XMP:GPSLatitude={lat_f}', f'-XMP:GPSLongitude={lon_f}']
            lat_ref = 'N' if lat_f >= 0 else 'S'
            lon_ref = 'E' if lon_f >= 0 else 'W'
            return [
                f'-GPS:GPSLatitude={abs(lat_f)}',
                f'-GPS:GPSLatitudeRef={lat_ref}',
                f'-GPS:GPSLongitude={abs(lon_f)}',
                f'-GPS:GPSLongitudeRef={lon_ref}',
            ]

        if is_video:
            return ['-QuickTime:GPSCoordinates=']
        if xmp_only:
            return ['-XMP:GPSLatitude=', '-XMP:GPSLongitude=']
        return [
            '-GPS:GPSLatitude=', '-GPS:GPSLatitudeRef=',
            '-GPS:GPSLongitude=', '-GPS:GPSLongitudeRef=',
        ]

    @staticmethod
    def _normalize_datetime(raw: str, to_utc: bool = False) -> Tuple[str, Optional[str]]:
        """Convert a date string to EXIF 'YYYY:MM:DD HH:MM:SS' plus offset.

        An ISO 8601 value with an offset keeps its own wall clock and
        returns that offset (e.g. '+07:00'). With to_utc=True (QuickTime,
        whose dates are UTC by spec) an offset-aware value is converted to
        UTC first; naive values are left as they are.
        """
        if not raw:
            return '', None
        s = str(raw).strip()

        try:
            datetime.strptime(s, '%Y:%m:%d %H:%M:%S')
            return s, None
        except ValueError:
            pass

        try:
            dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
            if to_utc and dt.utcoffset() is not None:
                dt = dt.astimezone(timezone.utc)
            # Not strftime('%Y'): it drops the leading zeros of years < 1000.
            exif_str = f"{dt.year:04d}:{dt.strftime('%m:%d %H:%M:%S')}"
            offset: Optional[str] = None
            if dt.utcoffset() is not None:
                total_secs = int(dt.utcoffset().total_seconds())
                sign = '+' if total_secs >= 0 else '-'
                h, remainder = divmod(abs(total_secs), 3600)
                m = remainder // 60
                offset = f'{sign}{h:02d}:{m:02d}'
            return exif_str, offset
        except (ValueError, OverflowError):
            logger.warning(
                "Cannot normalize datetime %r; skipping date write", raw)
            return '', None

    def _datetime_params(self, metadata: Dict[str, Any], previous: Dict[str, Any],
                         is_video: bool, xmp_only: bool = False) -> List[str]:
        cur_raw = metadata.get('date_time', '') or ''
        prev_raw = previous.get('date_time', '') or ''
        if cur_raw == prev_raw:
            return []

        cur, offset = self._normalize_datetime(cur_raw, to_utc=is_video)
        if cur_raw and not cur:
            return []

        if is_video:
            if cur:
                return [
                    f'-QuickTime:CreateDate={cur}',
                    f'-QuickTime:ModifyDate={cur}',
                ]
            return [
                '-QuickTime:CreateDate=',
                '-QuickTime:ModifyDate=',
            ]

        if xmp_only:
            value = f"{cur}{offset or ''}" if cur else ''
            return [f'-XMP-exif:DateTimeOriginal={value}']

        if cur:
            params = [f'-EXIF:DateTimeOriginal={cur}', f'-EXIF:CreateDate={cur}']
            if offset:
                params += [f'-EXIF:OffsetTimeOriginal={offset}',
                           f'-EXIF:OffsetTime={offset}']
            return params
        return ['-EXIF:DateTimeOriginal=', '-EXIF:CreateDate=',
                '-EXIF:OffsetTimeOriginal=', '-EXIF:OffsetTime=']

    # ----- face / person metadata ----------------------------------------

    def _face_params(
        self,
        file_path: str,
        metadata: Dict[str, Any],
        previous: Dict[str, Any],
        is_video: bool,
    ) -> List[str]:
        """Build ExifTool params to write face names as XMP:PersonInImage.

        **XMP:PersonInImage** (all supported file types)
            A flat list of person names.  Broadly compatible — Apple Photos,
            Google Photos, Lightroom, digiKam, and most DAMs read this tag.
            Only named faces are written.  Like album keywords, only names
            immich-exif wrote before can be removed; names added by other
            tools are kept.

        MWG face regions (``XMP-mwg-rs:RegionInfo``) are deliberately NOT
        written or cleared.  Immich's AssetExtractMetadata job
        (``hasTaggedFaces``) reads ``RegionInfo.RegionList.length`` without a
        null check; a file left with ``AppliedToDimensions`` but no
        ``RegionList`` crashes that job with
        ``TypeError: Cannot read properties of undefined (reading 'length')``.
        Clearing ``RegionList`` on a file that already had regions produced
        exactly that state.  Any regions already in a file (from a camera,
        Picasa, Lightroom, etc.) are left untouched.

        Change detection:
            Compares the named people only (see ``face_fetcher.face_names``).
            ``metadata['faces'] is None`` means faces were not fetched, and
            nothing is written.

        Args:
            file_path: Absolute path to the asset file.
            metadata:  Current metadata dict.
            previous:  Previous metadata dict (may lack ``'faces'``).
            is_video:  True when the target file is a video container
                       (PersonInImage is XMP, so the same tag is used).

        Returns:
            A (possibly empty) list of ExifTool CLI argument strings.
        """
        # Honour the ENCODE_FACES=0 opt-out before touching any face data.
        if not self._encode_faces:
            return []

        cur_raw = metadata.get('faces')
        # None: faces were not fetched for this asset; leave the file alone.
        if cur_raw is None:
            return []

        current = face_names(cur_raw)
        prev = face_names(previous.get('faces'))
        if current == prev:
            return []

        params = self._list_tag_params(
            file_path, 'XMP:PersonInImage', current, prev
        )
        if params:
            logger.debug(
                "face_params: %s -> %s for %s", prev, current, file_path,
            )
        return params
