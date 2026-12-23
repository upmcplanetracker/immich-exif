"""Tests that immich-exif never changes Immich's stored checksum.

Immich's mobile app decides whether a photo is already backed up by comparing
the phone's copy with the checksum Immich stored at upload. Updating that
checksum after an EXIF write made phones upload the same photos again as new
assets, so immich-exif now writes the file and leaves Immich alone.

Run from the repository root:  python -m unittest discover -s tests -t .
"""
import os
import pathlib
import tempfile
import unittest

from src.main import removed_setting_warnings
from src.state_manager import StateManager
from src.sync_engine import ProcessResult, SyncEngine
from tests.test_owner_scope import ME, _asset, _FakeClient

SRC = pathlib.Path(__file__).resolve().parent.parent / "src"


class _ModifyingWriter:
    """Writer that reports a successful write which changed the file."""

    dry_run = False
    encode_faces = False
    last_write_modified_file = False

    def __init__(self):
        self.written = []

    def is_read_only_video(self, path):
        return False

    def is_mislabeled_webp(self, path):
        return False

    def write_metadata(self, path, metadata, previous, recheck=False):
        self.written.append(path)
        self.last_write_modified_file = True
        return True


class WriteLeavesImmichAloneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        photo = os.path.join(self.tmp.name, "a.jpg")
        with open(photo, "wb") as handle:
            handle.write(b"jpeg bytes")
        asset = _asset("a", ME)
        asset["originalPath"] = photo
        asset["exifInfo"] = {"description": "A dog on a beach"}
        self.client = _FakeClient([asset])
        self.writer = _ModifyingWriter()
        self.state = StateManager(os.path.join(self.tmp.name, "state.json"))
        self.engine = SyncEngine(self.client, self.writer, self.state, owner_id=ME)

    def test_a_write_that_changes_the_file_succeeds_without_a_database(self):
        result = self.engine._process_asset("a", {})

        self.assertIs(result, ProcessResult.OK)
        self.assertEqual(len(self.writer.written), 1)
        self.assertEqual(
            self.state.get_asset_metadata("a")["description"], "A dog on a beach"
        )
        # Nothing on the engine talks to Immich's database any more.
        for name in ("_db_conn", "_sync_checksum", "_checksum_conn", "repair_checksums"):
            self.assertFalse(hasattr(self.engine, name), name)

    def test_full_sync_runs_without_database_settings(self):
        for name in ("DB_PASSWORD", "DB_HOSTNAME", "DB_USERNAME"):
            os.environ.pop(name, None)

        processed, errors = self.engine.run_sync()

        self.assertEqual((processed, errors), (1, 0))
        self.engine.close()

    def test_no_source_file_updates_immich_checksums(self):
        for path in SRC.glob("*.py"):
            text = path.read_text(encoding="utf-8").lower()
            self.assertNotIn("psycopg", text, path.name)
            self.assertNotIn("update_immich_checksum", text, path.name)
            self.assertNotIn("set \"checksum\"", text, path.name)


class RemovedSettingWarningTests(unittest.TestCase):
    def test_checksum_repair_turned_on_is_warned_about(self):
        warnings = removed_setting_warnings({"CHECKSUM_REPAIR": "1"})
        self.assertEqual(len(warnings), 1)
        self.assertIn("CHECKSUM_REPAIR", warnings[0])
        self.assertIn("upload them again", warnings[0])

    def test_checksum_repair_turned_off_is_silent(self):
        self.assertEqual(removed_setting_warnings({"CHECKSUM_REPAIR": "0"}), [])

    def test_leftover_database_settings_are_pointed_out(self):
        warnings = removed_setting_warnings({"DB_PASSWORD": "secret"})
        self.assertEqual(len(warnings), 1)
        self.assertIn("DB_", warnings[0])
        self.assertNotIn("secret", warnings[0])

    def test_nothing_configured_means_no_warnings(self):
        self.assertEqual(removed_setting_warnings({}), [])


if __name__ == "__main__":
    unittest.main()
