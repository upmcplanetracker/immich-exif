"""Regression tests for external-boundary failures (files, API, clocks, env).

Each test names the failure it guards against: silent data loss, a crash,
or duplicate work on retry.

Run from the repository root:  python -m unittest discover -s tests -t .
"""
import json
import os
import shutil
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import requests

from src import main as main_mod
from src.config import Config, parse_bool
from src.exif_writer import ExifWriter
from src.face_fetcher import fetch_asset_faces, face_names
from src.immich_client import (
    ImmichApiClient,
    ImmichResponseError,
    _parse_retry_after,
)
from src.state_manager import StateLoadError, StateManager
from src.sync_engine import WATERMARK_OVERLAP, SyncEngine

ME = "11111111-1111-1111-1111-111111111111"


# ----------------------------------------------------------------- helpers
class _FakeEt:
    """Stand-in for ExifToolHelper returning scripted execute() output."""

    def __init__(self, results, keywords=None):
        self.results = list(results)
        self.calls = []
        self._last_stderr = ""
        self.keywords = keywords or {}

    def execute(self, *params):
        self.calls.append(params)
        return self.results.pop(0)

    def get_tags(self, path, tags, params=None):
        return [dict(self.keywords)]


def _writer_with(fake):
    writer = ExifWriter(dry_run=False, keep_backups=False, encode_faces=False)
    writer._et = fake
    return writer


class _Resp:
    def __init__(self, status=200, body=b"{}", headers=None):
        self.status_code = status
        self.content = body
        self.headers = headers or {}

    def json(self):
        return json.loads(self.content)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)


# ------------------------------------------------------------- ExifWriter
class ExifWriterBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.photo = os.path.join(self.tmp.name, "a.jpg")
        with open(self.photo, "wb") as fh:
            fh.write(b"\xff\xd8\xff\xe0 jpeg")

    def test_everything_is_written_by_one_command(self):
        # With a second command for the description, a failure in between left
        # half of the changes in the file without the state knowing.
        fake = _FakeEt(["    1 image files updated"])
        writer = _writer_with(fake)
        ok = writer.write_metadata(
            self.photo,
            {"is_favorite": False, "description": "new"},
            {"is_favorite": True, "description": ""},
        )
        self.assertTrue(ok)
        self.assertEqual(len(fake.calls), 1)
        command = " ".join(fake.calls[0])
        self.assertIn("-XMP:Rating-=5", command)
        self.assertIn("-XMP:Description<=", command)
        self.assertFalse(writer.last_write_skipped_format)
        self.assertTrue(writer.last_write_modified_file)

    def test_keyword_read_failure_fails_the_write(self):
        # A failed read used to return [] and re-add every keyword.
        fake = _FakeEt([])
        fake.get_tags = mock.Mock(side_effect=RuntimeError("exiftool died"))
        writer = _writer_with(fake)
        with self.assertLogs("src.exif_writer", level="ERROR"):
            ok = writer.write_metadata(self.photo, {"albums": ["Trip"]}, {})
        self.assertFalse(ok)
        self.assertFalse(writer.last_write_skipped_format)
        self.assertEqual(fake.calls, [])

    def test_keyword_add_is_idempotent(self):
        fake = _FakeEt([], keywords={})
        writer = _writer_with(fake)
        params = writer._keyword_params(self.photo, {"albums": ["Trip"]}, {}, False)
        self.assertEqual(params, ["-IPTC:Keywords-=Trip", "-IPTC:Keywords+=Trip"])

    def test_keep_keywords_only_adds(self):
        before, after = {"albums": ["Old", "Trip"]}, {"albums": ["New", "Trip"]}
        on_disk = {"IPTC:Keywords": ["Old", "Trip", "Mine"]}

        def params(keep, current=after, previous=before, recheck=False):
            writer = ExifWriter(dry_run=False, keep_backups=False,
                                encode_faces=False, keep_keywords=keep)
            writer._et = _FakeEt([], keywords=on_disk)
            return writer._keyword_params(self.photo, current, previous, False, recheck)

        add = ["-IPTC:Keywords-=New", "-IPTC:Keywords+=New"]
        self.assertEqual(params(False), ["-IPTC:Keywords-=Old", *add])
        self.assertEqual(params(True), add)
        # Out of its last album: nothing to write, so the file isn't touched.
        self.assertEqual(params(False, {"albums": []}), ["-IPTC:Keywords-=Old", "-IPTC:Keywords-=Trip"])
        self.assertEqual(params(True, {"albums": []}), [])
        # A replaced file gets its keywords back in either case.
        self.assertEqual(params(True, after, after, recheck=True), add)

    def test_keep_keywords_leaves_faces_alone(self):
        writer = ExifWriter(dry_run=False, keep_backups=False,
                            encode_faces=True, keep_keywords=True)
        writer._et = _FakeEt([], keywords={"XMP:PersonInImage": ["Wrong Person"]})
        face = [{"name": "Wrong Person"}]
        self.assertEqual(
            writer._face_params(self.photo, {"faces": []}, {"faces": face}, False),
            ["-XMP:PersonInImage-=Wrong Person"])

    def test_a_photo_out_of_its_album_is_up_to_date_without_a_write(self):
        fake = _FakeEt([])
        writer = ExifWriter(dry_run=False, keep_backups=False,
                            encode_faces=False, keep_keywords=True)
        writer._et = fake
        self.assertTrue(writer.write_metadata(self.photo, {"albums": []}, {"albums": ["Trip"]}))
        self.assertFalse(writer.last_write_modified_file)
        self.assertEqual(fake.calls, [])

    def test_stale_exiftool_tmp_is_removed(self):
        tmp = self.photo + "_exiftool_tmp"
        with open(tmp, "wb") as fh:
            fh.write(b"partial")
        old = datetime.now().timestamp() - 3600
        os.utime(tmp, (old, old))
        with self.assertLogs("src.exif_writer", level="WARNING"):
            self.assertTrue(ExifWriter._clear_stale_exiftool_tmp(self.photo))
        self.assertFalse(os.path.exists(tmp))

    def test_recent_exiftool_tmp_is_left_alone(self):
        tmp = self.photo + "_exiftool_tmp"
        open(tmp, "wb").close()
        with self.assertLogs("src.exif_writer", level="ERROR"):
            self.assertFalse(ExifWriter._clear_stale_exiftool_tmp(self.photo))
        self.assertTrue(os.path.exists(tmp))

    def test_staging_copy_name_is_fixed_and_leftover_replaced(self):
        heic = os.path.join(self.tmp.name, "IMG.HEIC")
        with open(heic, "wb") as fh:
            fh.write(b"\xff\xd8\xff jpeg-in-heic")
        staging = ExifWriter._staging_path(heic)
        with open(staging, "wb") as fh:
            fh.write(b"orphan from a killed run")
        writer = ExifWriter(dry_run=False, keep_backups=True)

        def passes(path, params, tag_dict, force_overwrite):
            self.assertEqual(path, staging)
            with open(path, "ab") as fh:
                fh.write(b"+tags")
            return True

        with mock.patch.object(writer, "_perform_write", side_effect=passes), \
                self.assertLogs("src.exif_writer", level="WARNING"):
            self.assertTrue(writer._write_jpeg_with_extension_override(
                heic, ["-XMP:Rating=5"], {}))
        with open(heic, "rb") as fh:
            self.assertEqual(fh.read(), b"\xff\xd8\xff jpeg-in-heic+tags")
        with open(heic + "_original", "rb") as fh:
            self.assertEqual(fh.read(), b"\xff\xd8\xff jpeg-in-heic")
        self.assertFalse(os.path.exists(staging))
        leftovers = [n for n in os.listdir(self.tmp.name) if n.endswith(".part")]
        self.assertEqual(leftovers, [])

    @unittest.skipUnless(shutil.which("exiftool"), "exiftool not installed")
    def test_real_exiftool_round_trip(self):
        jpg = os.path.join(self.tmp.name, "real.jpg")
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow not installed")
        Image.new("RGB", (8, 8)).save(jpg)
        writer = ExifWriter(dry_run=False, keep_backups=False, encode_faces=False)
        self.addCleanup(writer.close)
        # Favorite off on a file with no rating: ExifTool reports the first
        # pass "unchanged"; the description must still be written.
        self.assertTrue(writer.write_metadata(
            jpg,
            {"is_favorite": False, "description": "hello"},
            {"is_favorite": True, "description": ""},
        ))
        # The same keyword write twice (a retry with stale state) must not
        # store the keyword twice.
        for _ in range(2):
            self.assertTrue(writer.write_metadata(
                jpg, {"albums": ["Trip"]}, {"albums": []}))
        tags = writer._get_et().get_tags(
            jpg, tags=["IPTC:Keywords", "EXIF:ImageDescription"])[0]
        self.assertEqual(tags.get("Keywords"), "Trip")
        self.assertEqual(tags.get("ImageDescription"), "hello")


# ------------------------------------------------------------ face fetcher
class FaceFetcherTests(unittest.TestCase):
    def test_named_face_without_box_keeps_its_name(self):
        body = [
            {"person": {"name": "Ann"}},  # no box fields at all
            {"person": "garbage", "boundingBoxX1": 1},
            {"person": {"name": "Bob"}, "boundingBoxX1": 0, "boundingBoxY1": 0,
             "boundingBoxX2": 5, "boundingBoxY2": 5,
             "imageWidth": 10, "imageHeight": 10},
        ]
        resp = _Resp(body=json.dumps(body).encode())
        with mock.patch("src.face_fetcher.ImmichSession.get", return_value=resp):
            faces = fetch_asset_faces("a1", "k", "http://immich")
        self.assertEqual(face_names(faces), ["Ann", "Bob"])


# ------------------------------------------------------------ Immich client
class ImmichClientBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.client = ImmichApiClient("http://immich.invalid", ["key"], max_retries=0)
        self.client._version = (3, 0)  # as for Immich 3
        self.client._check_album_filter = lambda: None
        self.addCleanup(self.client.close)

    def _respond(self, *responses):
        self.client.session.request = mock.Mock(side_effect=list(responses))

    def test_empty_asset_body_is_an_error_not_another_owner(self):
        self._respond(_Resp(body=b""))
        with self.assertRaises(ImmichResponseError):
            self.client.get_asset_by_id("a1")

    def test_asset_with_wrong_id_is_an_error(self):
        self._respond(_Resp(body=json.dumps({"id": "other", "ownerId": ME}).encode()))
        with self.assertRaises(ImmichResponseError):
            self.client.get_asset_by_id("a1")

    def test_retry_after_http_date(self):
        future = (datetime.now(timezone.utc) + timedelta(seconds=5)).strftime(
            "%a, %d %b %Y %H:%M:%S GMT")
        self.assertGreater(_parse_retry_after(future), 0)
        self.assertEqual(_parse_retry_after("3"), 3.0)
        self.assertIsNone(_parse_retry_after("soon"))

    def test_server_date_is_recorded(self):
        self._respond(_Resp(body=b"[]", headers={"Date": "Wed, 09 Dec 2026 10:00:00 GMT"}))
        self.client.get_all_albums()
        self.assertEqual(self.client.last_server_time,
                         datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc))

    def test_search_sends_page_size(self):
        self._respond(_Resp(body=json.dumps({"assets": [], "nextPage": None}).encode()))
        list(self.client.get_all_assets_paginated("2026-01-01T00:00:00.000Z"))
        payload = self.client.session.request.call_args.kwargs["json"]
        self.assertEqual(payload["size"], ImmichApiClient.DEFAULT_PAGE_SIZE)

    def test_bad_next_page_raises_instead_of_guessing(self):
        body = {"assets": [{"id": "a1", "ownerId": ME}], "nextPage": "abc"}
        self._respond(_Resp(body=json.dumps(body).encode()))
        with self.assertRaises(ImmichResponseError):
            list(self.client.get_all_assets_paginated())

    def test_untitled_album_is_skipped_not_fatal(self):
        self.client.get_all_albums = lambda: [
            {"id": "a1", "albumName": ""},
            {"id": "a2", "albumName": "Trip"},
        ]
        self.client.get_album_assets_paginated = lambda aid: iter(
            [[{"id": "x", "ownerId": ME}]])
        self.assertEqual(self.client.build_asset_album_map(owner_id=ME),
                         {"x": ["Trip"]})


# ------------------------------------------------------------ StateManager
class StateManagerBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "sync_state.json")

    def _write(self, data):
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump(data, fh) if not isinstance(data, str) else fh.write(data)

    def test_unreadable_file_is_not_overwritten(self):
        self._write({"version": 3, "asset_metadata": {"a": {}}})
        real_open = open

        def failing_open(path, *args, **kwargs):
            if path == self.path:
                raise PermissionError("denied")
            return real_open(path, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=failing_open):
            with self.assertRaises(StateLoadError):
                StateManager(self.path, dry_run=False)
        with open(self.path, encoding="utf-8") as fh:
            self.assertIn('"a"', fh.read())

    def test_non_object_is_quarantined(self):
        self._write([1, 2, 3])
        with self.assertLogs("src.state_manager", level="ERROR"):
            StateManager(self.path, dry_run=False)
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(len([n for n in os.listdir(self.tmp.name)
                              if ".corrupt-" in n]), 1)

    def test_dry_run_never_moves_state(self):
        self._write("{not json")
        with self.assertLogs("src.state_manager", level="ERROR"):
            StateManager(self.path, dry_run=True)
        self.assertTrue(os.path.exists(self.path))

    def test_malformed_entries_and_timestamp_are_dropped(self):
        self._write({
            "version": 3,
            "last_sync_time": "yesterday",
            "asset_metadata": {"good": {"albums": ["A"]}, "bad": None,
                               "bad2": {"albums": "A"}},
            "stats": {"total_synced": "lots", "errors": 2},
        })
        with self.assertLogs("src.state_manager", level="WARNING"):
            state = StateManager(self.path, dry_run=False)
        self.assertEqual(state.get_asset_ids(), {"good"})
        self.assertIsNone(state.get_last_sync_time())
        self.assertEqual(state.get_stats()["total_synced"], 0)
        state.update_stats(total_synced_delta=1, errors_delta=1)

    def test_pending_round_trip(self):
        state = StateManager(self.path, dry_run=False)
        state.set_pending("a", "file_missing", "/x/a.jpg")
        state.save()
        again = StateManager(self.path, dry_run=False)
        self.assertEqual(again.get_pending(),
                         {"a": {"reason": "file_missing", "path": "/x/a.jpg"}})


# -------------------------------------------------------------- SyncEngine
class _Client:
    def __init__(self, assets, server_time=None):
        self.assets = {a["id"]: a for a in assets}
        self.last_server_time = server_time
        self.fetched = []
        self.search_args = []

    def get_current_user(self):
        return {"id": ME}

    def build_asset_album_map(self, owner_id=None):
        return {}

    def get_all_assets_paginated(self, updated_after=None):
        self.search_args.append(updated_after)
        yield list(self.assets.values())

    def get_asset_by_id(self, asset_id):
        self.fetched.append(asset_id)
        return self.assets[asset_id]


class _Writer:
    dry_run = False
    encode_faces = False

    def __init__(self, fail=()):
        self.fail = set(fail)
        self.written = []

    def is_read_only_video(self, path):
        return False

    def is_mislabeled_webp(self, path):
        return False

    def write_metadata(self, path, metadata, previous, recheck=False):
        name = os.path.basename(path)
        if name in self.fail:
            return False
        self.written.append(name)
        return True


class SyncEngineBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.upload = os.path.join(self.tmp.name, "upload")
        os.makedirs(self.upload)
        self.state_path = os.path.join(self.tmp.name, "state.json")

    def _asset(self, asset_id, create=True):
        if create:
            open(os.path.join(self.upload, f"{asset_id}.jpg"), "wb").close()
        return {"id": asset_id, "ownerId": ME, "isFavorite": True,
                "originalPath": f"/upload/{asset_id}.jpg", "exifInfo": {}}

    def _run(self, client, writer, stop_event=None):
        state = StateManager(self.state_path, dry_run=False)
        engine = SyncEngine(client, writer, state,
                            path_mappings=[("/upload", self.upload)], owner_id=ME)
        with self.assertLogs("src.sync_engine", level="INFO"):
            result = engine.run_sync(stop_event=stop_event)
        return result, StateManager(self.state_path, dry_run=False)

    def test_failed_asset_is_queued_and_watermark_advances(self):
        client = _Client([self._asset("ok"), self._asset("bad")])
        (processed, errors), state = self._run(client, _Writer(fail={"bad.jpg"}))
        self.assertEqual((processed, errors), (1, 1))
        self.assertIsNotNone(state.get_last_sync_time())
        self.assertEqual(state.get_pending(), {"bad": {"reason": "error", "path": None}})

        # Next run: search returns nothing new, but the failed asset is retried.
        client.assets = {"bad": client.assets["bad"]}
        client.get_all_assets_paginated = lambda updated_after=None: iter([[]])
        (processed, errors), state = self._run(client, _Writer())
        self.assertEqual((processed, errors), (1, 0))
        self.assertEqual(state.get_pending(), {})

    def test_missing_file_is_rechecked_without_api_calls(self):
        client = _Client([self._asset("gone", create=False)])
        (_, errors), state = self._run(client, _Writer())
        self.assertEqual(errors, 0)
        self.assertEqual(state.get_pending()["gone"]["reason"], "file_missing")

        client.fetched.clear()
        client.get_all_assets_paginated = lambda updated_after=None: iter([[]])
        self._run(client, _Writer())
        self.assertEqual(client.fetched, [], "unchanged missing file needs no GET")

        open(os.path.join(self.upload, "gone.jpg"), "wb").close()
        (processed, _), state = self._run(client, _Writer())
        self.assertEqual(processed, 1)
        self.assertEqual(state.get_pending(), {})

    def test_interrupted_run_queues_the_rest(self):
        client = _Client([self._asset("a"), self._asset("b")])
        stop = threading.Event()
        writer = _Writer()
        original = writer.write_metadata

        def write_then_stop(*args, **kwargs):
            stop.set()
            return original(*args, **kwargs)

        writer.write_metadata = write_then_stop
        _, state = self._run(client, writer, stop_event=stop)
        self.assertEqual(writer.written, ["a.jpg"])
        self.assertEqual(state.get_pending(), {"b": {"reason": "not_reached", "path": None}})

    def test_watermark_uses_earlier_server_clock_minus_overlap(self):
        server = datetime.now(timezone.utc) - timedelta(minutes=10)
        client = _Client([self._asset("a")], server_time=server)
        _, state = self._run(client, _Writer())
        stored = datetime.fromisoformat(
            state.get_last_sync_time().replace("Z", "+00:00"))
        self.assertAlmostEqual(stored.timestamp(),
                               (server - WATERMARK_OVERLAP).timestamp(), delta=1)

    def test_search_result_without_owner_aborts(self):
        asset = self._asset("a")
        del asset["ownerId"]
        client = _Client([asset])
        state = StateManager(self.state_path, dry_run=False)
        engine = SyncEngine(client, _Writer(), state,
                            path_mappings=[("/upload", self.upload)], owner_id=ME)
        with self.assertLogs("src.sync_engine", level="ERROR"):
            self.assertEqual(engine.run_sync(), (0, 1))


# ------------------------------------------------- state path / main / env
class StatePathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = os.path.join(self.tmp.name, "sync_state.json")
        self.logger = mock.Mock()

    def _state(self, path, owner):
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"version": 3, "owner_id": owner, "asset_metadata": {}}, fh)

    def test_positional_file_for_this_user_is_migrated(self):
        second = os.path.join(self.tmp.name, "sync_state.account-2.json")
        self._state(second, ME)
        path = main_mod.resolve_state_path(self.base, ME, 1, False, self.logger)
        self.assertEqual(path, os.path.join(self.tmp.name, f"sync_state.user-{ME}.json"))
        self.assertTrue(os.path.exists(path))
        self.assertFalse(os.path.exists(second))

    def test_pre_owner_file_goes_to_its_position_only(self):
        self._state(self.base, None)
        self.assertFalse(os.path.exists(
            main_mod.resolve_state_path(self.base, ME, 2, False, self.logger)))
        self.assertTrue(os.path.exists(self.base))
        self.assertTrue(os.path.exists(
            main_mod.resolve_state_path(self.base, ME, 1, False, self.logger)))

    def test_dry_run_reads_in_place(self):
        self._state(self.base, ME)
        self.assertEqual(
            main_mod.resolve_state_path(self.base, ME, 1, True, self.logger),
            self.base)
        self.assertTrue(os.path.exists(self.base))

    def test_unsafe_user_id_rejected(self):
        with self.assertRaises(ValueError):
            main_mod.resolve_state_path(self.base, "../../etc/x", 1, False, self.logger)

    def test_fatal_config_error_exits_non_zero(self):
        with mock.patch.dict(os.environ, {"IMMICH_URL": "", "IMMICH_API_KEYS": ""},
                             clear=True), \
                mock.patch("sys.stderr"):
            self.assertEqual(main_mod.main(), 1)


class EnvBoolTests(unittest.TestCase):
    def test_strict_values(self):
        self.assertTrue(parse_bool("X", " Yes ", False))
        self.assertFalse(parse_bool("X", "off", True))
        self.assertTrue(parse_bool("X", "", True))
        with self.assertRaises(ValueError):
            parse_bool("EXIF_DRY_RUN", "fasle", False)

    def test_config_rejects_typo(self):
        env = {"IMMICH_URL": "http://immich", "IMMICH_API_KEYS": "k",
               "EXIF_KEEP_BACKUPS": "nope"}
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(ValueError):
                Config(env_file="")


if __name__ == "__main__":
    unittest.main()
