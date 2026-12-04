"""Tests for checksum conflicts caused by byte-identical duplicate files.

Run from the repository root:  python -m unittest discover -s tests -t .
"""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from src.exif_writer import ExifWriter, _PG_UNIQUE_VIOLATION
from src.sync_engine import SyncEngine


class _DbError(Exception):
    """Stand-in for a psycopg error carrying a SQLSTATE."""

    def __init__(self, sqlstate):
        super().__init__(f"sqlstate {sqlstate}")
        self.sqlstate = sqlstate


class _FakeConn:
    closed = False
    broken = False


class UpdateChecksumDuplicateTests(unittest.TestCase):
    """ExifWriter.update_immich_checksum flags duplicates quietly."""

    def setUp(self):
        self.writer = ExifWriter(dry_run=False)
        fd, self.path = tempfile.mkstemp()
        os.write(fd, b"same bytes")
        os.close(fd)

    def tearDown(self):
        os.unlink(self.path)

    def _update(self, error):
        with mock.patch.object(
            self.writer, "_apply_checksum_update", side_effect=error
        ):
            return self.writer.update_immich_checksum(
                self.path, "asset-1", db_conn=_FakeConn()
            )

    def test_unique_violation_sets_flag_and_logs_debug_only(self):
        with self.assertLogs("src.exif_writer", level="DEBUG") as logs:
            self.assertFalse(self._update(_DbError(_PG_UNIQUE_VIOLATION)))
        self.assertTrue(self.writer.last_checksum_duplicate)
        self.assertTrue(all(r.levelname == "DEBUG" for r in logs.records))

    def test_other_db_error_is_not_a_duplicate(self):
        with self.assertLogs("src.exif_writer", level="ERROR"):
            self.assertFalse(self._update(_DbError("42P01")))
        self.assertFalse(self.writer.last_checksum_duplicate)

    def test_flag_resets_on_next_call(self):
        with self.assertLogs("src.exif_writer", level="DEBUG"):
            self._update(_DbError(_PG_UNIQUE_VIOLATION))
        with mock.patch.object(
            self.writer, "_apply_checksum_update", return_value=True
        ):
            self.assertTrue(
                self.writer.update_immich_checksum(
                    self.path, "asset-2", db_conn=_FakeConn()
                )
            )
        self.assertFalse(self.writer.last_checksum_duplicate)


class _FakeWriter:
    """Scripted ExifWriter: outcome per asset id."""

    dry_run = False

    def __init__(self, outcomes):
        self.outcomes = outcomes  # asset_id -> "ok" | "dup" | "fail"
        self.last_checksum_duplicate = False

    def update_immich_checksum(self, file_path, asset_id, db_conn=None):
        outcome = self.outcomes[asset_id]
        self.last_checksum_duplicate = outcome == "dup"
        return outcome == "ok"

    def _resolve_checksum_schema(self, conn):
        return SimpleNamespace(has_integrity_report=False)


class _FakeState:
    dry_run = False

    def __init__(self, metadata, owner_id="user-1"):
        self.metadata = metadata
        self.owner_id = owner_id

    def get_owner_id(self):
        return self.owner_id

    def set_owner_id(self, owner_id):
        self.owner_id = owner_id

    def get_asset_ids(self):
        return set(self.metadata)

    def get_asset_metadata(self, asset_id):
        return self.metadata.get(asset_id)


class SyncEngineDuplicateCountTests(unittest.TestCase):
    """SyncEngine counts duplicates apart from failures and warns once."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.outcomes = {"a-ok": "ok", "b-dup": "dup", "c-dup": "dup", "d-fail": "fail"}
        metadata = {}
        for asset_id in self.outcomes:
            with open(os.path.join(self.tmp.name, asset_id), "wb") as fh:
                fh.write(b"x")
            metadata[asset_id] = {"original_path": f"/upload/{asset_id}"}
        self.engine = SyncEngine(
            client=None,
            exif_writer=_FakeWriter(self.outcomes),
            state_manager=_FakeState(metadata),
            path_mappings=[("/upload", self.tmp.name)],
            owner_id="user-1",
        )
        self.engine._checksum_conn = lambda: _FakeConn()

    def tearDown(self):
        self.tmp.cleanup()

    def test_repair_counts_duplicates_separately_with_one_warning(self):
        with self.assertLogs("src.sync_engine", level="INFO") as logs:
            fixed, failed = self.engine.repair_checksums()
        self.assertEqual((fixed, failed), (1, 1))
        self.assertEqual(
            self.engine._repair_result,
            "1 now match, 1 not fixed, 2 duplicate files",
        )
        warnings = [r.getMessage() for r in logs.records if r.levelname == "WARNING"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("2 assets are byte-identical duplicates", warnings[0])
        self.assertIn("Utilities -> Review duplicates", warnings[0])

    def test_sync_checksum_counts_duplicates_not_failures(self):
        for asset_id in self.outcomes:
            self.engine._sync_checksum(asset_id, "/unused")
        self.assertEqual(self.engine._checksums_updated, 1)
        self.assertEqual(self.engine._checksum_duplicates, 2)
        self.assertEqual(self.engine._checksums_failed, 1)

    def test_no_warning_without_duplicates(self):
        self.engine.exif_writer.outcomes = {k: "ok" for k in self.outcomes}
        with self.assertLogs("src.sync_engine", level="INFO") as logs:
            self.engine.repair_checksums()
        self.assertFalse([r for r in logs.records if r.levelname == "WARNING"])

    def test_single_duplicate_wording(self):
        self.engine.exif_writer.outcomes = dict(self.outcomes, **{"c-dup": "ok"})
        with self.assertLogs("src.sync_engine", level="WARNING") as logs:
            self.engine.repair_checksums()
        self.assertIn("1 asset is a byte-identical duplicate", logs.output[0])


if __name__ == "__main__":
    unittest.main()
