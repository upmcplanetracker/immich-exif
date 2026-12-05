"""The first <file>_original backup is never overwritten.

The backup is how a user gets back the file exactly as uploaded (its bytes
still match the checksum Immich stored), for example when they stop using
immich-exif. ExifTool keeps an existing backup on later writes; the staged
JPEG-in-HEIC path must do the same.

Run from the repository root:  python -m unittest discover -s tests -t .
"""
import os
import tempfile
import unittest
from unittest import mock

from src.exif_writer import ExifWriter


def _fake_passes(path, params, tag_dict, force_overwrite):
    """Stand-in for an ExifTool write: appends the tags to the staged file."""
    with open(path, "ab") as handle:
        handle.write(repr(params).encode())
    return True


class StagedJpegBackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.photo = os.path.join(self.tmp.name, "IMG_0001.HEIC")
        with open(self.photo, "wb") as handle:
            handle.write(b"as uploaded")
        self.writer = ExifWriter(dry_run=False, keep_backups=True)

    def _write(self, params):
        with mock.patch.object(
            self.writer, "_perform_write_passes", side_effect=_fake_passes
        ):
            self.assertTrue(
                self.writer._write_jpeg_with_extension_override(
                    self.photo, params, {}
                )
            )

    def test_first_backup_survives_later_writes(self):
        self._write(["-XMP:Rating=1"])
        self._write(["-XMP:Rating=5"])

        with open(self.photo + "_original", "rb") as handle:
            self.assertEqual(handle.read(), b"as uploaded")
        with open(self.photo, "rb") as handle:
            self.assertIn(b"Rating=5", handle.read())

    def test_no_backup_when_backups_are_off(self):
        self.writer = ExifWriter(dry_run=False, keep_backups=False)
        self._write(["-XMP:Rating=1"])
        self.assertFalse(os.path.exists(self.photo + "_original"))


if __name__ == "__main__":
    unittest.main()
