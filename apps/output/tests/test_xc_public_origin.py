"""XC origins use immediate-peer trust (core.utils), independent of Django's global proxy scheme."""
import json
import os
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.test import RequestFactory, SimpleTestCase, override_settings

from apps.output import views


@override_settings(ALLOWED_HOSTS=["*"])
class XCPublicOriginTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user = SimpleNamespace(
            id=17, username="origin-test", stream_limit=3,
            custom_properties={"xc_password": "xc-test-password"},
        )
        # Isolate account storage/ACL and connection counters, NOT origin/trust.
        for target, value in (
            ("apps.accounts.xc_auth.get_xc_user", self.user),
            ("apps.accounts.xc_auth.network_access_allowed", True),
            ("apps.accounts.xc_auth.xc_failed_auth_limited", (False, None)),
            ("apps.accounts.xc_auth.record_xc_failed_auth", False),
            ("apps.output.views.get_user_active_connections", []),
            ("apps.output.views.xc_get_live_categories", [{"category_id": "7"}]),
            ("apps.output.views.xc_get_live_streams", [{"stream_id": 42}]),
        ):
            mock = patch(target, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)

    def request(self, **meta):
        return self.factory.get(
            "/player_api.php",
            {"username": self.user.username, "password": "xc-test-password"},
            **meta,
        )

    def assert_origin(self, request, expected, full):
        before = int(datetime.now(timezone.utc).timestamp())
        response = (views.xc_panel_api if full else views.xc_player_api)(request)
        self.assertEqual(response.status_code, 200)
        info = json.loads(response.content)
        server = info["server_info"]
        self.assertEqual(
            (server["url"], server["port"], server["server_protocol"]), expected,
        )
        self.assertEqual(server["timezone"], "UTC")
        self.assertIs(server["process"], True)
        after = int(datetime.now(timezone.utc).timestamp())
        self.assertLessEqual(before, server["timestamp_now"])
        self.assertLessEqual(server["timestamp_now"], after)
        rendered = int(datetime.strptime(server["time_now"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
        self.assertLessEqual(before, rendered)
        self.assertLessEqual(rendered, after)
        self.assertEqual(info["user_info"], {
            "username": "origin-test", "password": "xc-test-password",
            "message": "Dispatcharr XC API", "auth": 1, "status": "Active",
            "exp_date": info["user_info"]["exp_date"], "active_cons": "0",
            "max_connections": "3", "allowed_output_formats": ["ts", "mp4", "m3u8"],
        })
        self.assertLessEqual(before + 90 * 86400, int(info["user_info"]["exp_date"]))
        self.assertLessEqual(int(info["user_info"]["exp_date"]), after + 90 * 86400)
        if full:
            self.assertEqual(info["categories"], {
                "series": [], "movie": [], "live": [{"category_id": "7"}],
            })
            self.assertEqual(info["available_channels"], {"42": {"stream_id": 42}})
        else:
            self.assertNotIn("categories", info)
            self.assertNotIn("available_channels", info)

    def test_trusted_and_untrusted_origins_with_upstream_global_proxy_header(self):
        # Upstream keeps Django's global X-Forwarded-Proto trust; the XC origin
        # must still ignore forwarded headers from untrusted peers.
        self.assertEqual(settings.SECURE_PROXY_SSL_HEADER, ("HTTP_X_FORWARDED_PROTO", "https"))
        self._assert_forwarded_origins("https")

    @override_settings(SECURE_PROXY_SSL_HEADER=None)
    def test_trusted_and_untrusted_origins_without_global_proxy_header(self):
        # The XC origin does not depend on the global Django proxy setting.
        self.assertIsNone(settings.SECURE_PROXY_SSL_HEADER)
        self._assert_forwarded_origins("http")

    def _assert_forwarded_origins(self, django_scheme):
        forwarded = {
            "HTTP_HOST": "internal.test:5656",
            "HTTP_X_FORWARDED_HOST": "public.test",
            "HTTP_X_FORWARDED_PROTO": "https",
            "HTTP_X_FORWARDED_PORT": "443",
        }
        cases = [
            ("trusted-443", "10.23.0.0/24", "10.23.0.8", {}, ("public.test", "443", "https")),
            ("trusted-8443", "10.23.0.0/24", "10.23.0.8", {"HTTP_X_FORWARDED_PORT": "8443"}, ("public.test", "8443", "https")),
            ("untrusted-cidr", "10.23.0.0/24", "203.0.113.9", {}, ("internal.test", "5656", "http")),
            ("trust-none", "none", "10.23.0.8", {}, ("internal.test", "5656", "http")),
            ("untrusted-bare-host", "none", "203.0.113.9", {"HTTP_HOST": "internal.test"}, ("internal.test", "80", "http")),
        ]
        for name, config, peer, extra, expected in cases:
            for full in (False, True):
                with self.subTest(case=name, full=full), patch.dict(os.environ, {"DISPATCHARR_TRUSTED_PROXIES": config}):
                    request = self.request(REMOTE_ADDR=peer, **{**forwarded, **extra})
                    self.assertEqual(request.scheme, django_scheme)
                    self.assertEqual(request._get_scheme(), "http")
                    self.assert_origin(request, expected, full)

    def test_explicit_host_port_and_direct_tls(self):
        for secure, host, expected in (
            (False, "direct.test:8080", ("direct.test", "8080", "http")),
            (True, "direct.test", ("direct.test", "443", "https")),
            (True, "direct.test:9443", ("direct.test", "9443", "https")),
            (False, "direct.test", ("direct.test", "80", "http")),
        ):
            for full in (False, True):
                with self.subTest(secure=secure, host=host, full=full), patch.dict(os.environ, {"DISPATCHARR_TRUSTED_PROXIES": "none"}):
                    self.assert_origin(self.request(secure=secure, HTTP_HOST=host, REMOTE_ADDR="203.0.113.9"), expected, full)

    def test_invalid_credentials_still_rejected_before_info(self):
        for endpoint in (views.xc_player_api, views.xc_panel_api):
            request = self.request(HTTP_HOST="direct.test")
            request.GET = request.GET.copy()
            request.GET["password"] = "wrong"
            with patch("apps.output.views.xc_get_info") as get_info:
                response = endpoint(request)
            self.assertEqual(response.status_code, 401)
            self.assertEqual(json.loads(response.content), {"error": "Unauthorized"})
            get_info.assert_not_called()
