"""Writes metadata from Immich assets directly to exif."""

import os

# The release tag, set when the image is built (see APP_VERSION in the Dockerfile).
__version__ = os.environ.get("APP_VERSION") or "development version"
