"""Tests that IMMICH_API_KEYS and IMMICH_API_KEY are interchangeable.

Run from the repository root:  python -m unittest discover -s tests -t .
"""
import os
import unittest
from unittest import mock

from src.config import Config

_BASE_ENV = {"IMMICH_URL": "http://immich:2283"}


def _keys(**env):
    with mock.patch.dict(os.environ, {**_BASE_ENV, **env}, clear=True):
        return Config(env_file="").immich_api_keys


class ApiKeyVariableTests(unittest.TestCase):
    def test_plural_name_single_key(self):
        self.assertEqual(_keys(IMMICH_API_KEYS="k1"), ["k1"])

    def test_singular_name_accepts_a_list(self):
        self.assertEqual(_keys(IMMICH_API_KEY="k1, k2"), ["k1", "k2"])

    def test_plural_name_accepts_newlines(self):
        self.assertEqual(_keys(IMMICH_API_KEYS="k1\nk2\n"), ["k1", "k2"])

    def test_both_names_are_merged_plural_first(self):
        self.assertEqual(
            _keys(IMMICH_API_KEYS="k1,k2", IMMICH_API_KEY="k3"),
            ["k1", "k2", "k3"],
        )

    def test_duplicates_across_names_are_dropped(self):
        self.assertEqual(
            _keys(IMMICH_API_KEYS="k1,k2", IMMICH_API_KEY="k2,k1,k3"),
            ["k1", "k2", "k3"],
        )

    def test_empty_values_count_as_unset(self):
        self.assertEqual(_keys(IMMICH_API_KEYS="", IMMICH_API_KEY="k1"), ["k1"])

    def test_no_keys_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "No Immich API key"):
            _keys(IMMICH_API_KEYS=" , ")


if __name__ == "__main__":
    unittest.main()
