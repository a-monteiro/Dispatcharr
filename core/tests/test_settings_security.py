import os
import subprocess
import sys

from django.conf import settings
from django.test import SimpleTestCase


class SettingsSecurityTests(SimpleTestCase):
    def test_recordings_root_rejects_filesystem_root_variants(self):
        for root in ("/", "//", "///", "/./", "/../"):
            with self.subTest(root=root):
                env = os.environ.copy()
                env["DISPATCHARR_RECORDINGS_ROOT"] = root
                result = subprocess.run(
                    [sys.executable, "-c", "import dispatcharr.settings"],
                    cwd=settings.BASE_DIR,
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("absolute, non-root path", result.stderr)

    def test_django_does_not_globally_trust_forwarded_proto(self):
        self.assertIsNone(settings.SECURE_PROXY_SSL_HEADER)