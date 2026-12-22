"""The SQLite state store, scheduled full scans, health and XMP sidecars.

Run from the repository root:  python -m unittest discover -s tests -t .
"""
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest import mock

from src import health as health_mod
from src import main as main_mod
from src.exif_writer import ExifWriter
from src.health import Health, check
from src.state_manager import StateLoadError, StateManager, database_path
from src.sync_engine import SyncEngine
from tests.fixtures import FORMATS, write_sample
from tests.test_boundaries import ME, _Client, _Writer
from tests.test_boundaries_2 import META, TempDirCase, needs_exiftool, read_tags


class DatabaseTests(TempDirCase):
    def setUp(self):
        super().setUp()
        self.json_path = self.path("s.json")
        self.db_path = database_path(self.json_path)

    def open(self, dry_run=False):
        return StateManager(self.json_path, dry_run=dry_run)

    def write_json(self):
        with open(self.json_path, "w", encoding="utf-8") as fh:
            json.dump({"version": 3, "tag_rules": 2, "owner_id": ME,
                       "last_sync_time": "2026-01-01T00:00:00Z",
                       "asset_metadata": {"a": {"albums": ["Trip"]}},
                       "pending": {"b": {"reason": "error", "path": None}},
                       "stats": {"total_synced": 7}}, fh)

    def rows(self, table):
        with closing(sqlite3.connect(self.db_path)) as db:
            return db.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()

    def test_json_is_imported_once(self):
        self.write_json()
        state = self.open()
        self.assertFalse(os.path.exists(self.json_path))
        self.assertTrue(os.path.exists(self.json_path + ".migrated"))
        for state in (state, self.open()):
            self.assertEqual(state.get_owner_id(), ME)
            self.assertEqual(state.get_last_sync_time(), "2026-01-01T00:00:00Z")
            self.assertEqual(state.get_asset_metadata("a"), {"albums": ["Trip"]})
            self.assertEqual(set(state.get_pending()), {"b"})
            self.assertEqual(state.get_stats()["total_synced"], 7)

    def test_import_killed_before_its_commit_runs_again(self):
        self.write_json()
        open(self.db_path, "wb").close()
        self.assertEqual(self.open().get_asset_ids(), {"a"})

    def test_failed_import_keeps_the_json(self):
        self.write_json()
        with mock.patch.object(StateManager, "save", side_effect=OSError(28, "ENOSPC")), \
                self.assertRaises(StateLoadError):
            self.open()
        self.assertTrue(os.path.exists(self.json_path))

    def test_dry_run_changes_nothing(self):
        self.write_json()
        self.assertEqual(self.open(dry_run=True).get_asset_ids(), {"a"})
        self.assertEqual(os.listdir(self.dir), ["s.json"])
        self.open()
        before = sorted(os.listdir(self.dir))
        state = self.open(dry_run=True)
        state.set_asset_metadata("x", {})
        state.save()
        self.assertEqual(sorted(os.listdir(self.dir)), before)
        self.assertEqual(self.open().get_asset_ids(), {"a"})

    def test_every_kind_of_change_is_saved(self):
        state = self.open()
        for asset_id in "abcd":
            state.set_asset_metadata(asset_id, {"albums": [asset_id]})
            state.set_pending(asset_id, "error")
        state.save()
        state.set_asset_metadata("a", {"albums": ["new"]})
        state.remove_asset_metadata("b")
        state.mark_not_found("c")
        state.clear_pending("a")
        state.set_last_full_scan("2026-02-01T00:00:00Z")
        state.save()
        again = self.open()
        self.assertEqual(again.get_asset_ids(), {"a", "c", "d"})
        self.assertEqual(again.get_asset_metadata("a"), {"albums": ["new"]})
        self.assertTrue(again.get_asset_metadata("c")["_not_found"])
        self.assertEqual(set(again.get_pending()), {"c", "d"})
        self.assertEqual(again.get_last_full_scan(), "2026-02-01T00:00:00Z")
        again.clear_not_found("c")
        again.save()
        self.assertEqual(self.open().get_asset_metadata("c"), {"albums": ["c"]})
        again.reset_assets()
        again.save()
        self.assertEqual(self.open().get_asset_ids(), set())
        self.assertEqual(self.rows("pending"), [])

    def test_save_writes_only_what_changed(self):
        state = self.open()
        for asset_id in "abc":
            state.set_asset_metadata(asset_id, {})
        state.save()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("UPDATE assets SET metadata = '{\"k\": 1}' WHERE id = 'a'")
        state.set_asset_metadata("b", {"albums": ["new"]})
        state.save()
        self.assertEqual(dict(self.rows("assets"))["a"], '{"k": 1}')

    def test_failed_save_keeps_the_old_state_and_can_be_repeated(self):
        state = self.open()
        state.set_asset_metadata("a", {"albums": ["old"]})
        state.save()
        state.set_asset_metadata("a", {"albums": ["new"]})
        with mock.patch("src.state_manager._META_KEYS", ("no such key",)), \
                self.assertRaises(KeyError):
            state.save()  # fails after the asset rows were written
        self.assertEqual(self.open().get_asset_metadata("a"), {"albums": ["old"]})
        state.save()
        self.assertEqual(self.open().get_asset_metadata("a"), {"albums": ["new"]})

    def test_damaged_database_is_moved_aside(self):
        with open(self.db_path, "wb") as fh:
            fh.write(b"not a database" * 100)
        open(self.db_path + "-journal", "wb").close()
        with self.assertLogs("src.state_manager", level="ERROR"):
            state = self.open()
        self.assertEqual(state.get_asset_ids(), set())
        self.assertFalse(os.path.exists(self.db_path))
        self.assertFalse(os.path.exists(self.db_path + "-journal"))
        self.assertTrue(any(".corrupt-" in n for n in os.listdir(self.dir)))

    def test_locked_database_is_not_a_first_run(self):
        self.open().save()
        with closing(sqlite3.connect(self.db_path, isolation_level=None)) as db:
            db.execute("BEGIN EXCLUSIVE")
            real = sqlite3.connect
            with mock.patch("src.state_manager.sqlite3.connect",
                            lambda *a, **k: real(*a, **{**k, "timeout": 0})), \
                    self.assertRaises(StateLoadError):
                self.open()

    def test_newer_database_is_refused(self):
        self.open().save()
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("PRAGMA user_version=99")
        with self.assertRaises(RuntimeError):
            self.open()

    def test_database_is_private(self):
        self.open().save()
        self.assertEqual(stat.S_IMODE(os.stat(self.db_path).st_mode), 0o600)

    def test_main_finds_the_database(self):
        base = self.path("sync_state.json")
        target = self.path(f"sync_state.user-{ME}.json")
        StateManager(target, dry_run=False).save()
        with open(base, "w", encoding="utf-8") as fh:
            json.dump({"version": 3, "owner_id": ME}, fh)
        self.assertEqual(
            main_mod.resolve_state_path(base, ME, 1, False, mock.Mock()), target)
        self.assertTrue(os.path.exists(base), "an old file must not replace it")
        self.assertEqual(
            main_mod.resolve_state_path(base, ME, 1, False, mock.Mock(), sidecar=True),
            self.path(f"sync_state.user-{ME}.sidecar.json"))


class EngineCase(TempDirCase):
    def asset(self, asset_id="a", kind="jpg", **extra):
        path = self.path(f"{asset_id}.{kind}")
        if not os.path.exists(path):
            write_sample(path, kind)
        return {"id": asset_id, "ownerId": ME, "isFavorite": True,
                "originalPath": path, "exifInfo": {}, **extra}

    def engine(self, client, writer=None, **kwargs):
        state = StateManager(self.path("s.json"), dry_run=False)
        return SyncEngine(client, writer or _Writer(), state, owner_id=ME, **kwargs)


class FullScanTests(EngineCase):
    def scan_was_full(self, interval, last_full_scan="unset"):
        client = _Client([self.asset()])
        engine = self.engine(client, full_scan_interval=interval)
        if last_full_scan != "unset":
            engine.state_manager.set_last_full_scan(last_full_scan)
        engine.run_sync()
        return client.search_args[-1].startswith("1800-")

    def test_schedule(self):
        def ago(**delta):
            return (datetime.now(timezone.utc) - timedelta(**delta)).isoformat()
        self.assertTrue(self.scan_was_full(3600), "first sync")
        self.assertFalse(self.scan_was_full(3600), "first sync counts as one")
        self.assertTrue(self.scan_was_full(3600, ago(hours=2)))
        self.assertFalse(self.scan_was_full(3600, ago(minutes=30)))
        self.assertTrue(self.scan_was_full(3600, ago(hours=-5)), "wrong clock")
        self.assertFalse(self.scan_was_full(0, ago(days=900)), "switched off")

    def test_later_named_person_is_picked_up(self):
        client = _Client([self.asset()])
        client.api_url, client._pool = "http://x", mock.Mock()
        writer = _Writer()
        writer.encode_faces = True
        for name in ("", "Ann"):
            engine = self.engine(client, writer, full_scan_interval=3600)
            engine.state_manager.set_last_full_scan("2020-01-01T00:00:00Z")
            with mock.patch("src.sync_engine.fetch_asset_faces",
                            return_value=[{"name": name}]):
                engine.run_sync()
        self.assertEqual(writer.written, ["a.jpg", "a.jpg"])

    def test_completed(self):
        client = _Client([self.asset()])
        engine = self.engine(client, _Writer(fail={"a.jpg"}))
        engine.run_sync()
        self.assertTrue(engine.completed, "one bad asset is not a failed run")
        client.build_asset_album_map = mock.Mock(side_effect=RuntimeError("down"))
        engine.run_sync()
        self.assertFalse(engine.completed)


class HealthTests(TempDirCase):
    def setUp(self):
        super().setUp()
        self.file = self.path("health.json")
        self.health = Health(self.file)
        self.now = 1000.0
        clock = mock.patch.object(health_mod.time, "monotonic", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def healthy(self):
        return check(self.file)[0]

    def test_waiting_and_overdue(self):
        self.assertFalse(self.healthy(), "nothing written yet")
        self.health.cycle_finished(True, 900)
        self.now += 900
        self.assertTrue(self.healthy())
        self.now += health_mod.WAIT_GRACE_SECONDS + 1
        self.assertFalse(self.healthy())

    def test_long_cycle_is_fine_while_it_moves(self):
        self.health.cycle_started()
        for _ in range(5):
            self.now += health_mod.MAX_ASSET_SECONDS - 1
            self.assertTrue(self.healthy())
            self.health.progress()
        self.now += health_mod.MAX_ASSET_SECONDS + 1
        self.assertFalse(self.healthy())

    def test_repeated_failures(self):
        for expected in (True, True, False):
            self.health.cycle_finished(False, 900)
            self.assertEqual(self.healthy(), expected)
        self.health.cycle_finished(True, 900)
        self.assertTrue(self.healthy())

    def test_unwritable_path_never_raises(self):
        health = Health(self.path("missing/health.json"))
        with self.assertLogs("src.health", level="WARNING") as logs:
            health.cycle_started()
            health.cycle_finished(True, 1)
        self.assertEqual(len(logs.output), 1)

    def test_command(self):
        env = {**os.environ, "HEALTH_FILE": self.file}
        run = ["python3", "-m", "src.health"]
        self.assertEqual(subprocess.run(run, env=env, capture_output=True).returncode, 1)


@needs_exiftool
class SidecarTests(EngineCase):
    def writer(self, **kwargs):
        writer = ExifWriter(dry_run=False, sidecar=True, encode_faces=False, **kwargs)
        self.addCleanup(writer.close)
        return writer

    def test_every_format_and_the_original_is_untouched(self):
        writer = self.writer()
        for kind in FORMATS + ("mkv", "bmp"):  # the last two can't be written to
            with self.subTest(kind):
                path = self.path(f"a.{kind}")
                write_sample(path, kind if kind in FORMATS else "jpg")
                os.chmod(path, 0o640)
                with open(path, "rb") as fh:
                    before, info = fh.read(), os.stat(path)
                self.assertTrue(writer.write_metadata(path, META, {}))
                with open(path, "rb") as fh:
                    self.assertEqual(fh.read(), before)
                self.assertEqual(os.stat(path).st_mtime_ns, info.st_mtime_ns)
                self.assertEqual(stat.S_IMODE(os.stat(path + ".xmp").st_mode), 0o640)
                tags = read_tags(path + ".xmp")
                self.assertEqual(sorted(tags["Subject"]), ["2024.10", "Trip"])
                self.assertEqual(tags["Description"], META["description"])
                self.assertEqual(float(tags["Rating"]), 5)
                self.assertAlmostEqual(float(tags["GPSLatitude"]), -10.5)
                self.assertEqual(tags["DateTimeOriginal"], "2025:02:18 10:22:20+07:00")
        self.assertEqual([n for n in os.listdir(self.dir)
                          if "_original" in n or "staging" in n], [])

    def test_existing_sidecar_is_added_to(self):
        path = write_sample(self.path("a.jpg"), "jpg")
        subprocess.run(["exiftool", "-q", "-XMP:Subject=Mine", "-XMP:Title=Keep",
                        "-o", path + ".xmp"], check=True)
        writer = self.writer()
        self.assertTrue(writer.write_metadata(path, META, {}))
        self.assertTrue(writer.write_metadata(path, {**META, "albums": []}, META))
        self.assertEqual(read_tags(path + ".xmp")["Subject"], "Mine")
        title = subprocess.run(["exiftool", "-s3", "-Title", path + ".xmp"],
                               capture_output=True, text=True).stdout
        self.assertEqual(title.strip(), "Keep")
        self.assertTrue(os.path.exists(path + ".xmp_original"))

    def test_own_sidecar_is_not_backed_up_until_someone_edits_it(self):
        path = write_sample(self.path("a.jpg"), "jpg")
        writer = self.writer()
        for number in range(3):
            self.assertTrue(writer.write_metadata(
                path, {**META, "description": str(number)}, META))
        self.assertEqual(sorted(os.listdir(self.dir)), ["a.jpg", "a.jpg.xmp"])
        subprocess.run(["exiftool", "-q", "-overwrite_original", "-XMP:Title=x",
                        path + ".xmp"], check=True)
        self.assertTrue(writer.write_metadata(path, {**META, "description": "y"}, META))
        self.assertTrue(os.path.exists(path + ".xmp_original"))

    def test_nothing_to_write_makes_no_file(self):
        path = write_sample(self.path("a.jpg"), "jpg")
        self.assertTrue(self.writer().write_metadata(
            path, {"albums": [], "is_favorite": False}, {}))
        self.assertEqual(os.listdir(self.dir), ["a.jpg"])

    def test_dry_run_makes_no_file(self):
        path = write_sample(self.path("a.jpg"), "jpg")
        writer = ExifWriter(dry_run=True, sidecar=True)
        self.addCleanup(writer.close)
        self.assertTrue(writer.write_metadata(path, META, {}))
        self.assertEqual(os.listdir(self.dir), ["a.jpg"])

    def test_failed_write_leaves_no_half_made_sidecar(self):
        path = write_sample(self.path("a.jpg"), "jpg")
        writer = self.writer()
        with mock.patch.object(writer, "_perform_write_passes", return_value=False):
            self.assertFalse(writer.write_metadata(path, META, {}))
        self.assertEqual(os.listdir(self.dir), ["a.jpg"])

    def test_engine_writes_moves_and_recreates(self):
        client = _Client([self.asset(kind="heic")])
        writer = self.writer()
        self.engine(client, writer).run_sync()
        sidecar = self.path("a.heic.xmp")
        self.assertEqual(float(read_tags(sidecar)["Rating"]), 5)

        os.unlink(sidecar)
        self.engine(client, writer).run_sync()
        self.assertTrue(os.path.exists(sidecar), "deleted sidecar is made again")

        os.makedirs(self.path("new"))
        moved = self.path("new/a.heic")
        shutil.move(self.path("a.heic"), moved)
        client.assets["a"]["originalPath"] = moved
        self.engine(client, writer).run_sync()
        self.assertEqual(float(read_tags(moved + ".xmp")["Rating"]), 5)


@needs_exiftool
class VideoLocationTests(TempDirCase):
    def test_video_that_knows_its_location_is_not_rewritten(self):
        path = write_sample(self.path("a.mp4"), "mp4")
        writer = ExifWriter(dry_run=False, keep_backups=False)
        self.addCleanup(writer.close)
        here = {"latitude": 40.5, "longitude": -79.9}
        self.assertTrue(writer.write_metadata(path, here, {}))
        self.assertTrue(writer.last_write_modified_file)
        self.assertTrue(writer.write_metadata(path, {**here, "latitude": 40.5001}, {}))
        self.assertFalse(writer.last_write_modified_file)
        self.assertTrue(writer.write_metadata(path, {**here, "latitude": 41}, {}))
        self.assertAlmostEqual(float(read_tags(path)["GPSLatitude"]), 41, 3)


if __name__ == "__main__":
    unittest.main()
