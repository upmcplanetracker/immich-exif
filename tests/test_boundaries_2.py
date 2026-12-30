"""Second round of boundary tests, mostly against a real ExifTool.

Fakes hid the worst of these: ExifTool reports success for tags a format can't
store, and PyExifTool never notices that the process has died.

Run from the repository root:  python -m unittest discover -s tests -t .
"""
import errno
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import requests

from src import exif_writer as writer_mod
from src import main as main_mod
from src.config import Config
from src.exif_writer import ExifWriter, recover_interrupted_write
from src.immich_client import (
    ImmichApiClient,
    ImmichResponseError,
    ImmichServerError,
    SyncInterrupted,
    enumerate_all,
    is_immich_not_found,
)
from src.state_manager import StateLoadError, StateManager, database_path
from src.sync_engine import SyncEngine, _localize_date_time
from tests.fixtures import FORMATS, write_sample
from tests.test_boundaries import ME, _Client, _FakeEt, _Resp, _Writer

needs_exiftool = unittest.skipUnless(shutil.which("exiftool"), "exiftool not installed")

META = {
    "albums": ["Trip", "2024.10"], "is_favorite": True, "description": "héllo\nworld",
    "latitude": -10.5, "longitude": 20.25, "date_time": "2025-02-18T10:22:20+07:00",
    "faces": None,
}


def read_tags(path):
    """Read tags with a fresh ExifTool, independent of the code under test."""
    out = subprocess.run(
        ["exiftool", "-j", "-n", "-api", "StructFormat=JSONQ", "-Keywords",
         "-Subject", "-Rating", "-Description", "-GPSLatitude", "-GPSLongitude",
         "-DateTimeOriginal", "-CreateDate", path],
        check=True, capture_output=True, text=True).stdout
    return json.loads(out)[0]


class TempDirCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def path(self, name):
        return os.path.join(self.dir, name)


# ---------------------------------------------------------- real ExifTool
class MissingExifToolTests(unittest.TestCase):
    def test_missing_exiftool_is_named(self):
        with mock.patch("src.exif_writer.ExifToolHelper", side_effect=FileNotFoundError("exiftool")):
            with self.assertRaisesRegex(RuntimeError, "ExifTool is not installed"):
                ExifWriter(dry_run=True).check_exiftool()


@needs_exiftool
class RealExifToolTests(TempDirCase):
    def writer(self, keep_backups=False):
        writer = ExifWriter(dry_run=False, keep_backups=keep_backups, encode_faces=False)
        self.addCleanup(writer.close)
        return writer

    def test_too_old_exiftool_is_refused(self):
        writer = self.writer()
        self.assertRegex(writer.check_exiftool(), r"^\d+\.\d+")
        for version, ok in (("12.99", False), ("13.00", True), ("14.01", True)):
            writer._et = mock.Mock(running=True, version=version)
            with self.subTest(version):
                if ok:
                    self.assertEqual(writer.check_exiftool(), version)
                else:
                    with self.assertRaisesRegex(RuntimeError, "12.99 is too old: 13.00"):
                        writer.check_exiftool()

    def test_every_format_gets_every_tag(self):
        # HEIC, AVIF, WebP and GIF used to lose album names, videos favorites
        # and GPS, all reported as success.
        writer = self.writer()
        for kind in FORMATS:
            with self.subTest(kind):
                path = write_sample(self.path(f"a.{kind}"), kind)
                self.assertTrue(writer.write_metadata(path, META, {}))
                tags = read_tags(path)
                albums = tags.get("Keywords") or tags.get("Subject")
                self.assertEqual(sorted(albums), ["2024.10", "Trip"])
                self.assertEqual(float(tags["Rating"]), 5)
                self.assertEqual(tags["Description"], META["description"])
                self.assertAlmostEqual(float(tags["GPSLatitude"]), -10.5, 3)
                self.assertAlmostEqual(float(tags["GPSLongitude"]), 20.25, 3)
                if kind == "mp4":
                    self.assertEqual(tags["CreateDate"], "2025:02:18 03:22:20")
                else:
                    self.assertTrue(
                        tags["DateTimeOriginal"].startswith("2025:02:18 10:22:20"))

                # And everything we wrote can be taken out again.
                empty = {**META, "albums": [], "is_favorite": False,
                         "description": "", "latitude": None, "longitude": None}
                self.assertTrue(writer.write_metadata(path, empty, META))
                tags = read_tags(path)
                for tag in ("Keywords", "Subject", "Rating", "GPSLatitude"):
                    self.assertNotIn(tag, tags)

    def test_numeric_looking_album_is_removed(self):
        # Read back as the number 2024.1, it never matched and stayed forever.
        writer = self.writer()
        path = write_sample(self.path("a.jpg"), "jpg")
        writer.write_metadata(path, {"albums": ["2024.10", "1e5", "true"]}, {})
        writer.write_metadata(path, {"albums": []}, {"albums": ["2024.10", "1e5", "true"]})
        self.assertNotIn("Keywords", read_tags(path))

    def test_unfavorite_keeps_a_rating_set_elsewhere(self):
        writer = self.writer()
        path = write_sample(self.path("a.jpg"), "jpg")
        subprocess.run(["exiftool", "-q", "-overwrite_original", "-XMP:Rating=3", path],
                       check=True)
        self.assertTrue(writer.write_metadata(
            path, {"is_favorite": False}, {"is_favorite": True}))
        self.assertEqual(float(read_tags(path)["Rating"]), 3)

    def test_backup_is_the_untouched_original(self):
        writer = self.writer(keep_backups=True)
        path = write_sample(self.path("a.jpg"), "jpg")
        with open(path, "rb") as fh:
            original = fh.read()
        self.assertTrue(writer.write_metadata(path, META, {}))
        self.assertTrue(writer.write_metadata(path, {**META, "description": "x"}, META))
        with open(path + "_original", "rb") as fh:
            self.assertEqual(fh.read(), original)
        self.assertEqual(read_tags(path)["Description"], "x")

    def test_no_backup_left_when_nothing_changed(self):
        writer = self.writer(keep_backups=True)
        path = write_sample(self.path("a.jpg"), "jpg")
        self.assertTrue(writer.write_metadata(
            path, {"is_favorite": False}, {"is_favorite": True}))
        self.assertEqual(os.listdir(self.dir), ["a.jpg"])

    def test_backup_without_hard_links(self):
        writer = self.writer(keep_backups=True)
        path = write_sample(self.path("a.jpg"), "jpg")
        with open(path, "rb") as fh:
            original = fh.read()
        with mock.patch("src.exif_writer.os.link",
                        side_effect=OSError(errno.EPERM, "no links here")):
            self.assertTrue(writer.write_metadata(path, META, {}))
        with open(path + "_original", "rb") as fh:
            self.assertEqual(fh.read(), original)

    def _kill_during_write(self, writer, path):
        writer._get_et().run()
        pid = writer._et._process.pid
        os.kill(pid, signal.SIGSTOP)  # so the command is still in flight
        threading.Timer(0.3, os.kill, (pid, signal.SIGKILL)).start()
        result = []
        thread = threading.Thread(
            target=lambda: result.append(writer.write_metadata(path, META, {})),
            daemon=True)
        thread.start()
        thread.join(20)
        self.assertFalse(thread.is_alive(), "blocked on a dead ExifTool")
        return result[0]

    def test_killed_exiftool_fails_the_file_and_is_replaced(self):
        writer = self.writer()
        path = write_sample(self.path("a.jpg"), "jpg")
        with self.assertLogs("src.exif_writer", level="ERROR"):
            self.assertFalse(self._kill_during_write(writer, path))
        self.assertFalse(writer.last_write_skipped_format, "must be retried")
        self.assertTrue(writer.write_metadata(path, META, {}))

    def test_silent_exiftool_times_out(self):
        writer = self.writer()
        path = write_sample(self.path("a.jpg"), "jpg")
        writer._get_et().run()
        os.kill(writer._et._process.pid, signal.SIGSTOP)
        with mock.patch.object(writer_mod, "EXIFTOOL_IDLE_TIMEOUT_SECONDS", 0.3), \
                self.assertLogs("src.exif_writer", level="ERROR"):
            self.assertFalse(writer.write_metadata(path, META, {}))
        self.assertTrue(writer.write_metadata(path, META, {}))

    def test_rejected_tag_is_logged(self):
        writer = self.writer()
        path = write_sample(self.path("a.jpg"), "jpg")
        with self.assertLogs("src.exif_writer", level="WARNING") as logs:
            writer._perform_write(
                path, ["-EXIF:DateTimeOriginal=garbage", "-XMP:Rating=5"], {}, True)
        self.assertIn("Invalid date/time", "".join(logs.output))

    def test_damaged_file_is_skipped_but_failing_disk_is_not(self):
        writer = self.writer()
        path = self.path("empty.jpg")
        open(path, "wb").close()
        self.assertFalse(writer.write_metadata(path, META, {}))
        self.assertTrue(writer.last_write_skipped_format)
        with mock.patch("src.exif_writer._is_readable", return_value=False), \
                self.assertLogs("src.exif_writer", level="ERROR"):
            self.assertFalse(writer.write_metadata(path, META, {}))
        self.assertFalse(writer.last_write_skipped_format)


# ------------------------------------------------------ writer, no ExifTool
class WriterTests(TempDirCase):
    def test_flush_failure_is_not_success(self):
        path = write_sample(self.path("a.jpg"), "jpg")
        writer = ExifWriter(dry_run=False, keep_backups=False)
        writer._et = _FakeEt(["    1 image files updated"])
        with mock.patch("src.exif_writer._fsync_file", side_effect=OSError(5, "EIO")), \
                self.assertLogs("src.exif_writer", level="ERROR"):
            self.assertFalse(writer.write_metadata(path, {"is_favorite": True}, {}))

    def test_stale_stderr_does_not_condemn_the_next_file(self):
        path = write_sample(self.path("a.jpg"), "jpg")
        writer = ExifWriter(dry_run=False, keep_backups=False)
        fake = _FakeEt([])
        fake._last_stderr = "Error: Not a valid JPG - other.jpg"
        fake.execute = mock.Mock(side_effect=BrokenPipeError())
        writer._et = fake
        with self.assertLogs("src.exif_writer", level="ERROR"):
            self.assertFalse(writer.write_metadata(path, {"is_favorite": True}, {}))
        self.assertFalse(writer.last_write_skipped_format)

    def test_photo_stranded_by_a_kill_is_restored(self):
        path = self.path("a.jpg")
        for suffix, data in (("_original", b"photo"), ("_exiftool_tmp", b"new")):
            with open(path + suffix, "wb") as fh:
                fh.write(data)
        self.assertTrue(recover_interrupted_write(path))
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b"photo")
        self.assertEqual(sorted(os.listdir(self.dir)), ["a.jpg", "a.jpg_original"])

    def test_deleted_photo_is_not_brought_back(self):
        open(self.path("a.jpg_original"), "wb").close()
        self.assertFalse(recover_interrupted_write(self.path("a.jpg")))
        self.assertFalse(os.path.exists(self.path("a.jpg")))


class DateTests(unittest.TestCase):
    def test_extreme_years(self):
        self.assertEqual(ExifWriter._normalize_datetime("0800-01-01T00:00:00")[0],
                         "0800:01:01 00:00:00")
        self.assertTrue(_localize_date_time("0001-01-01T00:00:00Z", "UTC-5"))
        self.assertTrue(_localize_date_time("9999-12-31T23:59:59Z", "UTC+5"))


# ------------------------------------------------------------ Immich client
class ClientTests(unittest.TestCase):
    def client(self, *responses, **kwargs):
        client = ImmichApiClient("http://immich.invalid", ["key"], max_retries=0, **kwargs)
        self.addCleanup(client.close)
        client.session.request = mock.Mock(side_effect=list(responses))
        client._version = (3, 0)  # as for Immich 3
        client._check_album_filter = lambda: None
        return client

    def test_missing_items_is_an_error_not_an_empty_library(self):
        body = json.dumps({"assets": {"total": 3, "nextPage": None}}).encode()
        with self.assertRaises(ImmichResponseError):
            list(self.client(_Resp(body=body)).get_all_assets_paginated())
        with self.assertRaises(ImmichResponseError):
            list(self.client(_Resp(body=body)).get_album_assets_paginated("a"))

    def test_album_member_without_owner_aborts(self):
        client = self.client()
        client.get_all_albums = lambda: [{"id": "a1", "albumName": "Trip"}]
        client.get_album_assets_paginated = lambda aid: iter([[{"id": "x"}]])
        with self.assertLogs("src.immich_client", level="ERROR"), \
                self.assertRaises(ImmichResponseError):
            client.build_asset_album_map(owner_id=ME)

    def test_asset_shifted_between_pages_is_found(self):
        # "a" is deleted after page 1, so page 2 starts one asset too late.
        library = [{"id": i} for i in "abcd"]
        passes = []

        def pages():
            passes.append(1)
            yield library[:2]
            if len(passes) == 1:
                library.pop(0)
            yield library[2:]

        self.assertEqual(set(enumerate_all(pages)), set("abcd"))

    def test_single_page_is_read_once(self):
        calls = []
        enumerate_all(lambda: calls.append(1) or iter([[{"id": "a"}]]))
        self.assertEqual(len(calls), 1)

    def test_only_immich_can_say_not_found(self):
        gone = b'{"message": "Not found or no asset.read access"}'
        self.assertTrue(is_immich_not_found(_Resp(400, gone)))
        self.assertFalse(is_immich_not_found(_Resp(404, b"404 page not found")))
        # Maintenance mode. Reading it as "deleted" would drop every photo.
        self.assertFalse(is_immich_not_found(_Resp(
            404, b'{"message": "Cannot GET /api/assets/a", "statusCode": 404}')))
        self.assertFalse(is_immich_not_found(_Resp(500, gone)))

    def test_stop_interrupts_a_retry_wait(self):
        stop = threading.Event()
        client = self.client(_Resp(503), _Resp(200), stop_event=stop)
        client.max_retries = 3
        threading.Timer(0.1, stop.set).start()
        started = time.monotonic()
        with mock.patch("src.immich_client.random.uniform", return_value=20), \
                self.assertLogs("src.immich_client", level="WARNING"), \
                self.assertRaises(SyncInterrupted):
            client.get_current_user()
        self.assertLess(time.monotonic() - started, 5)


# ------------------------------------------------------------ StateManager
class StateTests(TempDirCase):
    def state(self, data=None):
        path = self.path("state.json")
        if data is not None:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
        return StateManager(path, dry_run=False)

    def test_stale_mount_is_not_a_first_run(self):
        with mock.patch("builtins.open", side_effect=OSError(errno.ESTALE, "stale")), \
                self.assertRaises(StateLoadError):
            self.state()

    def test_values_older_versions_dropped_are_requeued_once(self):
        def entry(name, **extra):
            return {"albums": ["Trip"], "is_favorite": True, "latitude": 1,
                    "longitude": 2, "original_path": name, **extra}
        old = {"version": 3, "asset_metadata": {
            "jpg": entry("/a.jpg"), "heic": entry("/a.HEIC"), "mp4": entry("/a.mp4"),
            "gone": {"_not_found": True}}}
        with self.assertLogs("src.state_manager", level="WARNING"):
            state = self.state(old)
        self.assertEqual(set(state.get_pending()), {"heic", "mp4", "gone"})
        self.assertEqual(state.get_asset_metadata("jpg"), entry("/a.jpg"))
        self.assertEqual(state.get_asset_metadata("heic")["albums"], [])
        self.assertTrue(state.get_asset_metadata("heic")["is_favorite"])
        self.assertEqual(state.get_asset_metadata("mp4")["albums"], ["Trip"])
        self.assertFalse(state.get_asset_metadata("mp4")["is_favorite"])

        state.clear_pending("heic")
        state.set_asset_metadata("heic", entry("/a.HEIC"))
        state.save()
        again = self.state()
        self.assertNotIn("heic", again.get_pending())
        self.assertEqual(again.get_asset_metadata("heic")["albums"], ["Trip"])


# -------------------------------------------------------------- SyncEngine
class EngineTests(TempDirCase):
    def setUp(self):
        super().setUp()
        self.state_path = self.path("state.json")

    def asset(self, asset_id, **extra):
        path = self.path(f"{asset_id}.jpg")
        if not os.path.exists(path):
            write_sample(path, "jpg")
        return {"id": asset_id, "ownerId": ME, "isFavorite": True,
                "originalPath": path, "exifInfo": {}, **extra}

    def run_sync(self, client, writer=None, stop=None):
        state = StateManager(self.state_path, dry_run=False)
        engine = SyncEngine(client, writer or _Writer(), state, owner_id=ME)
        with self.assertLogs("src", level="INFO") as logs:
            result = engine.run_sync(stop_event=stop)
        return result, StateManager(self.state_path, dry_run=False), "\n".join(logs.output)

    @staticmethod
    def quiet(client):
        """Make the search return nothing new, as on a later run."""
        client.get_all_assets_paginated = lambda updated_after=None: iter([[]])

    def test_unwritable_state_folder_stops_before_any_photo(self):
        writer = _Writer()
        with mock.patch.object(StateManager, "save", side_effect=OSError(28, "ENOSPC")):
            result, _, _ = self.run_sync(_Client([self.asset("a")]), writer)
        self.assertEqual(result, (0, 1))
        self.assertEqual(writer.written, [])

    def test_state_filling_up_mid_run_ends_the_run(self):
        real, calls = StateManager.save, []

        def save(state):
            calls.append(1)
            if len(calls) > 1:
                raise OSError(28, "ENOSPC")
            real(state)

        writer = _Writer()
        with mock.patch.object(StateManager, "save", save), \
                mock.patch("src.sync_engine.PERIODIC_SAVE_EVERY", 1):
            (_, errors), _, _ = self.run_sync(
                _Client([self.asset("a"), self.asset("b")]), writer)
        self.assertEqual(writer.written, ["a.jpg"])
        self.assertEqual(errors, 1)

    def test_proxy_404_is_retried_immich_404_is_not(self):
        for body, pending in ((b"404 page not found", {"a"}),
                              (b'{"message": "Not found"}', set())):
            with self.subTest(body):
                if os.path.exists(database_path(self.state_path)):
                    os.unlink(database_path(self.state_path))
                client = _Client([self.asset("a")])
                client.get_asset_by_id = mock.Mock(
                    side_effect=requests.HTTPError(response=_Resp(404, body)))
                _, state, _ = self.run_sync(client)
                self.assertEqual(set(state.get_pending()), pending)

    def test_returning_asset_keeps_its_keyword_history(self):
        client = _Client([self.asset("a")])
        client.build_asset_album_map = lambda owner_id=None: {"a": ["Trip"]}
        self.run_sync(client)
        fetch = client.get_asset_by_id
        client.get_asset_by_id = mock.Mock(side_effect=requests.HTTPError(
            response=_Resp(400, b'{"message": "Not found"}')))
        self.run_sync(client)
        client.get_asset_by_id = fetch
        client.build_asset_album_map = lambda owner_id=None: {}
        seen = []
        writer = _Writer()
        writer.write_metadata = lambda path, new, old, recheck: seen.append(old["albums"]) or True
        _, state, _ = self.run_sync(client, writer)
        self.assertEqual(seen, [["Trip"]], "needed to remove our old keyword")
        self.assertNotIn("_not_found", state.get_asset_metadata("a"))

    def test_server_going_down_ends_the_run(self):
        client = _Client([self.asset(f"a{i:02}") for i in range(20)])
        client.get_asset_by_id = mock.Mock(side_effect=ImmichServerError("down"))
        client.get_current_user = mock.Mock(side_effect=ImmichServerError("down"))
        _, state, _ = self.run_sync(client)
        self.assertEqual(client.get_asset_by_id.call_count, 5)
        self.assertEqual(len(state.get_pending()), 20)

    def test_bad_assets_do_not_look_like_a_dead_server(self):
        client = _Client([self.asset(f"a{i:02}") for i in range(12)])
        client.get_asset_by_id = mock.Mock(side_effect=ImmichServerError("500"))
        self.run_sync(client)
        self.assertEqual(client.get_asset_by_id.call_count, 12)

    def test_stop_during_a_request_queues_that_asset(self):
        client = _Client([self.asset("a"), self.asset("b")])
        client.get_asset_by_id = mock.Mock(side_effect=SyncInterrupted("stop"))
        (_, errors), state, _ = self.run_sync(client)
        self.assertEqual(errors, 0)
        self.assertEqual(set(state.get_pending()), {"a", "b"})

    def test_future_watermark_forces_a_full_scan(self):
        client = _Client([self.asset("a")])
        self.run_sync(client)
        state = StateManager(self.state_path, dry_run=False)
        state.set_last_sync_time(
            (datetime.now(timezone.utc) + timedelta(days=3)).isoformat())
        state.save()
        self.run_sync(client)
        self.assertTrue(client.search_args[-1].startswith("1800-"))

    def test_absent_exif_info_never_clears_the_photo(self):
        full = {"description": "Dog", "latitude": 1.0, "longitude": 2.0,
                "dateTimeOriginal": "2025-02-18T03:22:20Z"}
        client = _Client([self.asset("a", exifInfo=full)])
        _, before, _ = self.run_sync(client)
        client.assets["a"] = self.asset("a", exifInfo=None)
        writer = _Writer()
        _, after, _ = self.run_sync(client, writer)
        self.assertEqual(writer.written, [])
        self.assertEqual(after.get_asset_metadata("a"), before.get_asset_metadata("a"))
        client.assets["a"] = self.asset("a", exifInfo={**full, "dateTimeOriginal": None})
        self.run_sync(client, writer)
        self.assertEqual(writer.written, [])

    def test_skipped_file_is_written_in_full_once_replaced(self):
        client = _Client([self.asset("a", exifInfo={"description": "Dog"})])
        writer = _Writer()
        writer.is_mislabeled_webp = lambda path: True
        self.run_sync(client, writer)
        del writer.is_mislabeled_webp
        self.run_sync(client, writer)
        self.assertEqual(writer.written, [], "same file: nothing to retry")

        with open(self.path("a.jpg"), "ab") as fh:
            fh.write(b"replaced")
        seen = []
        writer.write_metadata = lambda path, new, old, recheck: seen.append((new, old)) or True
        self.run_sync(client, writer)
        self.assertEqual(seen[0][0]["description"], "Dog")
        self.assertEqual(seen[0][1], {}, "nothing was ever written to it")

    def test_failed_face_lookup_is_retried(self):
        client = _Client([self.asset("a")])
        client.api_url, client._pool = "http://x", mock.Mock()
        writer = _Writer()
        writer.encode_faces = True
        with mock.patch("src.sync_engine.fetch_asset_faces", return_value=None):
            (processed, _), state, _ = self.run_sync(client, writer)
        self.assertEqual(processed, 1, "everything else is still written")
        self.assertEqual(state.get_pending()["a"]["reason"], "faces")

        self.quiet(client)
        with mock.patch("src.sync_engine.fetch_asset_faces",
                        return_value=[{"name": "Ann"}]):
            _, state, _ = self.run_sync(client, writer)
        self.assertEqual(state.get_pending(), {})
        self.assertEqual(state.get_asset_metadata("a")["faces"], [{"name": "Ann"}])

    def test_missing_face_permission_stops_asking(self):
        client = _Client([self.asset(f"a{i:02}") for i in range(20)])
        client.api_url, client._pool = "http://x", mock.Mock()
        writer = _Writer()
        writer.encode_faces = True
        with mock.patch("src.sync_engine.fetch_asset_faces", return_value=None) as faces:
            _, state, _ = self.run_sync(client, writer)
            self.assertEqual(faces.call_count, 5)
            self.assertEqual(len(writer.written), 20)
            self.quiet(client)
            client.fetched.clear()
            _, state, _ = self.run_sync(client, writer)
        self.assertEqual(len(client.fetched), 5)
        self.assertEqual(len(state.get_pending()), 20)

    def test_stranded_photo_is_restored_and_synced(self):
        client = _Client([self.asset("a")])
        os.rename(self.path("a.jpg"), self.path("a.jpg_original"))
        open(self.path("a.jpg_exiftool_tmp"), "wb").close()
        (processed, _), _, _ = self.run_sync(client)
        self.assertEqual(processed, 1)


# --------------------------------------------------------------- main / env
class MainTests(TempDirCase):
    def test_second_instance_is_refused(self):
        base, logger = self.path("sync_state.json"), mock.Mock()
        lock = main_mod.lock_state(base, logger)
        with self.assertRaises(RuntimeError):
            main_mod.lock_state(base, logger)
        lock.close()
        main_mod.lock_state(base, logger).close()

    def test_unreadable_legacy_state_is_not_ignored(self):
        base = self.path("sync_state.json")
        open(base, "w").close()
        with mock.patch("builtins.open", side_effect=OSError(errno.EIO, "io")), \
                self.assertRaises(StateLoadError):
            main_mod.resolve_state_path(base, ME, 1, False, mock.Mock())


class ConfigTests(unittest.TestCase):
    def config(self, **env):
        base = {"IMMICH_URL": "http://immich", "IMMICH_API_KEYS": "k"}
        with mock.patch.dict(os.environ, {**base, **env}, clear=True):
            return Config(env_file="")

    def test_api_suffix_is_optional(self):
        for url in ("http://immich", "http://immich/", "http://immich/api",
                    "http://immich/api/"):
            self.assertEqual(self.config(IMMICH_URL=url).immich_url, "http://immich")

    def test_interval_the_wait_cannot_take(self):
        with self.assertRaises(ValueError):
            self.config(SYNC_INTERVAL="99999999999999")

    def test_env_file_is_never_silently_ignored(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env") as fh, \
                mock.patch.dict("sys.modules", {"dotenv": None}), \
                self.assertRaises(ValueError):
            Config(env_file=fh.name)


if __name__ == "__main__":
    unittest.main()
