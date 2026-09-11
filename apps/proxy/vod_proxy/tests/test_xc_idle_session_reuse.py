"""XC VOD idle-session reuse stays bound to the eligible provider profile."""

from unittest.mock import MagicMock, patch

from django.http import HttpResponseRedirect, StreamingHttpResponse
from django.test import RequestFactory, SimpleTestCase

from apps.proxy.vod_proxy.tests.test_vod_lock_contention import (
    LockAwareFakeRedis,
    _clear_script_cache,
    _import_vod,
    _seed_session,
)


class ScanFakeRedis(LockAwareFakeRedis):
    def scan(self, cursor, match=None, count=None):
        keys = sorted(
            key for key in self._hashes
            if key.startswith("vod_persistent_connection:")
        )
        return 0, keys


def _manager(redis):
    from apps.proxy.vod_proxy.multi_worker_connection_manager import (
        MultiWorkerVODConnectionManager,
    )

    manager = MultiWorkerVODConnectionManager.__new__(MultiWorkerVODConnectionManager)
    manager.redis_client = redis
    manager.worker_id = "test-worker"
    manager.connection_ttl = 1800
    return manager


def _seed_idle(redis, session_id, profile_id, last_activity):
    conn = _seed_session(redis, session_id, active_streams=0, profile_id=profile_id)
    redis._hashes[conn.connection_key].update({
        "client_ip": "192.0.2.10",
        "client_user_agent": "xc-client",
        "last_activity": str(last_activity),
    })


class IdleSessionProfileMatchingTests(SimpleTestCase):
    def setUp(self):
        _clear_script_cache()
        self.redis = ScanFakeRedis()
        self.manager = _manager(self.redis)

    def _find(self, required_profile_id=None):
        return self.manager.find_matching_idle_session(
            content_type="movie",
            content_uuid="abc-123",
            client_ip="192.0.2.10",
            client_user_agent="xc-client",
            required_m3u_profile_id=required_profile_id,
        )

    def test_xc_match_skips_newer_idle_session_from_disabled_provider_profile(self):
        _seed_idle(self.redis, "enabled-a", profile_id=11, last_activity=100)
        _seed_idle(self.redis, "disabled-b", profile_id=22, last_activity=200)

        self.assertEqual(self._find(required_profile_id=11), "enabled-a")

    def test_xc_match_reuses_idle_session_from_selected_eligible_profile(self):
        _seed_idle(self.redis, "enabled-a", profile_id=11, last_activity=100)

        self.assertEqual(self._find(required_profile_id=11), "enabled-a")

    def test_non_xc_match_preserves_existing_cross_profile_behavior(self):
        _seed_idle(self.redis, "profile-b", profile_id=22, last_activity=200)

        self.assertEqual(self._find(), "profile-b")


class XCStreamReuseBindingTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _request(self, path):
        request = self.factory.get(path, HTTP_USER_AGENT="xc-client")
        request.user = MagicMock(is_authenticated=False)
        return request

    @patch("apps.proxy.vod_proxy.views.close_old_connections")
    @patch("apps.proxy.vod_proxy.views.MultiWorkerVODConnectionManager")
    @patch("apps.proxy.vod_proxy.views._select_vod_stream")
    @patch(
        "core.models.CoreSettings.is_default_stream_profile_redirect",
        return_value=False,
    )
    @patch("apps.proxy.vod_proxy.views.network_access_allowed", return_value=True)
    def test_xc_proxy_passes_selected_profile_binding_to_connection_manager(
        self, _network_ok, _is_redirect, mock_select, mock_manager_cls, _close
    ):
        movie = MagicMock(name="movie")
        movie.name = "Shared Movie"
        profile = MagicMock(id=11, max_streams=2)
        mock_select.return_value = {
            "content_obj": movie,
            "m3u_account": MagicMock(name="Enabled A"),
            "m3u_profile": profile,
            "current_connections": 0,
            "final_stream_url": "http://a.invalid/movie-a.mkv",
        }
        manager = MagicMock()
        manager.stream_content_with_session.return_value = StreamingHttpResponse(
            streaming_content=iter([b"data"]), content_type="video/mp4"
        )
        mock_manager_cls.get_instance.return_value = manager

        from apps.proxy.vod_proxy.views import stream_vod

        response = stream_vod(
            self._request("/movie/user/pass/movie-a.mkv?session_id=ignored"),
            "movie",
            "abc-123",
            session_id="xc-session",
            enforce_xc_category=True,
        )

        self.assertIsInstance(response, StreamingHttpResponse)
        self.assertEqual(
            manager.stream_content_with_session.call_args.kwargs[
                "required_m3u_profile_id"
            ],
            11,
        )

    @patch("apps.proxy.vod_proxy.views._find_idle_vod_session", return_value=None)
    @patch("apps.proxy.vod_proxy.views._select_vod_stream")
    @patch(
        "core.models.CoreSettings.is_default_stream_profile_redirect",
        return_value=True,
    )
    @patch("apps.proxy.vod_proxy.views.network_access_allowed", return_value=True)
    def test_xc_redirect_only_searches_idle_sessions_for_selected_profile(
        self, _network_ok, _is_redirect, mock_select, mock_find
    ):
        profile = MagicMock(id=11)
        mock_select.return_value = {
            "content_obj": MagicMock(),
            "m3u_account": MagicMock(name="Enabled A"),
            "m3u_profile": profile,
            "current_connections": 0,
            "final_stream_url": "http://a.invalid/movie-a.mkv",
        }

        from apps.proxy.vod_proxy.views import stream_vod

        response = stream_vod(
            self._request("/movie/user/pass/movie-a.mkv"),
            "movie",
            "abc-123",
            enforce_xc_category=True,
        )

        self.assertIsInstance(response, HttpResponseRedirect)
        self.assertEqual(response["Location"], "http://a.invalid/movie-a.mkv")
        self.assertEqual(
            mock_find.call_args.kwargs["required_m3u_profile_id"], 11
        )
        self.assertEqual(mock_select.call_count, 1)

    def test_xc_explicit_idle_session_from_wrong_profile_is_rejected_without_slot_change(self):
        redis = ScanFakeRedis()
        _seed_idle(redis, "disabled-b", profile_id=22, last_activity=200)
        manager = _manager(redis)
        manager._check_and_reserve_profile_slot = MagicMock(return_value=True)
        profile = MagicMock(id=11, name="Enabled A profile")
        content = MagicMock()
        content.uuid = "abc-123"
        content.name = "Shared Movie"

        response = manager.stream_content_with_session(
            session_id="disabled-b",
            content_obj=content,
            stream_url="http://a.invalid/movie-a.mkv",
            m3u_profile=profile,
            client_ip="192.0.2.10",
            client_user_agent="xc-client",
            request=MagicMock(META={}),
            required_m3u_profile_id=11,
        )

        self.assertEqual(response.status_code, 409)
        manager._check_and_reserve_profile_slot.assert_not_called()
        RedisBackedVODConnection, _ = _import_vod()
        self.assertEqual(
            RedisBackedVODConnection("disabled-b", redis).get_active_streams_count(),
            0,
        )

    def test_xc_profile_mismatch_after_idle_reservation_releases_reservation(self):
        redis = ScanFakeRedis()
        _seed_idle(redis, "disabled-b", profile_id=22, last_activity=200)
        manager = _manager(redis)
        manager.find_matching_idle_session = MagicMock(return_value="disabled-b")
        manager._check_and_reserve_profile_slot = MagicMock(return_value=True)
        profile = MagicMock(id=11, name="Enabled A profile")
        content = MagicMock()
        content.uuid = "abc-123"
        content.name = "Shared Movie"

        response = manager.stream_content_with_session(
            session_id="new-xc-session",
            content_obj=content,
            stream_url="http://a.invalid/movie-a.mkv",
            m3u_profile=profile,
            client_ip="192.0.2.10",
            client_user_agent="xc-client",
            request=MagicMock(META={}),
            required_m3u_profile_id=11,
        )

        self.assertEqual(response.status_code, 409)
        manager._check_and_reserve_profile_slot.assert_not_called()
        RedisBackedVODConnection, _ = _import_vod()
        self.assertEqual(
            RedisBackedVODConnection("disabled-b", redis).get_active_streams_count(),
            0,
        )
