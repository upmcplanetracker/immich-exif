"""Tests that each API key only processes assets its own Immich user owns.

Immich's metadata search also returns partner assets (partner sharing with
"Show in timeline"), and shared albums expose other users' assets. See
discussion #7.

Run from the repository root:  python -m unittest discover -s tests -t .
"""
import json
import os
import tempfile
import unittest
from unittest import mock

from src.immich_client import ImmichApiClient
from src.state_manager import StateManager
from src.sync_engine import ProcessResult, SyncEngine

ME = "user-me"
PARTNER = "user-partner"


def _asset(asset_id, owner_id):
    return {
        "id": asset_id,
        "ownerId": owner_id,
        "originalPath": f"/upload/{asset_id}.jpg",
        "isFavorite": False,
        "exifInfo": {},
    }


class _FakeClient:
    """Minimal stand-in for ImmichApiClient with partner-visible assets."""

    def __init__(self, assets, me=ME, album_map=None, user_error=None):
        self.assets = {a["id"]: a for a in assets}
        self.me = me
        self.album_map = album_map or {}
        self.user_error = user_error
        self.album_owner_arg = "unset"
        self.fetched = []

    def get_current_user(self):
        if self.user_error:
            raise self.user_error
        return {"id": self.me, "name": "Me"}

    def get_all_assets_paginated(self, updated_after=None):
        # Like Immich: the key's own assets plus partner assets.
        yield list(self.assets.values())

    def build_asset_album_map(self, owner_id=None):
        self.album_owner_arg = owner_id
        return dict(self.album_map)

    def get_asset_by_id(self, asset_id):
        self.fetched.append(asset_id)
        return self.assets[asset_id]


class _FakeWriter:
    dry_run = False
    encode_faces = False
    last_write_modified_file = False

    def __init__(self):
        self.written = []

    def is_read_only_video(self, path):
        return False

    def is_mislabeled_webp(self, path):
        return False

    def write_metadata(self, path, metadata, previous):
        self.written.append(os.path.basename(path))
        return True


class OwnerScopeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self.tmp.name, "sync_state.json")
        self.upload = os.path.join(self.tmp.name, "upload")
        os.makedirs(self.upload)
        for asset_id in ("mine-1", "mine-2", "theirs-1", "theirs-2"):
            with open(os.path.join(self.upload, f"{asset_id}.jpg"), "wb") as fh:
                fh.write(b"x")
        self.assets = [
            _asset("mine-1", ME),
            _asset("mine-2", ME),
            _asset("theirs-1", PARTNER),
            _asset("theirs-2", PARTNER),
        ]
        self.env = mock.patch.dict(os.environ, {"EXIF_DRY_RUN": "0"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def _engine(self, client, owner_id=None):
        self.writer = _FakeWriter()
        self.state = StateManager(state_file_path=self.state_path)
        return SyncEngine(
            client,
            self.writer,
            self.state,
            path_mappings=[("/upload", self.upload)],
            owner_id=owner_id,
        )

    def _write_state(self, asset_ids, owner_id=None):
        state = {
            "version": 3,
            "last_sync_time": "2026-01-01T00:00:00.000Z",
            "asset_metadata": {
                aid: {"albums": [], "original_path": f"/upload/{aid}.jpg"}
                for aid in asset_ids
            },
            "stats": {"total_synced": 0, "last_sync_duration": 0.0, "errors": 0},
        }
        if owner_id is not None:
            state["owner_id"] = owner_id
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump(state, fh)

    def test_sync_only_writes_own_assets(self):
        client = _FakeClient(self.assets)
        engine = self._engine(client)
        processed, errors = engine.run_sync()
        self.assertEqual((processed, errors), (2, 0))
        self.assertEqual(sorted(self.writer.written), ["mine-1.jpg", "mine-2.jpg"])
        self.assertEqual(sorted(client.fetched), ["mine-1", "mine-2"])
        self.assertEqual(engine._other_owner_skipped, 2)
        self.assertEqual(client.album_owner_arg, ME)

    def test_owner_id_is_saved_to_state(self):
        self._engine(_FakeClient(self.assets)).run_sync()
        with open(self.state_path, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(saved["owner_id"], ME)
        self.assertEqual(sorted(saved["asset_metadata"]), ["mine-1", "mine-2"])

    def test_owner_from_constructor_skips_lookup(self):
        client = _FakeClient(self.assets, user_error=RuntimeError("no lookup"))
        processed, errors = self._engine(client, owner_id=ME).run_sync()
        self.assertEqual((processed, errors), (2, 0))

    def test_unknown_owner_aborts_without_writing(self):
        client = _FakeClient(self.assets, user_error=RuntimeError("401"))
        with self.assertLogs("src.sync_engine", level="ERROR"):
            processed, errors = self._engine(client).run_sync()
        self.assertEqual((processed, errors), (0, 1))
        self.assertEqual(self.writer.written, [])

    def test_process_asset_guard_drops_foreign_state_entry(self):
        self._write_state(["theirs-1"], owner_id=ME)
        engine = self._engine(_FakeClient(self.assets), owner_id=ME)
        result = engine._process_asset("theirs-1", {})
        self.assertIs(result, ProcessResult.SKIPPED_OTHER_OWNER)
        self.assertIsNone(self.state.get_asset_metadata("theirs-1"))
        self.assertEqual(self.writer.written, [])

    def test_legacy_state_is_cleaned_of_partner_assets(self):
        # State written before owner scoping: no owner_id, partner entries.
        self._write_state(["mine-1", "theirs-1", "theirs-2", "deleted-1"])
        engine = self._engine(_FakeClient(self.assets))
        self.assertTrue(engine._ensure_owner_scope())
        self.assertEqual(
            self.state.get_asset_ids(), {"mine-1", "deleted-1"},
            "partner entries must be removed; unknown entries are left alone",
        )
        self.assertEqual(self.state.get_owner_id(), ME)
        self.assertIsNotNone(self.state.get_last_sync_time())

    def test_state_for_another_user_is_reset(self):
        self._write_state(["theirs-1", "theirs-2"], owner_id=PARTNER)
        engine = self._engine(_FakeClient(self.assets))
        with self.assertLogs("src.sync_engine", level="WARNING"):
            self.assertTrue(engine._ensure_owner_scope())
        self.assertEqual(self.state.get_asset_ids(), set())
        self.assertIsNone(self.state.get_last_sync_time())
        self.assertEqual(self.state.get_owner_id(), ME)

    def test_checksum_repair_never_sees_partner_assets(self):
        self._write_state(["mine-1", "theirs-1"])
        engine = self._engine(_FakeClient(self.assets))
        engine._checksum_conn = lambda: None  # stop right after the scope check
        engine.repair_checksums()
        self.assertEqual(self.state.get_asset_ids(), {"mine-1"})


class AlbumMapOwnerFilterTests(unittest.TestCase):
    def setUp(self):
        self.client = ImmichApiClient("http://immich.invalid", ["key"])
        albums = [
            {"id": "a1", "albumName": "Mine"},
            {"id": "a2", "albumName": "Shared by partner"},
        ]
        album_assets = {
            "a1": [[_asset("mine-1", ME), _asset("theirs-1", PARTNER)]],
            "a2": [[_asset("mine-2", ME), _asset("theirs-2", PARTNER)]],
        }
        self.client.get_all_albums = lambda: albums
        self.client.get_album_assets_paginated = lambda aid: iter(album_assets[aid])

    def tearDown(self):
        self.client.close()

    def test_owner_filter_keeps_own_assets_in_shared_albums(self):
        mapping = self.client.build_asset_album_map(owner_id=ME)
        self.assertEqual(
            mapping, {"mine-1": ["Mine"], "mine-2": ["Shared by partner"]}
        )

    def test_no_owner_maps_everything(self):
        mapping = self.client.build_asset_album_map()
        self.assertEqual(
            set(mapping), {"mine-1", "mine-2", "theirs-1", "theirs-2"}
        )


if __name__ == "__main__":
    unittest.main()
