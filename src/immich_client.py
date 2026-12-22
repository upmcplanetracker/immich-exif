# Immich API client with multi-key rotation, request timeouts, and
# selective retry (retries only on connection errors, 5xx and 429).
import logging
import random
import threading
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, Generator, Iterable, List, Optional

import requests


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
    that says nothing about the asset.
    """
    if response is None or response.status_code not in (400, 404):
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    return isinstance(body, dict) and bool(body.get('message'))


def _search_items(response: Any, what: str) -> tuple:
    """Return (items, nextPage) from a metadata-search response.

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
    return value, holder.get('nextPage')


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


# Upper bound on repeat scans in enumerate_all().
_MAX_ENUMERATION_PASSES = 3


def enumerate_all(
    pages: Callable[[], Iterable[List[Dict[str, Any]]]],
) -> Dict[str, Dict[str, Any]]:
    """Return every asset *pages()* yields, keyed by asset ID.

    Immich pages by offset. An asset deleted during the scan moves the rest up
    by one, so the first asset of the next page is never returned. A result of
    more than one page is therefore read again until a pass adds nothing.
    """
    found: Dict[str, Dict[str, Any]] = {}
    for _ in range(_MAX_ENUMERATION_PASSES):
        before, page_count = len(found), 0
        for batch in pages():
            page_count += 1
            for asset in batch:
                found[asset['id']] = asset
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
                    "API key ...%s marked dead (%d/%d keys remaining)",
                    bad_key[-4:], len(self._keys) - len(self._dead), len(self._keys),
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
        self.session = requests.Session()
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
    def search_assets_updated_since(self, timestamp: str,
                                    page: Optional[int] = None) -> Dict[str, Any]:
        # size is sent explicitly: the short-page check in
        # get_all_assets_paginated relies on knowing the page size.
        payload: Dict[str, Any] = {'updatedAfter': timestamp,
                                   'size': self.DEFAULT_PAGE_SIZE}
        if page is not None:
            payload['page'] = page
        return self._make_request('POST', '/api/search/metadata', json=payload)

    def get_all_assets_paginated(
        self, updated_after: Optional[str] = None,
    ) -> Generator[List[Dict], None, None]:
        """Yield asset batches from Immich metadata search with pagination.

        Current API returns assets as a list and nextPage at response root;
        older nested response shapes are also supported.
        """
        timestamp = updated_after or "1800-01-01T00:00:00.000Z"
        page: int = 1
        seen_pages = set()


        while True:
            if page in seen_pages:
                raise ImmichResponseError(
                    f"Immich metadata-search pagination loop detected at page {page}")
            seen_pages.add(page)

            response = self.search_assets_updated_since(timestamp, page)
            items, next_page = _search_items(response, 'metadata-search')
            if not items:
                break


            logger.debug("Retrieved %d assets on page %s", len(items), page)
            yield items



            if next_page is not None and next_page != '':
                # Guessing the next page on a bad value could skip assets
                # silently; fail the sync so it is retried instead.
                try:
                    next_number = int(next_page)
                except (TypeError, ValueError) as e:
                    raise ImmichResponseError(
                        f"Invalid metadata-search nextPage {next_page!r}") from e
                if next_number <= page:
                    raise ImmichResponseError(
                        f"Non-advancing metadata-search nextPage {next_number}")
                page = next_number
            else:
                # Older API without nextPage: stop on a short page.
                if len(items) < self.DEFAULT_PAGE_SIZE:
                    break
                page += 1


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

        Immich v3 removed `assets` from AlbumResponseDto. The search response
        may use either assets.items/assets.nextPage or a flat assets list with
        nextPage at the response root, so both shapes are supported.
        """
        page = 1
        seen_pages = set()
        while True:
            if page in seen_pages:
                raise ImmichResponseError(
                    f"Album pagination loop for {album_id} at page {page}")
            seen_pages.add(page)
            response = self._make_request(
                'POST', '/api/search/metadata',
                json={'albumIds': [album_id], 'page': page,
                      'size': self.DEFAULT_PAGE_SIZE},
            )
            items, next_page = _search_items(response, f'album {album_id} search')
            if not items:
                break
            logger.debug("Retrieved %d assets for album %s page %s",
                         len(items), album_id, page)
            yield items
            if next_page is not None and next_page != '':
                try:
                    next_number = int(next_page)
                except (TypeError, ValueError) as e:
                    raise ImmichResponseError(
                        f"Invalid nextPage {next_page!r} for album {album_id}") from e
                if next_number <= page:
                    raise ImmichResponseError(
                        f"Non-advancing nextPage {next_number} for album {album_id}")
                page = next_number
            elif len(items) >= self.DEFAULT_PAGE_SIZE:
                page += 1
            else:
                break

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
