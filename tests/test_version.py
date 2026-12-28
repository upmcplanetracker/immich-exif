"""The version named at startup comes from the image build."""

import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def version_with(value):
    env = {k: v for k, v in os.environ.items() if k != 'APP_VERSION'}
    if value is not None:
        env['APP_VERSION'] = value
    return subprocess.run(
        [sys.executable, '-c', 'import src; print(src.__version__)'],
        cwd=ROOT, env=env, capture_output=True, text=True, check=True,
    ).stdout.strip()


class VersionTest(unittest.TestCase):

    def test_release_tag_is_used(self):
        self.assertEqual(version_with('v1.2.8'), 'v1.2.8')

    def test_unset_or_empty_is_a_development_version(self):
        self.assertEqual(version_with(None), 'development version')
        self.assertEqual(version_with(''), 'development version')


if __name__ == '__main__':
    unittest.main()
