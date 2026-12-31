# EXIF writer using a persistent ExifTool subprocess.
#
# SAFETY-RELEVANT BEHAVIOR:
#   * EXIF_DRY_RUN=1 (default 0) — log every intended command, write nothing.
#   * EXIF_KEEP_BACKUPS=1 (default 1) — retain a <file>_original backup. It is
#     made as a hard link before ExifTool runs, so the photo is never absent
#     from its own path (ExifTool's own backup renames it away first). A
#     backup of some other photo that had this name before is set aside.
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
#   * Dates, GPS, favorites and descriptions the file already holds are not
#     written again. Most photos carry their own date and location, so this
#     leaves most of a library untouched (and its checksums valid).
#   * Each file gets one ExifTool command, which applies in full or not at all.
#   * ExifTool dying or hanging mid-command raises instead of blocking; the
#     process is replaced for the next file.
#   * If the current keywords/names cannot be read from the file, the write
#     fails (and is retried) instead of guessing; adds are idempotent.
#   * Immich's stored checksum is never touched. It must keep matching the
#     file as uploaded, or phone apps stop recognising the photo as backed up
#     and upload it again (see docs/CONFIGURATION.md, "The checksum problem").
#   * Faces (ENCODE_FACES=1, default 0): only XMP:PersonInImage is written.
#     MWG RegionInfo is never written or cleared — a half-cleared RegionInfo
#     crashes Immich's AssetExtractMetadata job (hasTaggedFaces).
import errno
import hashlib
import logging
import math
import os
import re
import select
import shutil
import tempfile
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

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
# About 1 m, for photos: they store the full precision, so anything further
# apart was changed in Immich.
SAME_PHOTO_PLACE_DEGREES = 0.00001

# Give up on an ExifTool command after this long without any output. Large
# videos on slow storage are silent for many minutes, so this is generous.
EXIFTOOL_IDLE_TIMEOUT_SECONDS = 3600.0

# ExifTool writes to '<file>_exiftool_tmp' and refuses to start if one is
# already there. One older than this was left by a killed run.
EXIFTOOL_TMP_SUFFIX = '_exiftool_tmp'
STALE_EXIFTOOL_TMP_SECONDS = 600


# Longest file name, in bytes, where the filesystem doesn't say.
_DEFAULT_NAME_MAX = 255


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


def _name_fits(path: str) -> bool:
    """True if the filesystem takes a file name as long as that of *path*.

    The limit counts bytes, and a Chinese or Japanese character has three, so
    80 of them nearly fill the usual 255. Encrypted folders (eCryptfs, Synology)
    stop at 143.
    """
    directory, name = os.path.split(path)
    try:
        limit = os.pathconf(directory or '.', 'PC_NAME_MAX')
    except (OSError, ValueError):
        limit = _DEFAULT_NAME_MAX
    return len(os.fsencode(name)) <= limit


def _hidden_path(directory: str, name: str, suffix: str) -> str:
    """Return a fixed hidden path in *directory* for a temporary file of *name*.

    A name that would get too long is replaced by its hash.
    """
    path = os.path.join(directory, f'.{name}{suffix}')
    if _name_fits(path + EXIFTOOL_TMP_SUFFIX):
        return path
    digest = hashlib.sha256(os.fsencode(name)).hexdigest()[:32]
    return os.path.join(directory, f'.{digest}{suffix}')


def _atomic_copy(src: str, dst: str) -> None:
    """Copy *src* to *dst* so *dst* is either absent or complete.

    A plain copy interrupted part-way leaves a truncated *dst*; for the
    ``_original`` backup that truncated file would then be kept forever as
    "the original".

    The temp name is fixed so that a copy orphaned by a killed run is replaced
    on the retry. With random names each kill left another one, as large as
    the video being backed up.
    """
    directory, name = os.path.split(dst)
    directory = directory or '.'
    tmp = _hidden_path(directory, name, '.immich-exif.part')
    try:
        if os.path.lexists(tmp):
            os.unlink(tmp)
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


def _set_aside(path: str) -> str:
    """Rename *path* to the first free '<path>.<n>' and return that name."""
    number = 1
    while os.path.lexists(f"{path}.{number}"):
        number += 1
    os.rename(path, f"{path}.{number}")
    return f"{path}.{number}"


def _move_file(src: str, dst: str) -> None:
    """Rename *src* to *dst*, copying if they are on different filesystems."""
    try:
        os.rename(src, dst)
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        _atomic_copy(src, dst)
        os.unlink(src)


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


def _jxl_picture_hash(path: str) -> Optional[str]:
    """Hash of the picture in a JPEG XL file, or None if it isn't readable as one.

    ExifTool's ImageDataHash also covers the data for restoring the JPEG a file
    was made from, which the first metadata write has to drop. Afterwards the
    photo and its own backup no longer matched.
    """
    digest, found = hashlib.sha256(), False
    try:
        with open(path, 'rb') as handle:
            if handle.read(2) == b'\xff\x0a':  # a bare codestream, no container
                handle.seek(0)
                while chunk := handle.read(1024 * 1024):
                    digest.update(chunk)
                return digest.hexdigest()
            end, position = os.fstat(handle.fileno()).st_size, 0
            while position + 8 <= end:
                handle.seek(position)
                header = handle.read(16)
                size, kind, start = int.from_bytes(header[:4], 'big'), header[4:8], 8
                if size == 1:
                    size, start = int.from_bytes(header[8:16], 'big'), 16
                elif size == 0:  # up to the end of the file
                    size = end - position
                if size < start:
                    return None
                if kind in (b'jxlc', b'jxlp'):
                    found = True
                    # Each jxlp starts with its number.
                    start += 4 if kind == b'jxlp' else 0
                    handle.seek(position + start)
                    left = size - start
                    while left > 0 and (chunk := handle.read(min(left, 1024 * 1024))):
                        digest.update(chunk)
                        left -= len(chunk)
                position += size
    except OSError as e:
        logger.debug("Could not read %s: %s", path, e)
        return None
    return digest.hexdigest() if found else None


def recover_interrupted_write(file_path: str) -> bool:
    """Put back a photo that a killed ExifTool left without its own name.

    ExifTool's own backup mode (used by v1.2.0 and earlier) renames the photo to
    '<file>_original' and then its temp file to '<file>'. Killed in between,
    both side files exist and the photo is gone from its path. Only that exact
    combination is touched: a backup alone means the photo was deleted.

    Returns:
        True if *file_path* was restored. The backup is kept.
    """
    original, tmp = file_path + '_original', file_path + EXIFTOOL_TMP_SUFFIX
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


# Older ones don't know "-api StructFormat=JSONQ". An album called "2024" then
# reads back as the number 2024, so it never compares equal and can't be removed.
MIN_EXIFTOOL = (13, 0)


class ExifWriter:
    def __init__(self, dry_run: Optional[bool] = None,
                 keep_backups: Optional[bool] = None,
                 encode_faces: Optional[bool] = None,
                 sidecar: Optional[bool] = None,
                 keep_keywords: Optional[bool] = None):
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
        self._keep_keywords = (_env_bool('KEEP_KEYWORDS', False)
                               if keep_keywords is None else keep_keywords)
        self._et: Optional[ExifToolHelper] = None
        self.last_write_skipped_format: bool = False
        # True only when the most recent write_metadata() call changed the
        # bytes of the target file.
        self.last_write_modified_file: bool = False
        # Internal: whether the last _perform_write() changed the file it was
        # given (which may be a staging copy, not the original).
        self._last_write_changed: bool = False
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
        if self._keep_keywords:
            logger.info("ExifWriter: album keywords are only added, never "
                        "removed (KEEP_KEYWORDS=1)")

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

    def check_exiftool(self) -> str:
        """Return ExifTool's version. Raises RuntimeError when it is missing or too old."""
        try:
            et = self._get_et()
        except FileNotFoundError:
            raise RuntimeError(
                "ExifTool is not installed or not in PATH (https://exiftool.org/install.html). "
                "The container image has its own.") from None
        if not et.running:
            et.run()
        version = et.version
        numbers = tuple(int(n) for n in re.findall(r"\d+", version)[:2])
        if numbers < MIN_EXIFTOOL:
            raise RuntimeError(
                f"ExifTool {version} is too old: {MIN_EXIFTOOL[0]}.{MIN_EXIFTOOL[1]:02d} or newer "
                "is needed (https://exiftool.org/install.html). The container image has its own.")
        return version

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

    def _needs_brotli(self, file_path: str) -> bool:
        """True if ExifTool left *file_path*'s compressed metadata alone for
        lack of a Perl module.

        It reports such a file as unchanged, which would otherwise count as
        "the values are already there". Its reason is one warning of several,
        and a write shows only the first, so the file is read to find out.
        """
        if not file_path.lower().endswith('.jxl'):
            return False
        warnings = self._get_et().execute('-s3', '-a', '-ExifTool:Warning', file_path)
        return 'brotli' in str(warnings).lower()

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
                       previous_metadata: Optional[Dict[str, Any]] = None,
                       recheck: bool = False) -> bool:
        """Bring the file up to date with *metadata*.

        Args:
            previous_metadata: What was last written. Only differences from it
                are written, and only values in it are ever removed.
            recheck: The file was replaced since, so also write unchanged
                values that it no longer holds.

        Returns:
            True if the file is up to date. False if not; then
            last_write_skipped_format tells whether retrying is pointless.
        """
        self.last_write_skipped_format = False
        self.last_write_modified_file = False

        if '\n' in file_path or '\r' in file_path:
            # ExifTool takes one argument per line: this would be read as two
            # files, and the first of them can be somebody else's photo.
            self.last_write_skipped_format = True
            logger.warning("Metadata write skipped (line break in the file "
                           "name): %r", file_path)
            return False

        if not _name_fits(self.target_path(file_path) + EXIFTOOL_TMP_SUFFIX):
            # ExifTool works in '<file>_exiftool_tmp', so no retry can succeed.
            self.last_write_skipped_format = True
            logger.warning("Metadata write skipped (file name too long for "
                           "ExifTool's temporary file): %s", file_path)
            return False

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
            params, tag_dict = self._build_changes(
                file_path, metadata, previous, is_video_file, recheck)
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
            params, tag_dict = self._build_changes(sidecar, metadata, previous, False)
        except KeywordReadError as e:
            if self._is_permanent_rejection(sidecar, self._extract_stderr(e.__cause__)):
                self.last_write_skipped_format = True
            logger.error("Not writing %s: %s", sidecar, e)
            return False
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
        staging = _hidden_path(directory, name, f'.immich-exif-staging{SIDECAR_SUFFIX}')
        try:
            for leftover in (staging, staging + EXIFTOOL_TMP_SUFFIX):
                if os.path.lexists(leftover):
                    os.unlink(leftover)
            with open(staging, 'x', encoding='utf-8') as handle:
                handle.write(_EMPTY_SIDECAR)
            shutil.copymode(file_path, staging)
            if not self._perform_write(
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
                self._set_aside_foreign_backup(file_path)
                backup_created = _ensure_backup(file_path)
            except OSError as e:
                logger.error("Not writing %s: could not back it up: %s", file_path, e)
                return False

        ok = self._perform_write(
            file_path, params, tag_dict, force_overwrite=True
        )
        self.last_write_modified_file = self._last_write_changed

        if backup_created and not self._last_write_changed:
            self._drop_unused_backup(file_path)
        if self._last_write_changed:
            try:
                _fsync_file(file_path)
            except OSError as e:
                logger.error("Could not flush %s to disk: %s", file_path, e)
                return False
            _fsync_dir(os.path.dirname(file_path))
        return ok

    def _set_aside_foreign_backup(self, file_path: str) -> None:
        """Rename '<file>_original' if it is a backup of a different photo.

        A photo's backup outlives it. When Immich later gives a new photo the
        same path, "keep the first backup" would keep the wrong one: the new
        original is never saved, and restoring puts the old photo over it.
        The picture itself is compared, which writing metadata never changes.

        Raises:
            OSError: it had to be renamed and couldn't be.
        """
        backup_path = file_path + '_original'
        try:
            if os.path.samefile(file_path, backup_path):
                return
        except FileNotFoundError:
            return
        picture_hash = (_jxl_picture_hash if file_path.lower().endswith('.jxl')
                        else self._image_hash)
        photo, backup = picture_hash(file_path), picture_hash(backup_path)
        if photo and backup and photo != backup:
            logger.warning(
                "%s is a backup of a different photo that had this name; kept it "
                "as %s", backup_path, _set_aside(backup_path))

    def _image_hash(self, path: str) -> Optional[str]:
        """Hash of the picture or video data without metadata, or None if
        ExifTool can't tell (GIF, for example)."""
        try:
            row = self._get_et().get_tags(
                path, tags=['ImageDataHash'],
                params=['-api', 'ImageHashType=SHA256',
                        '-api', 'StructFormat=JSONQ'])[0]
            return row.get('ImageDataHash') or None
        except Exception as e:
            if not isinstance(e, ExifToolExecuteError):
                self._discard_et()
            logger.debug("Could not hash the image data of %s: %s", path, e)
            return None

    def follow_move(self, old_path: str, new_path: str) -> None:
        """Bring along what we keep next to a photo that Immich has moved.

        Immich's storage template moves a photo when its date is corrected,
        but doesn't know about our '_original' backup or a sidecar it hasn't
        discovered. Left behind, the next backup would be made from the photo
        as already edited, and the old ones could be taken for those of a new
        photo at the old path.
        """
        if self._dry_run or old_path == new_path or os.path.lexists(old_path):
            return  # still there, or another photo's now
        suffix = SIDECAR_SUFFIX if self._sidecar else '_original'
        source, target = old_path + suffix, new_path + suffix
        if (not os.path.isfile(source) or os.path.lexists(target)
                or (self._sidecar and not _is_own_sidecar(source))):
            return
        try:
            _move_file(source, target)
            logger.info("Photo was moved; moved %s to %s", source, target)
        except OSError as e:
            logger.warning("Could not move %s to %s: %s", source, target, e)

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
        tmp_path = file_path + EXIFTOOL_TMP_SUFFIX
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
        return _hidden_path(directory, name, '.immich-exif-staging.jpg')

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
            for leftover in (temp_path, temp_path + EXIFTOOL_TMP_SUFFIX):
                if os.path.lexists(leftover):
                    logger.warning("Removing leftover staging file %s", leftover)
                    os.unlink(leftover)

            shutil.copy2(file_path, temp_path)

            logger.info(
                "Detected JPEG content with HEIC-family extension; staging "
                "metadata write as JPEG: %s -> %s",
                file_path, temp_path,
            )

            if not self._perform_write(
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
                # was before immich-exif ever wrote to it (see
                # docs/CONFIGURATION.md, "Stopping immich-exif").
                self._set_aside_foreign_backup(file_path)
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

    def _perform_write(
        self,
        file_path: str,
        params: List[str],
        tag_dict: Dict[str, Any],
        force_overwrite: bool,
    ) -> bool:
        """Write everything to *file_path* with one ExifTool command.

        One command either applies in full or leaves the file as it was. (With
        a second one for the description, a failure in between left album names
        in the file that the state didn't know about, so they could never be
        removed again. It also rewrote every file twice.)

        Sets ``self._last_write_changed`` to True if the file changed.
        """
        self._last_write_changed = False
        cli_params = ['-overwrite_original'] if force_overwrite else []
        cli_params += self._write_args + params

        try:
            # Descriptions can span lines, which a command argument can't.
            with tempfile.NamedTemporaryFile(
                mode='w', encoding='utf-8', newline='', suffix='.txt'
            ) as description_file:
                if tag_dict:
                    description_file.write(next(iter(tag_dict.values())))
                    description_file.flush()
                    cli_params += [f'-{tag}<={description_file.name}'
                                   for tag in tag_dict]
                cli_params.append(file_path)
                logger.debug("ExifTool execute %s", cli_params)
                result = self._get_et().execute(*cli_params)
        except Exception as e:
            if not isinstance(e, ExifToolExecuteError):
                self._discard_et()
            stderr_val = self._extract_stderr(e)
            if self._is_permanent_rejection(file_path, stderr_val):
                self.last_write_skipped_format = True
                logger.warning("Skipping unwriteable/mislabeled file %s: %s",
                               file_path, stderr_val.strip())
                return False
            self._log_execute_exception(
                operation="metadata write",
                file_path=file_path,
                cli_params=cli_params,
                exception=e,
            )
            return False

        stderr_val = getattr(self._get_et(), '_last_stderr', None)
        self._log_write_warnings(file_path, stderr_val)
        if self._is_unchanged_without_error(result, stderr_val):
            if self._needs_brotli(file_path):
                logger.error(
                    "Could not write to %s: its metadata is compressed, and "
                    "ExifTool needs the Perl module IO::Compress::Brotli for that "
                    "(Debian and Ubuntu: libio-compress-brotli-perl; the container "
                    "image has it)", file_path)
                return False
            # The values were already in the file (e.g. clearing a tag that
            # is absent, or a retry after an interrupted run).
            logger.debug("ExifTool left %s unchanged (values already present)",
                         file_path)
        elif self._is_failure(result):
            if self._is_permanent_rejection(file_path, stderr_val):
                self.last_write_skipped_format = True
                logger.warning("Skipping unwriteable/mislabeled file %s: %s",
                               file_path, str(stderr_val).strip())
                return False
            logger.error(
                "ExifTool reported failure for %s — stdout: %r stderr: %r",
                file_path, result, stderr_val)
            return False
        else:
            self._last_write_changed = True
            logger.debug("EXIF updated for %s", file_path)
        return True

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
            "tags: %r",
            file_path, status, stdout, stderr,
            type(exception).__name__, exception.args,
            # Without the values: they say who is in a photo and where it was
            # taken, and logs get shared.
            [arg.split('=', 1)[0] for arg in cli_params[:-1]],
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
    def _build_changes(
        self, file_path: str, metadata: Dict[str, Any], previous: Dict[str, Any],
        is_video: bool, recheck: bool = False,
    ) -> Tuple[List[str], Dict[str, Any]]:
        """Return what has to be written: arguments, and {tag: description}.

        Raises:
            KeywordReadError: the file's current values could not be read.
        """
        xmp_only = self._is_xmp_only(file_path)
        params = self._keyword_params(file_path, metadata, previous, is_video, recheck)
        params += self._face_params(file_path, metadata, previous, is_video, recheck)
        was_favorite = bool(previous.get('is_favorite'))
        if recheck:
            previous = self._without_current(metadata, previous)
        scalars = {
            'is_favorite': self._favorite_params(metadata, previous, is_video),
            'location': self._location_params(
                file_path, metadata, previous, is_video, xmp_only),
            'date_time': self._datetime_params(metadata, previous, is_video, xmp_only),
        }
        tag_dict = self._build_tag_dict(metadata, previous, is_video, xmp_only)
        if tag_dict or any(scalars.values()):
            present = self._already_in_file(file_path, metadata, is_video)
            if recheck and was_favorite and 'rating' in present:
                # Whoever replaced the file rated it differently; keep that,
                # as unfavoriting does.
                present.add('is_favorite')
            for field, field_params in scalars.items():
                if field not in present:
                    params.extend(field_params)
            if 'description' in present:
                tag_dict = {}
        return params, tag_dict

    @staticmethod
    def _without_current(metadata: Dict[str, Any],
                         previous: Dict[str, Any]) -> Dict[str, Any]:
        """Return *previous* without the single values *metadata* has, so that
        they count as changes. Values to remove stay in it."""
        fields = [f for f in ('is_favorite', 'description', 'date_time') if metadata.get(f)]
        if metadata.get('latitude') is not None and metadata.get('longitude') is not None:
            fields += ['latitude', 'longitude']
        return {k: v for k, v in previous.items() if k not in fields}

    @staticmethod
    def _is_xmp_only(file_path: str) -> bool:
        return os.path.splitext(file_path.lower())[1] in XMP_ONLY_EXTENSIONS

    def _already_in_file(self, file_path: str, metadata: Dict[str, Any],
                         is_video: bool) -> Set[str]:
        """Return which of is_favorite, location, date_time and description
        the file already holds with the value in *metadata*.

        Cameras record date and location themselves, so without this the first
        sync, and any repeat after lost state or a kill, rewrote every photo
        with what it already said. When in doubt a field is left out, which
        only means it is written. Also returns 'rating' if the file has any.
        """
        if not os.path.lexists(file_path):
            return set()  # a sidecar that is about to be created
        xmp_only = self._is_xmp_only(file_path)
        if is_video:
            # Composite: phones store the location in more than one place.
            place = ['Composite:GPSLatitude#', 'Composite:GPSLongitude#']
            date, text = ['QuickTime:CreateDate'], ['QuickTime:Description']
        elif xmp_only:
            place = ['XMP:GPSLatitude#', 'XMP:GPSLongitude#']
            date, text = ['XMP-exif:DateTimeOriginal'], ['XMP:Description']
        else:
            place = ['GPS:GPSLatitude#', 'GPS:GPSLatitudeRef#',
                     'GPS:GPSLongitude#', 'GPS:GPSLongitudeRef#']
            date = ['EXIF:DateTimeOriginal', 'EXIF:OffsetTimeOriginal']
            text = ['EXIF:ImageDescription', 'XMP:Description']
        try:
            row = self._get_et().get_tags(
                file_path, tags=['XMP:Rating#', *place, *date, *text],
                params=['-api', 'StructFormat=JSONQ'])[0]
        except Exception as e:
            if not isinstance(e, ExifToolExecuteError):
                self._discard_et()
            logger.debug("Could not read current values of %s: %s", file_path, e)
            return set()

        def number(tag: str) -> float:
            try:
                return float(row.get(tag))
            except (TypeError, ValueError):
                return math.nan  # equal to nothing

        present = set()
        if number('Rating') > 0:
            present.add('rating')
        if metadata.get('is_favorite') and number('Rating') == 5:
            present.add('is_favorite')

        if metadata.get('latitude') is not None and metadata.get('longitude') is not None:
            latitude, longitude = number('GPSLatitude'), number('GPSLongitude')
            if not is_video and not xmp_only:
                latitude *= {'N': 1, 'S': -1}.get(row.get('GPSLatitudeRef'), math.nan)
                longitude *= {'E': 1, 'W': -1}.get(row.get('GPSLongitudeRef'), math.nan)
            limit = SAME_PLACE_DEGREES if is_video else SAME_PHOTO_PLACE_DEGREES
            try:
                if (abs(latitude - float(metadata['latitude'])) < limit
                        and abs(longitude - float(metadata['longitude'])) < limit):
                    present.add('location')
            except (TypeError, ValueError):
                pass  # _location_params() has warned about it

        cur, offset = self._normalize_datetime(
            metadata.get('date_time') or '', to_utc=is_video)
        if cur:
            if is_video:
                same = row.get('CreateDate') == cur
            elif xmp_only:
                same = row.get('DateTimeOriginal') == cur + (offset or '')
            else:
                in_file = str(row.get('OffsetTimeOriginal') or '').replace('Z', '+00:00')
                same = (row.get('DateTimeOriginal') == cur
                        and in_file == (offset or ''))
            if same:
                present.add('date_time')

        description = metadata.get('description')
        if description and all(
                row.get(tag.split(':', 1)[1]) == description for tag in text):
            present.add('description')
        return present

    @staticmethod
    def _build_tag_dict(metadata: Dict[str, Any], previous: Dict[str, Any],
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
                        previous: Dict[str, Any], is_video: bool,
                        recheck: bool = False) -> List[str]:
        current = [
            cleaned for item in (metadata.get('albums') or [])
            if (cleaned := self._sanitize_arg_value(item))
        ]
        prev = [
            cleaned for item in (previous.get('albums') or [])
            if (cleaned := self._sanitize_arg_value(item))
        ]

        if current == prev and not (recheck and current):
            return []
        if self._keep_keywords:
            # Only what is in prev can be removed.
            prev = []
            if not current:
                return []

        if is_video or self._lacks_iptc(file_path):
            return self._list_tag_params(file_path, 'XMP:Subject', current, prev)
        params = self._list_tag_params(file_path, 'IPTC:Keywords', current, prev)
        if any('+=' in p and not p.isascii() for p in params):
            params += self._iptc_charset_params(file_path)
        return params

    def _iptc_charset_params(self, file_path: str) -> List[str]:
        """Declare the file's IPTC text as UTF-8, which is what we write.

        Without the declaration other programs read it as Latin-1 and show
        "Köln" as "KÃ¶ln". A file whose undeclared text isn't UTF-8 is left as
        it is, because the declaration would garble that text.
        """
        try:
            # Raw bytes: as JSON, bytes that aren't UTF-8 turn into "?".
            declared, text = (
                self._get_et().execute('-s3', tag, file_path, raw_bytes=True)
                for tag in ('-IPTC:CodedCharacterSet', '-IPTC:all'))
            text.decode('utf-8')
        except UnicodeDecodeError:
            return []
        except Exception as e:
            if not isinstance(e, ExifToolExecuteError):
                self._discard_et()
            raise KeywordReadError(f"could not read IPTC from the file: {e}") from e
        if declared.strip():
            return []
        return ['-IPTC:CodedCharacterSet=UTF8']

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
    def _location_params(file_path: str, metadata: Dict[str, Any],
                         previous: Dict[str, Any], is_video: bool = False,
                         xmp_only: bool = False) -> List[str]:
        # Warnings name the file, not the coordinates: logs get shared.
        lat, lon = metadata.get('latitude'), metadata.get('longitude')
        p_lat, p_lon = previous.get('latitude'), previous.get('longitude')
        if lat == p_lat and lon == p_lon:
            return []

        if lat is not None and lon is not None:
            try:
                lat_f, lon_f = float(lat), float(lon)
            except (TypeError, ValueError):
                logger.warning("Invalid GPS values for %s; not writing them",
                               file_path)
                return []
            if not (-90 <= lat_f <= 90 and -180 <= lon_f <= 180):
                logger.warning("GPS values out of range for %s; not writing them",
                               file_path)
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

        clear_offsets = ['-EXIF:OffsetTimeOriginal=', '-EXIF:OffsetTimeDigitized=',
                         '-EXIF:OffsetTime=']
        if cur:
            params = [f'-EXIF:DateTimeOriginal={cur}', f'-EXIF:CreateDate={cur}']
            if offset:
                # Digitized is the one for CreateDate.
                params += [f'-EXIF:OffsetTimeOriginal={offset}',
                           f'-EXIF:OffsetTimeDigitized={offset}',
                           f'-EXIF:OffsetTime={offset}']
            elif self._normalize_datetime(prev_raw)[1]:
                # The offset we wrote belongs to the old date.
                params += clear_offsets
            return params
        return ['-EXIF:DateTimeOriginal=', '-EXIF:CreateDate='] + clear_offsets

    # ----- face / person metadata ----------------------------------------

    def _face_params(
        self,
        file_path: str,
        metadata: Dict[str, Any],
        previous: Dict[str, Any],
        is_video: bool,
        recheck: bool = False,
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
            recheck:   See write_metadata().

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
        if current == prev and not (recheck and current):
            return []

        params = self._list_tag_params(
            file_path, 'XMP:PersonInImage', current, prev
        )
        if params:
            logger.debug(
                "face_params: %s -> %s for %s", prev, current, file_path,
            )
        return params
