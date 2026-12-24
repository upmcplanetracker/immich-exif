"""Keep the Immich API key, and any password in IMMICH_URL, where they belong.

* ImmichSession never carries the key to another server. requests follows
  redirects and, on the way to a new host, drops only its own Authorization
  header; X-API-Key would go along to whatever host the redirect names.
* RedactingFormatter masks the API keys and "user:password@" in everything
  that is logged. requests puts the full URL into its error messages.
"""
import logging
import re
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

import requests

MASK = "[redacted]"
# Shorter values would mask ordinary words; real keys are far longer.
_MIN_SECRET_LENGTH = 8
_USERINFO_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s\"'<>]+@")


class RedirectRefused(requests.RequestException):
    """A redirect was not followed because it leaves Immich's address."""


def _origin(url: Optional[str]) -> str:
    """scheme://host[:port] of *url*; its path or query could hold a secret."""
    parts = urlsplit(url or "")
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"


class ImmichSession(requests.Session):
    """A Session that follows a redirect only on the same host.

    It must also keep the method, because requests repeats a POST answered
    with 301-303 as a GET without its body, and must not go from https back to
    http. Anything else raises RedirectRefused, naming the address to use.
    """

    def rebuild_auth(self, prepared_request: Any, response: Any) -> None:
        # Called for each redirect, before the next request is sent.
        old, new = response.request, prepared_request
        before, after = urlsplit(old.url), urlsplit(new.url)
        if (before.hostname != after.hostname or old.method != new.method
                or (before.scheme == "https" and after.scheme != "https")):
            raise RedirectRefused(
                f"{_origin(old.url)} redirects to {_origin(new.url)}; "
                "set IMMICH_URL to Immich's final address")
        super().rebuild_auth(prepared_request, response)


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    """Return *text* without *secrets* and without passwords in URLs."""
    for secret in secrets:
        text = text.replace(secret, MASK)
    return _USERINFO_RE.sub(rf"\1{MASK}@", text)


class RedactingFormatter(logging.Formatter):
    """A Formatter whose whole output, tracebacks included, is redacted."""

    def __init__(self, fmt: str, secrets: Iterable[str] = ()):
        super().__init__(fmt)
        # Longest first, so a key that contains another is masked as a whole.
        self._secrets = sorted(
            {s for s in secrets if len(s) >= _MIN_SECRET_LENGTH}, key=len, reverse=True)

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record), self._secrets)
