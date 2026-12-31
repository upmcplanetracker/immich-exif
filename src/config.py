# Configuration loaded entirely from environment variables (or .env).
# Resolution order:
#   real environment > .env file > built-in defaults
# Required: IMMICH_URL and at least one key in IMMICH_API_KEYS and/or
# IMMICH_API_KEY (the two names are interchangeable; keys from both are merged).
# Optional: PATH_MAPPINGS (comma/newline-separated 'immich_prefix=local_prefix' pairs).
# On/off settings (EXIF_DRY_RUN, EXIF_KEEP_BACKUPS, ENCODE_FACES, XMP_SIDECAR,
# KEEP_KEYWORDS, LOG_TO_FILE) accept 1/0, true/false, yes/no, on/off; anything else stops startup.
import os
import re
import threading
from typing import Any, Dict, List, Optional, Tuple

_TRUE = {'1', 'true', 'yes', 'on'}
_FALSE = {'0', 'false', 'no', 'off'}


def parse_bool(name: str, raw: Optional[str], default: bool) -> bool:
    """Parse an on/off setting strictly.

    Unset or empty gives *default*. Anything other than 1/0, true/false,
    yes/no or on/off raises ValueError: a typo such as EXIF_DRY_RUN=fasle
    must stop startup rather than silently pick a mode.
    """
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ValueError(
        f"{name} must be 1/0, true/false, yes/no or on/off, got {raw!r}")


def env_bool(name: str, default: bool) -> bool:
    """parse_bool() applied to the environment variable *name*."""
    return parse_bool(name, os.environ.get(name), default)


def _parse_keys(raw: str) -> List[str]:
    """Split a comma/newline-separated string into a list of keys."""
    return [k.strip() for k in re.split(r'[,\n]', raw or '') if k.strip()]


def _parse_path_mappings(raw: str) -> List[Tuple[str, str]]:
    """Parse 'immich_prefix=local_prefix' pairs separated by commas or newlines."""
    mappings: List[Tuple[str, str]] = []
    for entry in re.split(r'[,\n]', raw or ''):
        entry = entry.strip()
        if not entry:
            continue
        if '=' not in entry:
            raise ValueError(
                f"Invalid PATH_MAPPINGS entry {entry!r}; expected 'immich_prefix=local_prefix'"
            )
        src, dst = entry.split('=', 1)
        src_clean = os.path.normpath(src.strip().replace('\\', '/'))
        dst_clean = dst.strip()
        if not src_clean or src_clean == '.' or not dst_clean:
            raise ValueError(
                f"Invalid PATH_MAPPINGS entry {entry!r}; both source and destination are required"
            )
        mappings.append((src_clean, os.path.abspath(dst_clean)))

    # Match the longest (most specific) prefix first.
    mappings.sort(key=lambda pair: len(pair[0]), reverse=True)
    return mappings


class Config:
    """Env-only configuration with .env file support."""

    def __init__(self, env_file: str = ".env"):
        self._load_dotenv(env_file)
        self._config = self._build_config()
        self._validate_config()

    def _load_dotenv(self, path: str) -> None:
        if not path or not os.path.exists(path):
            return
        try:
            from dotenv import load_dotenv
        except ImportError:
            # Ignoring the file could turn off the dry-run it asks for.
            raise ValueError(
                f"{path} exists but python-dotenv is not installed, so it can't "
                "be read") from None
        # override=False so real environment always wins over .env
        load_dotenv(path, override=False)

    def _build_config(self) -> Dict[str, Any]:
        return {
            'immich': {
                'url': (os.environ.get('IMMICH_URL') or '').strip(),
                'api_keys': self._resolve_keys(),
            },
            'paths': {
                'path_mappings': _parse_path_mappings(
                    os.environ.get('PATH_MAPPINGS') or ''
                ),
            },
            'sync': {
                'interval': self._int_env('SYNC_INTERVAL', 900),
                'full_scan_interval': self._int_env('FULL_SCAN_INTERVAL', 604800),
            },
            'writer': {
                'dry_run': env_bool('EXIF_DRY_RUN', False),
                'keep_backups': env_bool('EXIF_KEEP_BACKUPS', True),
                'encode_faces': env_bool('ENCODE_FACES', False),
                'xmp_sidecar': env_bool('XMP_SIDECAR', False),
                'keep_keywords': env_bool('KEEP_KEYWORDS', False),
            },
            'logging': {
                'level': (os.environ.get('LOG_LEVEL') or 'INFO').strip().upper(),
                'file': os.environ.get('LOG_FILE') or '/app/logs/exif-writer.log',
                'to_file': env_bool('LOG_TO_FILE', True),
            },
            'state': {
                'file': os.environ.get('STATE_FILE') or '/app/state/sync_state.json',
            },
        }

    @staticmethod
    def _resolve_keys() -> List[str]:
        """Return the configured API keys from IMMICH_API_KEYS and IMMICH_API_KEY.

        Both variables are treated identically: each accepts one key or a
        comma/newline-separated list. If both are set, their keys are merged
        (IMMICH_API_KEYS first, then IMMICH_API_KEY) and exact duplicates are
        dropped, so the account order — and therefore each account's state
        file — stays stable.
        """
        keys: List[str] = []
        for name in ('IMMICH_API_KEYS', 'IMMICH_API_KEY'):
            for key in _parse_keys(os.environ.get(name) or ''):
                if key not in keys:
                    keys.append(key)
        return keys

    @staticmethod
    def _int_env(name: str, default: int) -> int:
        raw = os.environ.get(name)
        if raw is None or raw == '':
            return default
        try:
            return int(raw)
        except ValueError:
            raise ValueError(f"{name} must be an integer, got {raw!r}") from None

    def _validate_config(self) -> None:
        immich = self._config['immich']
        if not immich['url']:
            raise ValueError("IMMICH_URL is required")
        if not immich['url'].startswith(('http://', 'https://')):
            raise ValueError(
                f"IMMICH_URL must start with http:// or https://, got {immich['url']!r}"
            )
        if not immich['api_keys']:
            raise ValueError(
                "No Immich API key configured. Set IMMICH_API_KEYS=key1,key2 "
                "(IMMICH_API_KEY works the same way)."
            )
        for k in immich['api_keys']:
            if k.startswith('YOUR_') and k.endswith('_HERE'):
                raise ValueError("API key is still a placeholder")
        if self._config['sync']['interval'] <= 0:
            raise ValueError("SYNC_INTERVAL must be positive")
        if self._config['sync']['interval'] > threading.TIMEOUT_MAX:
            # The wait between cycles would raise, after a full sync.
            raise ValueError("SYNC_INTERVAL is too large")
        if self._config['sync']['full_scan_interval'] < 0:
            raise ValueError("FULL_SCAN_INTERVAL must be 0 (never) or more seconds")
        if self._config['logging']['level'] not in {
            'DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'
        }:
            raise ValueError(
                f"LOG_LEVEL must be DEBUG/INFO/WARNING/ERROR/CRITICAL, "
                f"got {self._config['logging']['level']!r}"
            )

    # ----- accessors -----
    @property
    def immich_url(self) -> str:
        """Server URL without a trailing '/' or '/api' (the client adds /api)."""
        return self._config['immich']['url'].rstrip('/').removesuffix('/api')

    @property
    def immich_api_keys(self) -> List[str]:
        return list(self._config['immich']['api_keys'])

    @property
    def path_mappings(self) -> List[Tuple[str, str]]:
        return list(self._config['paths']['path_mappings'])

    @property
    def sync_interval(self) -> int:
        return self._config['sync']['interval']

    @property
    def full_scan_interval(self) -> int:
        return self._config['sync']['full_scan_interval']

    @property
    def xmp_sidecar(self) -> bool:
        return self._config['writer']['xmp_sidecar']

    @property
    def keep_keywords(self) -> bool:
        return self._config['writer']['keep_keywords']

    @property
    def dry_run(self) -> bool:
        return self._config['writer']['dry_run']

    @property
    def keep_backups(self) -> bool:
        return self._config['writer']['keep_backups']

    @property
    def encode_faces(self) -> bool:
        return self._config['writer']['encode_faces']

    @property
    def log_to_file(self) -> bool:
        return self._config['logging']['to_file']

    @property
    def log_level(self) -> str:
        return self._config['logging']['level']

    @property
    def log_file(self) -> str:
        return self._config['logging']['file']

    @property
    def state_file(self) -> str:
        return self._config['state']['file']
