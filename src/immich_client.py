# Immich API client with multi-key rotation, request timeouts, and
# selective retry (retries only on connection errors, 5xx and 429).
import logging
import random
import threading
import uuid
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, Generator, Iterable, List, Optional, Tuple

import requests

from .http_safety import ImmichSession, RedirectRefused

logger = logging.getLogger(__name__)


class ImmichError(Exception):
    """Base class for Immich client errors."""


class ImmichAuthError(ImmichError):
    """All API keys were rejected by the server."""


class ImmichServerError(ImmichError):
    """Server-side error after exhausting retries."""


class ImmichResponseError(ImmichError):
    """Response was not parseable as expected."""


class SyncInterrupted(ImmichError):
    """A stop was requested while talking to the server."""


def is_immich_not_found(response: Any) -> bool:
    """True if Immich itself answered that an asset is gone or off limits.

    Immich answers 400 or 404 with a JSON object holding "message". A reverse
    proxy whose backend is restarting can also answer 404, with its own page;
    that says nothing about the asset. Neither does "Cannot GET /api/...",
    Immich's answer to everything while it is in maintenance mode.
    """
    if response is None or response.status_code not in (400, 404):
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    message = body.get('message') if isinstance(body, dict) else None
    return bool(message) and not str(message).startswith('Cannot ')


def _search_items(response: Any, what: str) -> tuple:
    """Return (items, page) from a metadata-search response; *page* is the
    object that holds nextPage or nextCursor.

    Raises ImmichResponseError unless there really is a list of assets, each
    with an id: reading an unexpected shape as "no assets" would skip changes
    or strip album keywords from files.
    """
    if not isinstance(response, dict):
        raise ImmichResponseError(
            f"Unexpected {what} response type: {type(response).__name__}")
    value, holder = response.get('assets'), response
    if isinstance(value, dict):
        # assets.items / assets.nextPage; otherwise a flat list at the root.
        value, holder = value.get('items'), value
    if not isinstance(value, list):
        raise ImmichResponseError(
            f"{what} response has no asset list (got {type(value).__name__})")
    for asset in value:
        if not isinstance(asset, dict) or not asset.get('id'):
            raise ImmichResponseError(f"{what} entry without an id: {asset!r:.200}")
    return value, holder


def _parse_retry_after(value: Optional[str]) -> Optional[float]:
    """Return the wait in seconds from a Retry-After header, or None.

    The header is either a number of seconds or an HTTP date.
    """
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


def _parse_http_date(value: Optional[str]) -> Optional[datetime]:
    """Parse an HTTP Date header into an aware UTC datetime, or None."""
    if not value:
        return None
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc)


# First Immich version with the structured search (filter and cursor). The
# fields it replaces still work in version 4 and are to be removed in 5.
_FILTER_SEARCH_VERSION = (3, 2)
# Older ones work, but get a note in the log.
_CURRENT_MAJOR_VERSION = 4

# Server URL -> what was last logged about its version. Every sync cycle makes
# new clients, which should not repeat it.
_logged_versions: Dict[str, str] = {}

# Upper bound on repeat scans in enumerate_all().
_MAX_ENUMERATION_PASSES = 3


def enumerate_all(
    pages: Callable[[], Iterable[List[Dict[str, Any]]]],
) -> Dict[str, Dict[str, Any]]:
    """Return every asset *pages()* yields, keyed by asset ID.

    Immich pages by offset (up to 3.4 its cursor is one too). An asset deleted
    during the scan moves the rest up by one, so the first asset of the next
    page is never returned. A result of more than one page is therefore read
    again until a pass adds nothing.

    Only 'id' and 'ownerId' are kept: whole assets take about 350 MB per
    100,000, enough to be killed for in a container with a memory limit.
    """
    found: Dict[str, Dict[str, Any]] = {}
    for _ in range(_MAX_ENUMERATION_PASSES):
        before, page_count = len(found), 0
        for batch in pages():
            page_count += 1
            for asset in batch:
                found[asset['id']] = {'id': asset['id'],
                                      'ownerId': asset.get('ownerId')}
        if page_count <= 1 or len(found) == before:
            break
    return found


class ApiKeyPool:
    """Thread-safe rotating pool of API keys.

    - rotate(permanent=True) marks a key as dead (401/403) and moves on.
    - rotate(permanent=False) just advances the pointer (429 etc.).
    """

    def __init__(self, keys: List[str]):
        if not keys:
            raise ValueError("ApiKeyPool requires at least one key")
        self._keys = list(keys)
        self._dead: set[str] = set()
        self._idx = 0
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._keys)

    def alive_count(self) -> int:
        with self._lock:
            return len(self._keys) - len(self._dead)

    def current(self) -> str:
        with self._lock:
            alive = [k for k in self._keys if k not in self._dead]
            if not alive:
                raise ImmichAuthError("All configured Immich API keys were rejected")
            return alive[self._idx % len(alive)]

    def rotate(self, bad_key: str, *, permanent: bool) -> None:
        with self._lock:
            if permanent:
                self._dead.add(bad_key)
                logger.warning(
                    "API key rejected by Immich, not using it again this cycle "
                    "(%d/%d keys remaining)",
                    len(self._keys) - len(self._dead), len(self._keys),
                )
            self._idx += 1


class ImmichApiClient:
    """Immich API client. Reuses one requests.Session across calls."""

    DEFAULT_PAGE_SIZE = 1000

    def __init__(self, api_url: str, api_keys, max_retries: int = 3,
                 stop_event: Optional[threading.Event] = None):
        """
        Args:
            stop_event: When set, requests and retry waits raise
                SyncInterrupted instead of running into the container's
                stop timeout.
        """
        self._stop_event = stop_event or threading.Event()
        self.api_url = api_url.rstrip('/')
        if isinstance(api_keys, str):
            api_keys = [api_keys]
        self._pool = ApiKeyPool(list(api_keys))
        self.max_retries = max_retries
        # Server clock from the Date header of the latest successful
        # response; used for the sync watermark (see SyncEngine.run_sync).
        self.last_server_time: Optional[datetime] = None
        # Filled by _server_version() on first use.
        self._version: Optional[Tuple[int, ...]] = None
        self.session = ImmichSession()
        self.session.headers.update({
            'Accept': 'application/json',
            # Content-Type is intentionally omitted here. Setting it as a
            # session-level default causes Immich to reject GET requests with
            # no body with a 400 Bad Request. The requests library sets
            # Content-Type: application/json automatically on any call that
            # passes json=, so POST/PUT calls are unaffected.
        })

    def close(self) -> None:
        self.session.close()

    # ----- low-level request -----
    def _sleep(self, attempt: int, msg: str, override: Optional[float] = None) -> None:
        wait = min(override if override is not None else 2 ** attempt, 30)
        wait += random.uniform(0, 0.5)  # jitter
        logger.warning("%s; sleeping %.1fs", msg, wait)
        self._stop_event.wait(wait)

    def _make_request(self, method: str, endpoint: str, **kwargs) -> Any:
        url = f"{self.api_url}{endpoint}"
        kwargs.setdefault('timeout', (10, 60))
        keys_tried = 0

        while True:
            key = self._pool.current()
            self.session.headers['X-API-Key'] = key
            last_status: Optional[int] = None

            for attempt in range(self.max_retries + 1):
                if self._stop_event.is_set():
                    raise SyncInterrupted(f"Stop requested before {method} {endpoint}")
                try:
                    r = self.session.request(method, url, **kwargs)
                except RedirectRefused as e:
                    # The same on every retry and with every key.
                    raise ImmichServerError(f"{method} {endpoint}: {e}") from e
                except requests.exceptions.RequestException as e:
                    if attempt == self.max_retries:
                        raise ImmichServerError(
                            f"{method} {endpoint} failed after "
                            f"{self.max_retries + 1} attempts: {e}") from e
                    self._sleep(attempt, f"{method} {endpoint}: {e}")
                    continue

                last_status = r.status_code

                if last_status in (401, 403):
                    break  # rotate key, don't retry this one

                if last_status == 429:
                    override = _parse_retry_after(r.headers.get('Retry-After'))
                    if attempt == self.max_retries:
                        break  # rotate
                    self._sleep(attempt, f"429 on {endpoint}", override=override)
                    continue

                if 500 <= last_status < 600:
                    if attempt == self.max_retries:
                        raise ImmichServerError(
                            f"{method} {endpoint} -> {last_status}")
                    self._sleep(attempt, f"{method} {endpoint} -> {last_status}")
                    continue

                r.raise_for_status()
                server_time = _parse_http_date(r.headers.get('Date'))
                if server_time is not None:
                    self.last_server_time = server_time
                if not r.content:
                    return {}
                try:
                    return r.json()
                except ValueError as e:
                    raise ImmichResponseError(
                        f"Non-JSON response from {endpoint}: {e}") from e

            # key exhausted -> rotate
            keys_tried += 1
            self._pool.rotate(key, permanent=last_status in (401, 403))
            # Use alive_count() so permanently-dead keys don't inflate the
            # budget and cause extra pointless round-trips.
            if keys_tried > self._pool.alive_count() + 1:
                raise ImmichAuthError(
                    f"Exhausted key rotation for {method} {endpoint} "
                    f"(last status {last_status})")

    # ----- API methods -----
    def _server_version(self) -> Tuple[int, ...]:
        """Return Immich's version as (major, minor, patch).

        If it can't be read, return one whose search works on this server.
        """
        if self._version is None:
            known = True
            try:
                answer = self._make_request('GET', '/api/server/version')
                version = (int(answer['major']), int(answer['minor']),
                           int(answer.get('patch') or 0))
                name = '.'.join(map(str, version))
            except (requests.exceptions.HTTPError, ImmichResponseError,
                    KeyError, TypeError, ValueError) as exc:
                known = False
                version = self._probe_version()
                name = f"of unknown version ({exc})"
            self._version = version
            self._log_version(name, known)
        return self._version

    def _probe_version(self) -> Tuple[int, ...]:
        """Tell the two searches apart by the answer to a small one: older
        versions ignore the filter and don't know nextCursor."""
        _, page = _search_items(
            self._make_request('POST', '/api/search/metadata', json={
                'filter': {'trashedAt': {'eq': None}}, 'size': 1}),
            'version check')
        # As 2.0, archived assets are asked for separately. Later versions
        # return them a second time then, which does no harm.
        return _FILTER_SEARCH_VERSION if 'nextCursor' in page else (2, 0)

    def _log_version(self, name: str, known: bool) -> None:
        """Log Immich's version and the API used with it, if that is news."""
        if self._version >= _FILTER_SEARCH_VERSION:
            api = "new API (3.2 and later: filter search)"
        else:
            api = "old API (before 3.2: page search)"
        if _logged_versions.get(self.api_url) == f"{name} {api}":
            return
        _logged_versions[self.api_url] = f"{name} {api}"
        logger.log(logging.INFO if known else logging.WARNING,
                   "Immich %s: using the %s", name, api)
        if known and self._version[0] < _CURRENT_MAJOR_VERSION:
            logger.info("Note: Immich %s is older than version %d; consider "
                        "updating it", name, _CURRENT_MAJOR_VERSION)

    def _search_payload(self, updated_after: Optional[str] = None,
                        album_id: Optional[str] = None) -> Dict[str, Any]:
        """Return the metadata-search criteria in the form this server knows."""
        if self._server_version() < _FILTER_SEARCH_VERSION:
            flat: Dict[str, Any] = {}
            if updated_after is not None:
                flat['updatedAfter'] = updated_after
            if album_id is not None:
                flat['albumIds'] = [album_id]
            return flat
        # Unlike the older search, this one returns trashed assets too.
        conditions: Dict[str, Any] = {'trashedAt': {'eq': None}}
        if updated_after is not None:
            conditions['updatedAt'] = {'gte': updated_after}
        if album_id is not None:
            conditions['albumIds'] = {'any': [album_id]}
        return {'filter': conditions}

    def _search_pages(
        self, criteria: Dict[str, Any], what: str,
    ) -> Generator[List[Dict[str, Any]], None, None]:
        """Yield batches of assets matching _search_payload() criteria."""
        # size is sent explicitly: _numbered_pages() relies on knowing it.
        payload = {**criteria, 'size': self.DEFAULT_PAGE_SIZE}
        if self._server_version() >= _FILTER_SEARCH_VERSION:
            yield from self._cursor_pages(payload, what)
            return
        yield from self._numbered_pages(payload, what)
        if (1, 133) <= self._server_version() < (3, 0):
            # These leave archived assets out unless they are asked for.
            # Archiving a photo then looked like taking it out of all its
            # albums, and its album names were removed from the file.
            yield from self._numbered_pages(
                {**payload, 'visibility': 'archive'}, what)

    def _cursor_pages(
        self, payload: Dict[str, Any], what: str,
    ) -> Generator[List[Dict[str, Any]], None, None]:
        """Follow nextCursor to the end (Immich 3.2 and later)."""
        seen: set[str] = set()
        while True:
            items, page = _search_items(
                self._make_request('POST', '/api/search/metadata', json=payload), what)
            if 'nextCursor' not in page:
                # Taking this for the last page could hide most of a library.
                raise ImmichResponseError(f"{what} response has no nextCursor")
            if items:
                logger.debug("Retrieved %d assets for %s", len(items), what)
                yield items
            cursor = page['nextCursor']
            if not cursor:
                return
            if cursor in seen:
                raise ImmichResponseError(f"{what} returned the same cursor twice")
            seen.add(cursor)
            payload = {**payload, 'cursor': cursor}

    def _numbered_pages(
        self, payload: Dict[str, Any], what: str,
    ) -> Generator[List[Dict[str, Any]], None, None]:
        """Follow nextPage to the end (before Immich 3.2).

        Current API returns assets as a list and nextPage at response root;
        older nested response shapes are also supported.
        """
        page = 1
        while True:
            items, holder = _search_items(self._make_request(
                'POST', '/api/search/metadata', json={**payload, 'page': page}), what)
            if 'nextCursor' in holder:
                # Immich 5 would ignore the old fields and send anything.
                raise ImmichResponseError(
                    f"{what}: Immich was updated during this run")
            if not items:
                return
            next_page = holder.get('nextPage')
            logger.debug("Retrieved %d assets for %s page %s", len(items), what, page)
            yield items
            if next_page is not None and next_page != '':
                # Guessing the next page on a bad value could skip assets
                # silently; fail the sync so it is retried instead.
                try:
                    next_number = int(next_page)
                except (TypeError, ValueError) as e:
                    raise ImmichResponseError(
                        f"Invalid {what} nextPage {next_page!r}") from e
                if next_number <= page:
                    raise ImmichResponseError(
                        f"Non-advancing {what} nextPage {next_number}")
                page = next_number
            elif len(items) < self.DEFAULT_PAGE_SIZE:
                # Older API without nextPage: stop on a short page.
                return
            else:
                page += 1

    def get_all_assets_paginated(
        self, updated_after: Optional[str] = None,
    ) -> Generator[List[Dict], None, None]:
        """Yield batches of the assets updated since *updated_after* (or all)."""
        return self._search_pages(
            self._search_payload(
                updated_after=updated_after or "1800-01-01T00:00:00.000Z"),
            'metadata-search')

    def _check_album_filter(self) -> None:
        """Make sure the server really filters by album.

        Immich ignores search fields it doesn't know. Versions before 1.135
        have no album filter, and 5 is to drop the older form of it. Without it
        every album would seem to hold the whole library, and every photo would
        get every album's name.

        Raises:
            ImmichResponseError: a search in an album that can't exist found
                something.
        """
        try:
            response = self._make_request(
                'POST', '/api/search/metadata',
                json={**self._search_payload(album_id=str(uuid.uuid4())), 'size': 1})
        except requests.exceptions.HTTPError as exc:
            if is_immich_not_found(exc.response):
                return  # Immich 3 refuses an unknown album
            raise
        if _search_items(response, 'album filter check')[0]:
            raise ImmichResponseError(
                "This Immich version ignores the album filter; immich-exif "
                "needs an update")

    def get_asset_by_id(self, asset_id: str) -> Dict[str, Any]:
        """Return one asset. Raises ImmichResponseError on a malformed body.

        An empty or foreign body (for example from a proxy) must not be
        mistaken for "owned by another user", which drops its sync state.
        """
        asset = self._make_request('GET', f'/api/assets/{asset_id}')
        if not isinstance(asset, dict) or asset.get('id') != asset_id:
            raise ImmichResponseError(
                f"Unexpected response for asset {asset_id}: "
                f"{type(asset).__name__} without matching id")
        if not asset.get('ownerId'):
            raise ImmichResponseError(f"Asset {asset_id} has no ownerId")
        return asset

    def get_current_user(self) -> Dict[str, Any]:
        """Return the authenticated user's profile (name, email, id, …)."""
        return self._make_request('GET', '/api/users/me')

    def get_all_albums(self) -> List[Dict[str, Any]]:
        """Return all albums. Raises on failure (never returns a silent [])."""
        response = self._make_request('GET', '/api/albums')
        if not isinstance(response, list):
            raise ImmichResponseError(
                f"Unexpected album-list response type: {type(response).__name__}"
            )
        logger.debug("Retrieved %d albums", len(response))
        return response

    def get_album_by_id(self, album_id: str) -> Dict[str, Any]:
        return self._make_request('GET', f'/api/albums/{album_id}')

    def get_album_assets_paginated(
        self, album_id: str,
    ) -> Generator[List[Dict[str, Any]], None, None]:
        """Yield an album's assets using Immich's album-scoped metadata search.

        Immich v3 removed `assets` from AlbumResponseDto.
        """
        return self._search_pages(
            self._search_payload(album_id=album_id), f'album {album_id} search')

    def build_asset_album_map(
        self, owner_id: Optional[str] = None,
    ) -> Dict[str, List[str]]:
        """Map asset IDs to album names using album-scoped metadata search.

        Args:
            owner_id: If given, only assets owned by this Immich user are
                mapped. Shared albums can contain other users' assets, and
                those must not be queued for this account's sync. The user's
                own assets in someone else's shared album are kept, so they
                still receive that album's name as a keyword.
        """
        asset_album_map: Dict[str, List[str]] = {}
        other_owner_ids: set[str] = set()
        albums = self.get_all_albums()  # raises on failure
        total = len(albums)
        if albums:
            self._check_album_filter()
        for index, album in enumerate(albums, start=1):
            if not isinstance(album, dict) or not album.get('id'):
                raise ImmichResponseError(
                    f"Album list contains an entry without an ID: {album!r}"
                )
            album_id = album['id']
            album_name = album.get('albumName') or ''
            if not isinstance(album_name, str) or not album_name.strip():
                # Immich allows untitled albums. They give no keyword, so
                # their members are simply not mapped to one.
                logger.info("Skipping untitled album %s (no keyword to write)",
                            album_id)
                continue
            try:
                members = enumerate_all(
                    lambda album_id=album_id: self.get_album_assets_paginated(album_id))
                for aid, asset in members.items():
                    owner = asset.get('ownerId')
                    if owner_id is not None and not owner:
                        # Reading this as "someone else's" would remove the
                        # album keyword from every file.
                        raise ImmichResponseError(f"Asset {aid} has no ownerId")
                    if owner_id is not None and owner != owner_id:
                        other_owner_ids.add(aid)
                        continue
                    names = asset_album_map.setdefault(aid, [])
                    if album_name not in names:
                        names.append(album_name)
            except SyncInterrupted:
                raise
            except Exception as e:
                # A partial album map is unsafe: the sync engine could mistake
                # an inaccessible album for a real membership removal and
                # delete its managed keywords. Abort the whole sync instead.
                logger.error(
                    "Could not fetch assets for album %r (%s); aborting album "
                    "scan to avoid applying incomplete keyword data: %s",
                    album_name, album_id, e,
                )
                raise ImmichResponseError(
                    f"Could not build complete asset-album map for album "
                    f"{album_name!r} ({album_id})"
                ) from e
            if index % 100 == 0 or index == total:
                logger.info("Album scan progress: %d/%d albums; %d assets mapped",
                            index, total, len(asset_album_map))
        logger.info("Asset-album map: %d assets across %d albums",
                    len(asset_album_map), total)
        if other_owner_ids:
            logger.info("Asset-album map: ignored %d assets owned by other users "
                        "(shared albums)", len(other_owner_ids))
        return asset_album_map
