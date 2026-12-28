"""Long file names. The filesystem's limit is in bytes, and hidden temporary files
and ExifTool's own need room for more than the name.

Run from the repository root:  python -m unittest discover -s tests -t .
"""
import os
import unittest
from unittest import mock

from src.exif_writer import EXIFTOOL_TMP_SUFFIX, ExifWriter, _hidden_path
from tests.fixtures import write_sample
from tests.test_boundaries_2 import TempDirCase, needs_exiftool

META = {"albums": ["Trip"], "is_favorite": True, "description": "d", "latitude": 1.5,
        "longitude": 2.5, "date_time": "2024-01-02T03:04:05+00:00", "faces": None}


def long_name(length, extension):
    """A Japanese file name of exactly *length* bytes."""
    room = length - len(extension)
    return "写" * (room // 3) + "x" * (room % 3) + extension


class HiddenPathTests(TempDirCase):
    def test_short_names_are_readable_and_long_ones_fit(self):
        self.assertEqual(_hidden_path(self.dir, "a.jpg", ".part"), self.path(".a.jpg.part"))
        path = _hidden_path(self.dir, long_name(255, ".jpg"), ".immich-exif.part")
        self.assertLessEqual(len(os.fsencode(os.path.basename(path) + EXIFTOOL_TMP_SUFFIX)), 255)
        # Fixed, so the retry finds what a killed run left.
        self.assertEqual(
            path, _hidden_path(self.dir, long_name(255, ".jpg"), ".immich-exif.part"))
        self.assertNotEqual(
            path, _hidden_path(self.dir, long_name(254, ".jpg"), ".immich-exif.part"))

    def test_limit_of_the_filesystem_is_used(self):
        writer = ExifWriter(dry_run=False, keep_backups=False, encode_faces=False)
        photo = write_sample(self.path("x" * 136 + ".jpg"), "jpg")
        with mock.patch("os.pathconf", return_value=143), self.assertLogs("src.exif_writer"):
            self.assertFalse(writer.write_metadata(photo, META, {}))
        self.assertTrue(writer.last_write_skipped_format)


@needs_exiftool
class LongNameTests(TempDirCase):
    def _write(self, name, kind="jpg", **options):
        path = write_sample(self.path(name), kind)
        writer = ExifWriter(**{"dry_run": False, "keep_backups": True,
                               "encode_faces": False, **options})
        self.addCleanup(writer.close)
        return writer, path

    def test_sidecar_and_jpeg_in_heic_up_to_the_limit(self):
        writer, path = self._write(long_name(238, ".jpg"), sidecar=True)
        self.assertTrue(writer.write_metadata(path, META, {}))
        self.assertTrue(writer.write_metadata(path, {**META, "description": "e"}, META))
        self.assertTrue(os.path.isfile(path + ".xmp"))
        writer, path = self._write(long_name(242, ".heic"))
        self.assertTrue(writer.write_metadata(path, META, {}))
        self.assertEqual([n for n in os.listdir(self.dir) if n.startswith(".")], [])

    def test_too_long_is_skipped_for_good_not_retried(self):
        for options in ({}, {"sidecar": True}):
            with self.subTest(options), self.assertLogs("src.exif_writer") as logs:
                writer, path = self._write(long_name(250, ".jpg"), **options)
                self.assertFalse(writer.write_metadata(path, META, {}))
                self.assertTrue(writer.last_write_skipped_format)
                self.assertIn("too long", "\n".join(logs.output))
        self.assertEqual(os.listdir(self.dir), [os.path.basename(path)])


if __name__ == "__main__":
    unittest.main()
