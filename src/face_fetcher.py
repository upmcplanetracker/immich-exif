# face_fetcher.py
#
# Fetch face recognition data for an Immich asset via GET /api/faces.
#
# This module is intentionally dependency-light: it only uses the standard
# library, the ``requests`` package already required by immich-exif, and
# http_safety.py, which keeps the API key from following a redirect.
#
# Returned face dicts are shaped to match what ExifWriter._face_params()
# consumes (see exif_writer.py):
#
#   {
#       'name':         str,          # person name (may be '' for unnamed faces)
#       'x1':           int | None,   # bounding box pixel coords from Immich
#       'y1':           int | None,   # (all None when Immich sent no usable box)
#       'x2':           int | None,
#       'y2':           int | None,
#       'image_width':  int | None,   # full image dimensions reported by Immich
#       'image_height': int | None,
#   }
#
# Faces whose `person` object is absent or whose name is empty are retained in
# the list; ExifWriter writes XMP:PersonInImage only for named ones and never
# writes MWG face regions. Box fields are None when Immich sends no usable
# box: only the name is written, so a missing box must never drop a name
# (that would remove the person from the file).
#
# fetch_asset_faces() returns None (not []) when the lookup fails, so callers
# can tell "this asset has no faces" apart from "we could not find out".
# Treating a failed lookup as [] would erase the asset's face names.

import logging
from typing import Any, Dict, List, Optional

import requests

from .http_safety import ImmichSession

logger = logging.getLogger(__name__)


def face_names(faces: Any) -> List[str]:
    """Return the sorted, de-duplicated person names in *faces*.

    This is exactly what ExifWriter writes to XMP:PersonInImage, and what
    StateManager compares to decide whether an asset's faces changed.
    Unnamed faces and bounding boxes are ignored, so Immich adjusting a box
    or detecting an unnamed face never triggers a rewrite.  ``None`` or any
    non-list value gives ``[]``.
    """
    if not isinstance(faces, list):
        return []
    names = set()
    for face in faces:
        if not isinstance(face, dict):
            continue
        # Collapse newlines the same way ExifWriter sanitises tag values.
        name = ' '.join(str(face.get('name') or '').splitlines()).strip()
        if name:
            names.add(name)
    return sorted(names)


def _api_base_url(base_url: str) -> str:
    """Return *base_url* normalised to end with exactly one ``/api`` segment.

    The rest of immich-exif (``ImmichApiClient``, ``Config.immich_url``) works
    with the bare server URL (e.g. ``http://immich-server:2283``) and prefixes
    every endpoint with ``/api``.  Without that prefix, Immich routes the
    request to its web UI, which only serves HTML and answers a JSON request
    with ``406 Not Acceptable``.  Accept both forms so callers can pass
    either the server URL or the API base URL.
    """
    base = (base_url or '').rstrip('/')
    if not base.endswith('/api'):
        base += '/api'
    return base


_NO_BOX = {'x1': None, 'y1': None, 'x2': None, 'y2': None,
           'image_width': None, 'image_height': None}


def _bounding_box(raw: Dict[str, Any], idx: int, asset_id: str) -> Dict[str, Any]:
    """Return the clamped box of one Immich face, or all-None if unusable."""
    try:
        x1 = int(raw['boundingBoxX1'])
        y1 = int(raw['boundingBoxY1'])
        x2 = int(raw['boundingBoxX2'])
        y2 = int(raw['boundingBoxY2'])
        image_width = int(raw['imageWidth'])
        image_height = int(raw['imageHeight'])
    except (KeyError, TypeError, ValueError) as exc:
        logger.debug("fetch_asset_faces: incomplete bbox for face %d of asset "
                     "%s: %s", idx, asset_id, exc)
        return dict(_NO_BOX)
    if x1 >= x2 or y1 >= y2 or image_width <= 0 or image_height <= 0:
        logger.debug("fetch_asset_faces: degenerate bbox (%d,%d,%d,%d) "
                     "img(%dx%d) for face %d of asset %s", x1, y1, x2, y2,
                     image_width, image_height, idx, asset_id)
        return dict(_NO_BOX)
    # Clamp to the image to guard against Immich rounding errors.
    return {
        'x1': max(0, min(x1, image_width)),
        'y1': max(0, min(y1, image_height)),
        'x2': max(0, min(x2, image_width)),
        'y2': max(0, min(y2, image_height)),
        'image_width': image_width,
        'image_height': image_height,
    }


def fetch_asset_faces(
    asset_id: str,
    api_key: str,
    base_url: str,
    timeout: int = 30,
) -> Optional[List[Dict[str, Any]]]:
    """Return face data for *asset_id* from the Immich API.

    Calls ``GET {base_url}/faces?id={asset_id}`` with the supplied API key
    and normalises the response into a list of face dicts ready for
    :meth:`ExifWriter._face_params`.

    Args:
        asset_id:
            Immich asset UUID (the ``id`` field returned by ``/assets``).
        api_key:
            Immich API key with at least the ``face.read`` permission.
        base_url:
            Immich server URL (``http://immich-server:2283``, as in
            ``Config.immich_url``) or API base URL
            (``http://immich-server:2283/api``).  ``/api`` is appended when
            missing; a trailing slash is tolerated.
        timeout:
            HTTP request timeout in seconds (default 30).

    Returns:
        A list of normalised face dicts (empty when the asset has no faces),
        or ``None`` when the lookup failed (HTTP error, missing ``face.read``
        permission, bad response).  ``None`` means "unknown": callers must
        keep the faces they already had rather than clear them.

    Raises:
        Nothing — all exceptions are caught and logged at WARNING level.
    """
    if not asset_id:
        logger.warning("fetch_asset_faces: empty asset_id — skipped")
        return None

    url = f"{_api_base_url(base_url)}/faces"
    headers = {
        'x-api-key': api_key,
        'Accept': 'application/json',
    }

    try:
        with ImmichSession() as session:
            response = session.get(
                url,
                params={'id': asset_id},
                headers=headers,
                timeout=timeout,
            )
        response.raise_for_status()
        raw_faces: List[Dict[str, Any]] = response.json()
    except requests.RequestException as exc:
        logger.warning(
            "fetch_asset_faces: HTTP error for asset %s: %s", asset_id, exc
        )
        return None
    except ValueError as exc:
        logger.warning(
            "fetch_asset_faces: JSON decode error for asset %s: %s", asset_id, exc
        )
        return None

    if not isinstance(raw_faces, list):
        logger.warning(
            "fetch_asset_faces: unexpected response type %s for asset %s",
            type(raw_faces).__name__, asset_id,
        )
        return None

    faces: List[Dict[str, Any]] = []
    for idx, raw in enumerate(raw_faces):
        if not isinstance(raw, dict):
            logger.debug(
                "fetch_asset_faces: skipping non-dict entry %d for asset %s",
                idx, asset_id,
            )
            continue

        # Person name (may be absent or empty for unrecognised faces).
        person = raw.get('person')
        name = ''
        if isinstance(person, dict):
            name = str(person.get('name') or '').strip()

        faces.append({'name': name, **_bounding_box(raw, idx, asset_id)})

    logger.debug(
        "fetch_asset_faces: asset %s — %d faces returned, %d valid",
        asset_id, len(raw_faces), len(faces),
    )
    return faces
