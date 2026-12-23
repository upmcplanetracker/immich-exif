"""Tests for capture-date handling (issue #12).

Run from the repository root:  python -m unittest discover -s tests
"""
import unittest

from src.exif_writer import ExifWriter
from src.sync_engine import SyncEngine, _localize_date_time


class LocalizeDateTimeTests(unittest.TestCase):
    """sync_engine._localize_date_time: Immich UTC -> local wall clock."""

    def test_fixed_offset_from_issue(self):
        self.assertEqual(
            _localize_date_time("2025-02-18T03:22:20.000Z", "UTC+7"),
            "2025-02-18T10:22:20+07:00",
        )

    def test_negative_and_half_hour_offsets(self):
        self.assertEqual(
            _localize_date_time("2025-02-18T03:22:20.000Z", "UTC-5"),
            "2025-02-17T22:22:20-05:00",
        )
        self.assertEqual(
            _localize_date_time("2025-02-18T03:22:20.000Z", "UTC+5:30"),
            "2025-02-18T08:52:20+05:30",
        )
        self.assertEqual(
            _localize_date_time("2025-02-18T03:22:20.000Z", "UTC-03:30"),
            "2025-02-17T23:52:20-03:30",
        )
        self.assertEqual(
            _localize_date_time("2025-02-18T03:22:20.000Z", "+07:00"),
            "2025-02-18T10:22:20+07:00",
        )

    def test_utc_zone_keeps_explicit_offset(self):
        self.assertEqual(
            _localize_date_time("2025-02-18T03:22:20.000Z", "UTC"),
            "2025-02-18T03:22:20+00:00",
        )

    def test_iana_zone_respects_dst(self):
        # Requires the system IANA database (or the tzdata package); the
        # localDateTime fallback below covers images without it.
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo("America/New_York")
        except Exception:  # pragma: no cover - environment dependent
            self.skipTest("IANA time zone database not available")
        self.assertEqual(
            _localize_date_time("2025-07-04T16:00:00.000Z", "America/New_York"),
            "2025-07-04T12:00:00-04:00",
        )
        self.assertEqual(
            _localize_date_time("2025-01-04T17:00:00.000Z", "America/New_York"),
            "2025-01-04T12:00:00-05:00",
        )

    def test_unknown_zone_falls_back_to_local_date_time(self):
        self.assertEqual(
            _localize_date_time(
                "2025-02-18T03:22:20.000Z",
                "Not/AZone",
                "2025-02-18T10:22:20.000Z",
            ),
            "2025-02-18T10:22:20+07:00",
        )

    def test_unknown_zone_without_local_date_time_is_utc(self):
        with self.assertLogs("src.sync_engine", level="WARNING"):
            self.assertEqual(
                _localize_date_time("2025-02-18T03:22:20.000Z", "Not/AZone"),
                "2025-02-18T03:22:20+00:00",
            )

    def test_no_time_zone_writes_naive_wall_clock(self):
        # Immich stores offset-less files' wall clock as UTC; don't invent
        # a +00:00 offset for them.
        for tz in (None, ""):
            self.assertEqual(
                _localize_date_time("2025-02-18T03:22:20.000Z", tz),
                "2025-02-18T03:22:20",
            )

    def test_empty_and_unparseable_values(self):
        self.assertEqual(_localize_date_time(None, "UTC+7"), "")
        self.assertEqual(_localize_date_time("", "UTC+7"), "")
        self.assertEqual(_localize_date_time("garbage", "UTC+7"), "garbage")

    def test_map_asset_to_metadata_uses_time_zone(self):
        asset = {
            "id": "a1",
            "localDateTime": "2025-02-18T10:22:20.000Z",
            "exifInfo": {
                "dateTimeOriginal": "2025-02-18T03:22:20.000Z",
                "timeZone": "UTC+7",
            },
        }
        metadata = SyncEngine._map_asset_to_metadata(asset, {})
        self.assertEqual(metadata["date_time"], "2025-02-18T10:22:20+07:00")


class DatetimeParamsTests(unittest.TestCase):
    """exif_writer: what ExifTool is actually told to write."""

    def setUp(self):
        # _datetime_params uses no instance state; skip __init__ so no
        # ExifTool process is started.
        self.writer = ExifWriter.__new__(ExifWriter)

    def params(self, date_time, is_video=False, previous=None):
        return self.writer._datetime_params(
            {"date_time": date_time}, previous or {}, is_video
        )

    def test_photo_keeps_local_time_and_offset(self):
        self.assertEqual(
            self.params("2025-02-18T10:22:20+07:00"),
            [
                "-EXIF:DateTimeOriginal=2025:02:18 10:22:20",
                "-EXIF:CreateDate=2025:02:18 10:22:20",
                "-EXIF:OffsetTimeOriginal=+07:00",
                "-EXIF:OffsetTimeDigitized=+07:00",
                "-EXIF:OffsetTime=+07:00",
            ],
        )

    def test_photo_without_zone_writes_no_offset(self):
        self.assertEqual(
            self.params("2025-02-18T03:22:20"),
            [
                "-EXIF:DateTimeOriginal=2025:02:18 03:22:20",
                "-EXIF:CreateDate=2025:02:18 03:22:20",
            ],
        )

    def test_video_is_written_in_utc(self):
        self.assertEqual(
            self.params("2025-02-18T10:22:20+07:00", is_video=True),
            [
                "-QuickTime:CreateDate=2025:02:18 03:22:20",
                "-QuickTime:ModifyDate=2025:02:18 03:22:20",
            ],
        )

    def test_unchanged_value_writes_nothing(self):
        value = "2025-02-18T10:22:20+07:00"
        self.assertEqual(self.params(value, previous={"date_time": value}), [])

    def test_legacy_utc_state_value_triggers_rewrite(self):
        # Assets synced by older versions have the raw UTC string in state;
        # the new local value differs, so the date gets corrected.
        self.assertTrue(
            self.params(
                "2025-02-18T10:22:20+07:00",
                previous={"date_time": "2025-02-18T03:22:20.000Z"},
            )
        )


if __name__ == "__main__":
    unittest.main()
