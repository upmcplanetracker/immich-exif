"""Logs get pasted into bug reports, so they must not hold any part of an API
key, and warnings must not say where a photo was taken.

Run from the repository root:  python -m unittest discover -s tests -t .
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from src.exif_writer import ExifWriter
from src.immich_client import ApiKeyPool, ImmichAuthError
from tests.test_boundaries import ME
from tests.test_boundaries_2 import TempDirCase

GOOD_KEY = "good-key-Zq7X"
BAD_KEY = "bad-key-Wv9K"


class _FakeImmich(BaseHTTPRequestHandler):
    """Knows one user, rejects BAD_KEY, and has nothing else to offer."""

    def _reply(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        status, body = 404, {}
        if self.headers.get("X-API-Key") != GOOD_KEY:
            status = 401
        elif self.path.endswith("/users/me"):
            status, body = 200, {"id": ME, "name": "Eve"}
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = _reply

    def log_message(self, *args):
        pass


class LogPrivacyTests(TempDirCase):
    def test_bad_coordinates_name_the_file_only(self):
        for lat, lon in ((91.2345, 20.6789), ("91.2345x", 20.6789)):
            with self.subTest(lat=lat), \
                    self.assertLogs("src.exif_writer", level="WARNING") as logs:
                self.assertEqual(ExifWriter._location_params(
                    "/photos/a.jpg", {"latitude": lat, "longitude": lon}, {}), [])
            output = "\n".join(logs.output)
            self.assertIn("/photos/a.jpg", output)
            self.assertNotIn("91.2345", output)
            self.assertNotIn("20.6789", output)

    def test_failed_write_names_the_tags_only(self):
        writer = ExifWriter(dry_run=False, keep_backups=False, encode_faces=False)
        with self.assertLogs("src.exif_writer", level="ERROR") as logs:
            writer._log_execute_exception(
                "metadata write", "/photos/a.jpg",
                ["-overwrite_original", "-GPS:GPSLatitude=51.2345",
                 "-XMP:PersonInImage+=Jane Doe", "/photos/a.jpg"], RuntimeError("died"))
        output = "\n".join(logs.output)
        self.assertIn("-GPS:GPSLatitude", output)
        self.assertNotIn("51.2345", output)
        self.assertNotIn("Jane Doe", output)

    def test_rejected_key_is_not_logged(self):
        pool = ApiKeyPool([BAD_KEY])
        with self.assertLogs("src.immich_client", level="WARNING") as logs:
            pool.rotate(BAD_KEY, permanent=True)
        self.assertNotIn(BAD_KEY[-4:], "\n".join(logs.output))
        with self.assertRaises(ImmichAuthError):
            pool.current()

    # The app stops at startup without ExifTool. CI runs this one in the image.
    @unittest.skipUnless(shutil.which("exiftool"), "exiftool not installed")
    def test_whole_cycle_never_logs_part_of_a_key(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeImmich)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        process = subprocess.Popen(
            [sys.executable, "-u", "-m", "src.main"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            env={**os.environ,
                 "IMMICH_URL": f"http://127.0.0.1:{server.server_port}",
                 "IMMICH_API_KEYS": f"{GOOD_KEY},{BAD_KEY}",
                 "STATE_FILE": self.path("sync_state.json"),
                 "HEALTH_FILE": self.path("health"),
                 "LOG_LEVEL": "DEBUG", "LOG_TO_FILE": "0", "EXIF_DRY_RUN": "1",
                 "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"})
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        watchdog = threading.Timer(60, process.kill)
        watchdog.start()
        self.addCleanup(watchdog.cancel)
        lines = []
        for line in process.stdout:
            lines.append(line)
            if "SYNC CYCLE" in line:
                break
        output = "".join(lines)
        self.assertIn("SYNC CYCLE", output)
        self.assertIn("Account 1/2 [Eve] starting", output)
        self.assertIn("Account 2: could not look up its Immich user", output)
        for key in (GOOD_KEY, BAD_KEY):
            self.assertNotIn(key[-4:], output)


if __name__ == "__main__":
    unittest.main()
