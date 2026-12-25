"""JPEG XL: compressed metadata, files without a container, and backups."""
import json
import os
from unittest import mock

from src.exif_writer import ExifWriter, _jxl_picture_hash
from src.state_manager import NOT_FOUND_KEY, StateManager
from tests.fixtures import write_sample
from tests.test_boundaries import ME, _Client
from tests.test_boundaries_2 import META, needs_exiftool, read_tags
from tests.test_boundaries_3 import EngineCase, exiftool, read_bytes

KINDS = ("jxl", "bare.jxl")


@needs_exiftool
class WriterTests(EngineCase):
    def writer(self, keep_backups=False):
        writer = ExifWriter(dry_run=False, keep_backups=keep_backups, encode_faces=False)
        self.addCleanup(writer.close)
        return writer

    def test_compressed_metadata_is_kept_and_added_to(self):
        path = write_sample(self.path("a.jxl"), "jxl")
        self.assertIn(b"brob", read_bytes(path))
        self.assertTrue(self.writer().write_metadata(path, META, {}))
        tags = read_tags(path)
        self.assertEqual(sorted(map(str, tags["Subject"])), ["2024.10", "Trip"])
        self.assertEqual(exiftool("-s3", "-Artist", "-Label", path).split(), ["Eric", "Mine"])
        self.assertEqual(float(tags["Rating"]), 5)

    def test_backup_stays_the_file_as_it_was(self):
        # The second write used to take the backup for one of another photo,
        # and made a new one of the photo it had already edited.
        for kind in KINDS:
            with self.subTest(kind):
                path = write_sample(self.path(f"{kind}.jxl"), kind)
                original, writer = read_bytes(path), self.writer(keep_backups=True)
                previous = {}
                for albums in (["A"], ["A", "B"], ["B"]):
                    metadata = {"albums": albums}
                    self.assertTrue(writer.write_metadata(path, metadata, previous))
                    previous = metadata
                self.assertEqual(read_bytes(path + "_original"), original)
                self.assertFalse(os.path.exists(path + "_original.1"))

    def test_backup_of_another_photo_is_set_aside(self):
        path = write_sample(self.path("a.jxl"), "jxl")
        write_sample(path + "_original", "bare.jxl")
        with self.assertLogs("src.exif_writer", level="WARNING"):
            self.writer(keep_backups=True).write_metadata(path, META, {})
        self.assertTrue(os.path.exists(path + "_original.1"))

    def test_without_the_brotli_module_nothing_counts_as_written(self):
        blocked = self.path("perl")
        for package in ("Compress", "Uncompress"):
            os.makedirs(os.path.join(blocked, "IO", package))
            with open(os.path.join(blocked, "IO", package, "Brotli.pm"), "w") as handle:
                handle.write('die "not installed";')
        path = write_sample(self.path("a.jxl"), "jxl")
        before, writer = read_bytes(path), self.writer()
        with mock.patch.dict(os.environ, PERL5LIB=blocked), \
                self.assertLogs("src.exif_writer", level="ERROR") as logs:
            self.assertFalse(writer.write_metadata(path, META, {}))
        self.assertIn("libio-compress-brotli-perl", logs.output[-1])
        self.assertFalse(writer.last_write_skipped_format, "worth another try")
        self.assertEqual(read_bytes(path), before)


class UpgradeTests(EngineCase):
    """State of v1.2.6, which recorded compressed files as written."""

    def old_state(self, **entries):
        with open(self.path("state.json"), "w", encoding="utf-8") as handle:
            json.dump({"version": 3, "tag_rules": 2, "owner_id": ME,
                       "last_sync_time": "2026-01-01T00:00:00Z",
                       "asset_metadata": entries}, handle)

    def test_only_jpeg_xl_is_queued_and_only_once(self):
        gone = {"original_path": "/c.jxl", NOT_FOUND_KEY: True}
        self.old_state(a={"original_path": "/A.JXL", "albums": ["Trip"]},
                       b={"original_path": "/b.jpg", "albums": ["Trip"]}, c=gone)
        with self.assertLogs("src.state_manager", level="WARNING") as logs:
            state = StateManager(self.path("state.json"), dry_run=False)
        self.assertEqual(set(state.get_pending()), {"a"})
        self.assertIn("Rechecking 1 JPEG XL", logs.output[-1])
        self.assertEqual(state.get_written_metadata("b")["albums"], ["Trip"])
        state.clear_pending("a")
        state.save()
        again = StateManager(self.path("state.json"), dry_run=False)
        self.assertEqual(again.get_pending(), {})

    @needs_exiftool
    def test_files_recorded_as_written_are_written(self):
        client = _Client([self.asset("a"), self.asset("b")])
        paths = {}
        for asset_id, kind in zip("ab", KINDS):
            paths[asset_id] = path = write_sample(self.path(f"{asset_id}.jxl"), kind)
            client.assets[asset_id]["originalPath"] = path
        writer = ExifWriter(dry_run=False, keep_backups=False, encode_faces=False)
        self.addCleanup(writer.close)
        # v1.2.6 could write to b, which has no compressed metadata.
        writer.write_metadata(paths["b"], {"is_favorite": True}, {})
        already_written = read_bytes(paths["b"])
        self.old_state(**{i: {
            "original_path": paths[i], "albums": [], "is_favorite": True,
            "description": "", "latitude": None, "longitude": None, "date_time": "",
            "_file": [os.stat(paths[i]).st_size, os.stat(paths[i]).st_mtime_ns],
        } for i in "ab"})
        client.get_all_assets_paginated = lambda updated_after=None: iter([[]])
        result, state = self.run_sync(client, writer)
        self.assertEqual(result[1], 0)
        self.assertEqual(float(read_tags(paths["a"])["Rating"]), 5)
        self.assertEqual(read_bytes(paths["b"]), already_written)
        self.assertEqual(state.get_pending(), {})
        # And that settles it.
        client.fetched.clear()
        self.run_sync(client, writer)
        self.assertEqual(client.fetched, [])


class PictureHashTests(EngineCase):
    def test_damaged_files_give_no_hash(self):
        path = write_sample(self.path("a.jxl"), "jxl")
        whole = read_bytes(path)
        self.assertIsNotNone(_jxl_picture_hash(path))
        for data in (b"", b"\xff", b"x" * 40, whole[:12], b"\0\0\0\x02jxlc" + b"x" * 20,
                     b"\0\0\0\x01jxlc" + b"\0" * 8):
            with open(path, "wb") as handle:
                handle.write(data)
            self.assertIsNone(_jxl_picture_hash(path), data)
        self.assertIsNone(_jxl_picture_hash(self.path("missing.jxl")))
