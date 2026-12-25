"""The API key must not follow a redirect to another server, and neither a key
nor a password in IMMICH_URL may reach the log.

Run from the repository root:  python -m unittest discover -s tests -t .
"""
import logging
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from src.face_fetcher import fetch_asset_faces
from src.http_safety import RedactingFormatter, redact
from src.immich_client import ImmichApiClient, ImmichServerError

KEY = "secret-key-Zq7X"


class RedirectTests(unittest.TestCase):
    def setUp(self):
        self.keys_seen = {}
        self.other = self._serve("other")
        self.immich = self._serve("immich")

    def _serve(self, name):
        test = self
        seen = self.keys_seen.setdefault(name, [])

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                seen.append(self.headers.get("X-API-Key"))
                target = test.target(name, self.path)
                body = b"[]"
                self.send_response(test.status if target else 200)
                if target:
                    self.send_header("Location", target)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_POST = do_GET

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_port

    status = 307
    same_host = False

    def target(self, name, path):
        """Where *name* redirects *path*, or None to answer it."""
        if name == "other" or path.startswith("/moved"):
            return None
        if self.same_host:
            return f"/moved{path}"
        return f"http://localhost:{self.other}{path}?token=in-the-query"

    def _client(self):
        client = ImmichApiClient(f"http://127.0.0.1:{self.immich}", [KEY])
        self.addCleanup(client.close)
        return client

    def test_key_is_not_sent_to_another_host(self):
        for method in ("GET", "POST"):
            for self.status in (301, 302, 303, 307, 308):
                with self.subTest(method=method, status=self.status), \
                        self.assertRaises(ImmichServerError) as caught:
                    self._client()._make_request(method, "/api/x")
                # Says what to change, without the query, and isn't retried.
                self.assertIn(f"http://localhost:{self.other};", str(caught.exception))
                self.assertNotIn("in-the-query", str(caught.exception))
        self.assertEqual(self.keys_seen["other"], [])
        self.assertEqual(len(self.keys_seen["immich"]), 10)

    def test_face_lookup_does_not_send_it_either(self):
        with self.assertLogs("src.face_fetcher", level="WARNING"):
            self.assertIsNone(fetch_asset_faces("a", KEY, f"http://127.0.0.1:{self.immich}"))
        self.assertEqual(self.keys_seen["other"], [])

    def test_redirect_on_the_same_host_still_works(self):
        self.same_host = True
        self.assertEqual(self._client()._make_request("GET", "/api/x"), [])
        self.assertEqual(self._client()._make_request("POST", "/api/x", json={}), [])
        self.assertEqual(self.keys_seen["immich"], [KEY] * 4)

    def test_post_repeated_as_get_is_an_error(self):
        self.same_host, self.status = True, 302
        with self.assertRaises(ImmichServerError):
            self._client()._make_request("POST", "/api/x", json={})


class RedactionTests(unittest.TestCase):
    def test_url_password(self):
        self.assertEqual(redact("for url: http://me:hunter2@immich:2283/api"),
                         "for url: http://[redacted]@immich:2283/api")
        # A password may itself hold an "@".
        self.assertNotIn("nter2", redact("https://me:hu@nter2@immich/"))
        for harmless in ("http://immich:2283/a@b", "mail me@example.com", "a://b c@d"):
            self.assertEqual(redact(harmless), harmless)

    def test_formatter_covers_tracebacks_and_keys(self):
        formatter = RedactingFormatter("%(message)s", [KEY])
        try:
            raise ValueError(f"http://me:hunter2@immich {KEY}")
        except ValueError:
            record = logging.LogRecord("x", logging.ERROR, "", 0, "key %s", (KEY,), sys.exc_info())
        output = formatter.format(record)
        self.assertIn("ValueError", output)
        self.assertNotIn(KEY, output)
        self.assertNotIn("hunter2", output)


if __name__ == "__main__":
    unittest.main()
