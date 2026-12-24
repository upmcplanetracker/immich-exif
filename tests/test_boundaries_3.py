"""Third round of boundary tests: photos that share a path over time, files
still being copied, and what other Immich versions send.

Run from the repository root:  python -m unittest discover -s tests -t .
"""
import json
import os
import re
import subprocess
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

from src.exif_writer import ExifWriter, _ensure_backup
from src.immich_client import (
    ImmichApiClient,
    ImmichResponseError,
    _logged_versions,
    enumerate_all,
)
from src.state_manager import StateManager
from src.sync_engine import SyncEngine
from tests.fixtures import FORMATS, write_sample
from tests.test_boundaries import ME, _Client, _Resp, _Writer
from tests.test_boundaries_2 import META, TempDirCase, needs_exiftool, read_tags


def read_bytes(path):
    with open(path, "rb") as handle:
        return handle.read()


def exiftool(*args):
    return subprocess.run(["exiftool", *args], check=True, capture_output=True,
                          text=True).stdout


def write_other_photo(path):
    """The JPEG sample with a different picture in it."""
    write_sample(path, "jpg")
    data = bytearray(read_bytes(path))
    data[-20] ^= 1
    with open(path, "wb") as handle:
        handle.write(data)
    return path


# ---------------------------------------------------------- real ExifTool
@needs_exiftool
class WriterTests(TempDirCase):
    def writer(self, keep_backups=False, **kwargs):
        writer = ExifWriter(dry_run=False, keep_backups=keep_backups,
                            encode_faces=False, **kwargs)
        self.addCleanup(writer.close)
        return writer

    def test_line_break_in_a_name_never_reaches_another_photo(self):
        victim = write_sample(self.path("a.jpg"), "jpg")
        before = read_bytes(victim)
        odd = write_sample(self.path("a.jpg\nb.jpg"), "jpg")
        writer = self.writer()
        with self.assertLogs("src.exif_writer", level="WARNING"):
            self.assertFalse(writer.write_metadata(odd, META, {}))
        self.assertTrue(writer.last_write_skipped_format)
        self.assertEqual(read_bytes(victim), before)

    def test_repeating_a_write_leaves_the_file_alone(self):
        # As after a kill, or with the state lost: previous is empty.
        writer = self.writer(keep_backups=True)
        for kind in FORMATS:
            with self.subTest(kind):
                path = write_sample(self.path(f"a.{kind}"), kind)
                self.assertTrue(writer.write_metadata(path, META, {}))
                self.assertTrue(writer.last_write_modified_file)
                before = read_bytes(path)
                self.assertTrue(writer.write_metadata(path, META, {}))
                self.assertFalse(writer.last_write_modified_file)
                self.assertEqual(read_bytes(path), before)

    def test_photo_with_its_own_date_and_place_is_not_touched(self):
        path = write_sample(self.path("a.jpg"), "jpg")
        exiftool("-q", "-overwrite_original", "-EXIF:DateTimeOriginal=2025:02:18 10:22:20",
                 "-EXIF:OffsetTimeOriginal=+07:00", "-GPS:GPSLatitude=10.123456",
                 "-GPS:GPSLatitudeRef=S", "-GPS:GPSLongitude=20.25",
                 "-GPS:GPSLongitudeRef=E", path)
        before = read_bytes(path)
        own = {**META, "albums": [], "is_favorite": False, "description": "",
               "latitude": -10.123456}
        writer = self.writer(keep_backups=True)
        self.assertTrue(writer.write_metadata(path, own, {}))
        self.assertEqual(read_bytes(path), before)
        self.assertEqual(os.listdir(self.dir), ["a.jpg"])

        # Each difference is still written.
        for change, tag, expected in (
            ({"latitude": 10.123456}, "GPSLatitude", 10.123456),
            ({"longitude": 20.2502}, "GPSLongitude", 20.2502),
        ):
            self.assertTrue(writer.write_metadata(path, {**own, **change}, {}))
            self.assertAlmostEqual(float(read_tags(path)[tag]), expected, 5)
        writer.write_metadata(path, {**own, "date_time": "2025-02-18T10:22:20+08:00"}, {})
        self.assertIn("+08:00", exiftool("-s3", "-OffsetTimeOriginal", path))

    def test_backup_of_an_earlier_photo_is_not_taken_for_this_one(self):
        # Restoring as the docs describe used to replace the new photo with
        # the deleted one.
        writer = self.writer(keep_backups=True)
        path = write_sample(self.path("a.jpg"), "jpg")
        deleted = read_bytes(path)
        writer.write_metadata(path, META, {})
        os.unlink(path)
        new = read_bytes(write_other_photo(path))
        with self.assertLogs("src.exif_writer", level="WARNING"):
            self.assertTrue(writer.write_metadata(path, META, {}))
        self.assertEqual(read_bytes(path + "_original.1"), deleted)
        self.assertEqual(read_bytes(path + "_original"), new)
        exiftool("-q", "-restore_original", path)
        self.assertEqual(read_bytes(path), new)

    def test_backup_follows_a_moved_photo(self):
        writer = self.writer(keep_backups=True)
        old, new = write_sample(self.path("a.jpg"), "jpg"), self.path("b.jpg")
        original = read_bytes(old)
        writer.write_metadata(old, META, {})
        os.rename(old, new)
        writer.follow_move(old, new)
        writer.write_metadata(new, {**META, "description": "x"}, META)
        self.assertEqual(sorted(os.listdir(self.dir)), ["b.jpg", "b.jpg_original"])
        self.assertEqual(read_bytes(new + "_original"), original)

    def test_backup_stays_if_the_old_path_is_in_use(self):
        writer = self.writer(keep_backups=True)
        old, new = write_sample(self.path("a.jpg"), "jpg"), self.path("b.jpg")
        writer.write_metadata(old, META, {})
        write_sample(new, "jpg")
        writer.follow_move(old, new)
        self.assertTrue(os.path.exists(old + "_original"))
        self.assertFalse(os.path.exists(new + "_original"))

    def test_only_our_own_sidecar_follows_a_moved_photo(self):
        writer = self.writer(sidecar=True)
        for name, theirs in (("a", False), ("b", True)):
            old, new = self.path(f"{name}.jpg"), self.path(f"{name}2.jpg")
            write_sample(old, "jpg")
            writer.write_metadata(old, META, {})
            if theirs:
                exiftool("-q", "-overwrite_original", "-XMP:Label=x", old + ".xmp")
            os.rename(old, new)
            writer.follow_move(old, new)
            self.assertEqual(os.path.exists(new + ".xmp"), not theirs)
            self.assertEqual(os.path.exists(old + ".xmp"), theirs)

    def test_non_ascii_album_is_readable_by_other_programs(self):
        path = write_sample(self.path("a.jpg"), "jpg")
        self.writer().write_metadata(path, {"albums": ["Köln"]}, {})
        self.assertEqual(exiftool("-s3", "-Keywords", path).strip(), "Köln")

    def test_undeclared_text_of_others_is_not_garbled(self):
        writer = self.writer()
        for charset, declared in (("Latin1", ""), ("UTF8", "UTF8")):
            with self.subTest(charset):
                path = write_sample(self.path(f"{charset}.jpg"), "jpg")
                exiftool("-q", "-overwrite_original", "-charset", f"iptc={charset}",
                         "-IPTC:City=Zürich", path)
                writer.write_metadata(path, {"albums": ["Köln"]}, {})
                self.assertEqual(
                    exiftool("-s3", "-CodedCharacterSet", path).strip(), declared)
                self.assertEqual(json.loads(exiftool(
                    "-j", "-charset", f"iptc={charset}", "-City", path))[0]["City"],
                    "Zürich")

    def test_offsets_always_belong_to_the_date(self):
        path = write_sample(self.path("a.jpg"), "jpg")
        exiftool("-q", "-overwrite_original", "-AllDates=2025:02:18 01:00:00",
                 "-OffsetTime*=-05:00", path)
        writer = self.writer()
        tags = ("-s3", "-OffsetTimeOriginal", "-OffsetTimeDigitized", path)
        zoned = {"date_time": "2025-02-18T10:22:20+07:00"}
        writer.write_metadata(path, zoned, {})
        self.assertEqual(exiftool(*tags).split(), ["+07:00", "+07:00"])
        writer.write_metadata(path, {"date_time": "2020-01-01T00:00:00"}, zoned)
        self.assertEqual(exiftool(*tags), "")


class BackupCopyTests(TempDirCase):
    def test_orphaned_partial_copy_is_replaced(self):
        path = write_sample(self.path("a.jpg"), "jpg")

        def killed(src, dst):
            with open(dst, "wb") as handle:
                handle.write(b"partial")
            raise SystemExit

        with mock.patch("src.exif_writer.os.link", side_effect=OSError(1, "no links")):
            # A kill runs no clean-up.
            with mock.patch("src.exif_writer.shutil.copy2", side_effect=killed), \
                    mock.patch("src.exif_writer.os.unlink"), \
                    self.assertRaises(SystemExit):
                _ensure_backup(path)
            self.assertEqual(len(os.listdir(self.dir)), 2)
            _ensure_backup(path)
        self.assertEqual(sorted(os.listdir(self.dir)), ["a.jpg", "a.jpg_original"])


# ---------------------------------------------------------- Immich versions
class FakeImmich:
    """Answers searches like the given Immich version, as strictly.

    Before 3.2 only flat fields exist, from 5 on only filter and cursor; what a
    version doesn't know at the top level it ignores without an error.
    *hidden*: the version can't be read.
    """
    FLAT = {"updatedAfter", "albumIds", "visibility", "page"}

    def __init__(self, *version, ignore_albums=False, hidden=False):
        self.version = version
        self.hidden = hidden
        self.ignore_albums = ignore_albums
        self.searches = []
        # id -> (visibility, album, trashed)
        self.assets = {"t": ("timeline", "al", False), "r": ("archive", "al", False),
                       "z": ("timeline", None, False), "y": ("timeline", None, False),
                       "x": ("timeline", "al", True)}

    def __call__(self, method, url, json=None, **_):
        path = re.sub(r"^https?://[^/]+", "", url)
        if path == "/api/server/version":
            if self.hidden:
                return _Resp(404, b"no such page")
            return self.reply({"major": self.version[0], "minor": self.version[1],
                               "patch": 1})
        if path == "/api/albums":
            return self.reply([{"id": "al", "albumName": "Trip"}])
        assert path == "/api/search/metadata"
        self.searches.append(json)
        version = self.version
        known = {"size"} | (self.FLAT if version < (5, 0) else set()) | (
            {"filter", "cursor"} if version >= (3, 2) else set())
        query = {k: v for k, v in json.items() if k in known}
        structured = "filter" in query
        if structured and self.FLAT & set(query):
            return self.reply({"message": ["cannot be combined"]}, 400)
        if structured:
            conditions = query["filter"]
            if set(conditions) - {"trashedAt", "updatedAt", "albumIds"}:
                return self.reply({"message": ["Unrecognized key"]}, 400)
            albums = conditions.get("albumIds", {}).get("any")
            with_trash = conditions.get("trashedAt") != {"eq": None}
            offset = int(query.get("cursor", "c0")[1:])
        else:
            albums, with_trash = query.get("albumIds"), False
            offset = (query.get("page", 1) - 1) * query["size"]
        wanted = query.get("visibility") or ("timeline" if version < (3, 0) else None)
        if self.ignore_albums:
            albums = None
        if albums and albums != ["al"] and version >= (3, 0):
            return self.reply({"message": "Not found or no album.read access"}, 400)
        found = [{"id": i, "ownerId": ME, "originalPath": "x" * 100}
                 for i, (visibility, album, trashed) in self.assets.items()
                 if wanted in (None, visibility) and (not albums or album in albums)
                 and (with_trash or not trashed)]
        end = offset + query["size"]
        more = end < len(found)
        page = {"items": found[offset:end], "nextPage": None}
        if version >= (3, 2):
            page["nextCursor"] = f"c{end}" if more and structured else None
        if more and not structured and version < (5, 0):
            page["nextPage"] = str(end // query["size"] + 1)
        return self.reply({"assets": page})

    @staticmethod
    def reply(body, status=200):
        return _Resp(status, json.dumps(body).encode())


VERSIONS = ((2, 4), (3, 0), (3, 1), (3, 2), (4, 0), (5, 0))


class ImmichVersionTests(unittest.TestCase):
    def setUp(self):
        _logged_versions.clear()

    def client(self, server):
        client = ImmichApiClient("http://immich.invalid", ["key"], max_retries=0)
        self.addCleanup(client.close)
        client.session.request = server
        client.DEFAULT_PAGE_SIZE = 2
        return client

    def test_every_version_gives_the_same_library(self):
        # Archived photos are in it, trashed ones are not, over several pages.
        for version in VERSIONS:
            with self.subTest(version):
                server = FakeImmich(*version)
                client = self.client(server)
                self.assertEqual(client.build_asset_album_map(owner_id=ME),
                                 {"t": ["Trip"], "r": ["Trip"]})
                self.assertEqual(set(enumerate_all(client.get_all_assets_paginated)),
                                 {"t", "r", "z", "y"})
                self.assertEqual(all("filter" in q for q in server.searches),
                                 version >= (3, 2))

    def test_incremental_search_sends_the_time(self):
        when = "2026-01-01T00:00:00.000Z"
        for version, expected in (
            ((3, 0), {"updatedAfter": when, "size": 2, "page": 1}),
            ((3, 2), {"filter": {"trashedAt": {"eq": None}, "updatedAt": {"gte": when}},
                      "size": 2}),
        ):
            server = FakeImmich(*version)
            next(self.client(server).get_all_assets_paginated(when))
            self.assertEqual(server.searches, [expected])

    def test_unreadable_version_is_found_out_by_a_search(self):
        for version in VERSIONS:
            _logged_versions.clear()
            with self.subTest(version), \
                    self.assertLogs("src.immich_client", level="WARNING") as logs:
                server = FakeImmich(*version, hidden=True)
                client = self.client(server)
                self.assertEqual(client.build_asset_album_map(owner_id=ME),
                                 {"t": ["Trip"], "r": ["Trip"]})
                self.assertEqual(set(enumerate_all(client.get_all_assets_paginated)),
                                 {"t", "r", "z", "y"})
                self.assertIn("unknown version", logs.output[0])
                self.assertEqual(all("filter" in q for q in server.searches),
                                 version >= (3, 2))

    def test_update_during_a_run_aborts(self):
        server = FakeImmich(3, 1)
        client = self.client(server)
        pages = client.get_all_assets_paginated()
        next(pages)
        server.version = (5, 0)
        with self.assertRaisesRegex(ImmichResponseError, "updated during"):
            next(pages)

    def test_version_and_api_are_logged_once(self):
        for version, api, note in (((3, 1), "old API", True), ((3, 4), "new API", True),
                                   ((4, 0), "new API", False)):
            with self.subTest(version), \
                    self.assertLogs("src.immich_client", level="INFO") as logs:
                for _ in range(2):  # two sync cycles
                    self.client(FakeImmich(*version))._server_version()
            text = "\n".join(logs.output)
            self.assertEqual(text.count(f"Immich {version[0]}.{version[1]}.1: using the {api}"), 1)
            self.assertEqual(text.count("consider updating"), int(note))

    def test_ignored_album_filter_aborts(self):
        for version in VERSIONS:
            client = self.client(FakeImmich(*version, ignore_albums=True))
            with self.subTest(version), self.assertRaisesRegex(
                    ImmichResponseError, "album filter"):
                client.build_asset_album_map(owner_id=ME)

    def test_odd_cursor_aborts(self):
        for page, message in (({}, "no nextCursor"), ({"nextCursor": "c"}, "twice")):
            client = self.client(lambda *_, page=page, **__: FakeImmich.reply(
                {"assets": {"items": [{"id": "a"}], **page}}))
            client._version = (4, 0)
            with self.assertRaisesRegex(ImmichResponseError, message):
                list(client.get_all_assets_paginated())

    def test_listing_keeps_only_what_is_used(self):
        found = enumerate_all(self.client(FakeImmich(3, 0)).get_all_assets_paginated)
        self.assertEqual(found["t"], {"id": "t", "ownerId": ME})


# ------------------------------------------------------------------ state
class StateTests(TempDirCase):
    ENTRY = {"albums": ["Trip"], "original_path": "/a.jpg"}

    def state(self):
        return StateManager(self.path("s.json"), dry_run=False)

    def test_database_deleted_during_a_run_is_written_in_full(self):
        state = self.state()
        state.set_asset_metadata("a", self.ENTRY)
        state.set_pending("p", "error")
        state.save()
        os.unlink(self.path("s.sqlite3"))
        state.set_asset_metadata("b", self.ENTRY)
        state.save()
        again = self.state()
        self.assertEqual(again.get_asset_ids(), {"a", "b"})
        self.assertIn("p", again.get_pending())

    def test_dropped_entries_are_queued(self):
        with open(self.path("s.json"), "w", encoding="utf-8") as handle:
            json.dump({"version": 3, "tag_rules": 2, "pending": {
                "later": {"reason": "from_a_newer_version"}},
                "asset_metadata": {"ok": self.ENTRY, "bad": {"albums": 5}}}, handle)
        with self.assertLogs("src.state_manager", level="WARNING"):
            self.state()
        self.assertEqual({k: v["reason"] for k, v in self.state().get_pending().items()},
                         {"bad": "not_reached", "later": "not_reached"})


# ----------------------------------------------------------------- engine
class _AlbumClient(_Client):
    albums = {}

    def build_asset_album_map(self, owner_id=None):
        return self.albums


class EngineCase(TempDirCase):
    def asset(self, asset_id, **extra):
        path = self.path(f"{asset_id}.jpg")
        write_sample(path, "jpg")
        return {"id": asset_id, "ownerId": ME, "isFavorite": True,
                "originalPath": path, "exifInfo": {}, **extra}

    def run_sync(self, client, writer=None, **kwargs):
        state = StateManager(self.path("state.json"), dry_run=False)
        engine = SyncEngine(client, writer or _Writer(), state, owner_id=ME, **kwargs)
        with self.assertLogs("src", level="INFO"):
            result = engine.run_sync()
        return result, StateManager(self.path("state.json"), dry_run=False)


class EngineTests(EngineCase):
    def test_file_still_being_copied_is_left_for_later(self):
        # ExifTool would replace it with a tagged copy of the first half.
        client, writer = _Client([self.asset("a")]), _Writer()
        result, state = self.run_sync(client, writer, settle_seconds=60)
        self.assertEqual((result, writer.written), ((0, 0), []))
        self.assertIn("a", state.get_pending())

        an_hour_ago = time.time() - 3600
        os.utime(self.path("a.jpg"), (an_hour_ago, an_hour_ago))
        client.get_all_assets_paginated = lambda updated_after=None: iter([[]])
        result, state = self.run_sync(client, writer, settle_seconds=60)
        self.assertEqual((result, writer.written), ((1, 0), ["a.jpg"]))
        self.assertEqual(state.get_pending(), {})

    def test_trashed_photo_keeps_its_album_names(self):
        client, writer = _AlbumClient([self.asset("a")]), _Writer()
        client.albums = {"a": ["Trip"]}
        self.run_sync(client, writer)
        client.albums = {}
        client.assets["a"]["isTrashed"] = True
        client.get_all_assets_paginated = lambda updated_after=None: iter([[]])
        _, state = self.run_sync(client, writer)
        self.assertEqual(writer.written, ["a.jpg"])
        self.assertEqual(state.get_asset_metadata("a")["albums"], ["Trip"])
        # Not looked up again until Immich reports it as restored.
        fetched = len(client.fetched)
        self.run_sync(client, writer)
        self.assertEqual(len(client.fetched), fetched)

    def test_field_that_is_not_sent_keeps_its_value(self):
        exif = {"description": "x", "latitude": 1, "longitude": 2,
                "dateTimeOriginal": "2025-01-01T00:00:00.000Z"}
        client, writer = _Client([self.asset("a", exifInfo=exif)]), _Writer()
        self.run_sync(client, writer)
        del client.assets["a"]["isFavorite"]
        client.assets["a"]["exifInfo"] = {"make": "Canon"}
        _, state = self.run_sync(client, writer)
        self.assertEqual(writer.written, ["a.jpg"])
        self.assertTrue(state.get_asset_metadata("a")["is_favorite"])
        # null, on the other hand, is a value.
        client.assets["a"]["exifInfo"] = {**exif, "description": None}
        _, state = self.run_sync(client, writer)
        self.assertEqual(state.get_asset_metadata("a")["description"], "")

    def test_missing_album_photo_is_rechecked_without_api_calls(self):
        client = _AlbumClient([self.asset("a")])
        client.albums = {"a": ["Trip"]}
        os.unlink(self.path("a.jpg"))
        self.run_sync(client)
        client.get_all_assets_paginated = lambda updated_after=None: iter([[]])
        _, state = self.run_sync(client)
        self.assertEqual(client.fetched, ["a"])
        write_sample(self.path("a.jpg"), "jpg")
        _, state = self.run_sync(client)
        self.assertEqual(state.get_asset_metadata("a")["albums"], ["Trip"])

    def test_queue_is_not_copied_for_every_asset(self):
        # With 50,000 queued, that alone took over an hour.
        client = _Client([self.asset(f"a{i}") for i in range(20)])
        with mock.patch.object(StateManager, "get_pending", autospec=True,
                               side_effect=StateManager.get_pending) as copies:
            self.run_sync(client)
        self.assertLess(copies.call_count, 5)

    @needs_exiftool
    def test_moved_photo_brings_its_backup(self):
        client = _Client([self.asset("a")])
        original = read_bytes(self.path("a.jpg"))
        writer = ExifWriter(dry_run=False, keep_backups=True, encode_faces=False)
        self.addCleanup(writer.close)
        self.run_sync(client, writer)
        moved = self.path("moved.jpg")
        os.rename(self.path("a.jpg"), moved)
        client.assets["a"]["originalPath"] = moved
        self.run_sync(client, writer)  # nothing to write, but moved all the same
        self.assertEqual(read_bytes(moved + "_original"), original)
        self.assertFalse(os.path.exists(self.path("a.jpg_original")))


@needs_exiftool
class ReplacedFileTests(EngineCase):
    """Something other than immich-exif wrote the file after we did."""
    EXIF = {"description": "Old caption", "latitude": 40.5, "longitude": -79.9,
            "dateTimeOriginal": "2025-02-18T15:22:20.000Z", "timeZone": "UTC-5"}

    def setUp(self):
        super().setUp()
        self.photo = self.path("a.jpg")
        self.client = _AlbumClient([self.asset("a", exifInfo=dict(self.EXIF))])
        self.client.albums = {"a": ["Trip"]}
        self.writer = ExifWriter(dry_run=False, keep_backups=False, encode_faces=False)
        self.addCleanup(self.writer.close)
        self.sync()

    def sync(self):
        return self.run_sync(self.client, self.writer)

    def immich_reads_the_file(self):
        self.client.assets["a"]["fileModifiedAt"] = datetime.fromtimestamp(
            os.stat(self.photo).st_mtime, timezone.utc).isoformat(timespec="milliseconds")

    def replace(self, *tags):
        write_other_photo(self.photo)
        exiftool("-q", "-overwrite_original", "-XMP:Label=x", *tags, self.photo)
        os.utime(self.photo, (1.7e9, 1.7e9))

    def test_missing_values_are_added_back_once_immich_has_read_it(self):
        self.replace("-Keywords=Mine")
        before = read_bytes(self.photo)
        self.sync()
        self.assertEqual(read_bytes(self.photo), before, "Immich hasn't read it yet")

        self.immich_reads_the_file()
        self.sync()
        tags = read_tags(self.photo)
        self.assertEqual(sorted(tags["Keywords"]), ["Mine", "Trip"])
        self.assertEqual(float(tags["Rating"]), 5)
        self.assertEqual(tags["Description"], "Old caption")
        self.assertAlmostEqual(float(tags["GPSLatitude"]), 40.5, 4)
        self.assertEqual(tags["DateTimeOriginal"], "2025:02:18 10:22:20")

        # And that settles it.
        self.immich_reads_the_file()
        after = read_bytes(self.photo)
        result, _ = self.sync()
        self.assertEqual((result, read_bytes(self.photo)), ((0, 0), after))

    def test_newer_caption_in_the_file_is_not_overwritten(self):
        self.replace("-EXIF:ImageDescription=New", "-XMP:Description=New")
        # An album change is written meanwhile, but not our old caption.
        self.client.albums = {"a": ["Trip", "Best"]}
        self.sync()
        tags = read_tags(self.photo)
        self.assertEqual(sorted(tags["Keywords"]), ["Best", "Trip"])
        self.assertEqual(tags["Description"], "New")
        self.assertNotIn("GPSLatitude", tags)

        self.client.assets["a"]["exifInfo"]["description"] = "New"
        self.immich_reads_the_file()
        self.sync()
        tags = read_tags(self.photo)
        self.assertEqual(tags["Description"], "New")
        self.assertIn("GPSLatitude", tags)

    def test_rating_given_elsewhere_is_kept(self):
        self.replace("-XMP:Rating=3")
        self.immich_reads_the_file()
        self.sync()
        tags = read_tags(self.photo)
        self.assertEqual((float(tags["Rating"]), tags["Keywords"]), (3, "Trip"))

    def test_leaving_an_album_still_removes_its_name(self):
        self.replace("-Keywords=Trip", "-Keywords=Mine")
        self.immich_reads_the_file()
        self.client.albums = {}
        self.sync()
        self.assertEqual(read_tags(self.photo)["Keywords"], "Mine")

    def test_touched_file_is_checked_but_not_written(self):
        os.utime(self.photo, (1.7e9, 1.7e9))
        self.immich_reads_the_file()
        before = read_bytes(self.photo)
        self.assertEqual(self.sync()[0], (1, 0))
        self.assertEqual(read_bytes(self.photo), before)
        self.assertEqual(self.sync()[0], (0, 0))

    def test_state_without_signatures_starts_from_the_file_as_it_is(self):
        state = StateManager(self.path("state.json"), dry_run=False)
        entry = dict(state.get_asset_metadata("a"))
        del entry["_file"]
        state.set_asset_metadata("a", entry)
        state.save()
        self.replace()
        self.immich_reads_the_file()
        before = read_bytes(self.photo)
        _, state = self.sync()
        self.assertEqual(read_bytes(self.photo), before)
        self.assertEqual(state.get_asset_metadata("a")["_file"][1], int(1.7e18))


if __name__ == "__main__":
    unittest.main()
