"""XC VOD session reuse stays bound to category-eligible provider profiles.

Rewritten for the #1884 resume API (``_find_resumable_vod_session`` /
``MultiWorkerVODConnectionManager.find_matching_sessions``). XC playback may
only resume, wait on, adopt or join a session whose stored M3U profile belongs
to an account with an enabled-category relation for the content. Every check
fails closed: no eligible relation, an unreadable hash, or a missing profile id
never yields reuse. Non-XC callers keep upstream's behaviour unchanged.
"""

from contextlib import ExitStack
from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.http import StreamingHttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase

from apps.proxy.vod_proxy.tests.test_vod_bare_url_resume import (
    CLIENT_IP,
    CLIENT_UA,
    FakeSessionRedis,
    make_manager,
    seed_session,
)
from apps.proxy.vod_proxy.tests.test_vod_lock_contention import (
    _clear_script_cache,
    _import_vod,
)

MANAGER = "apps.proxy.vod_proxy.multi_worker_connection_manager"
CONTENT = "abc-123"


def _seed(redis, session_id, profile_id, last_activity, active_streams=0, content_uuid=CONTENT):
    seed_session(
        redis, session_id, content_uuid=content_uuid, profile_id=profile_id,
        active_streams=active_streams, last_activity=last_activity,
    )


class FindMatchingSessionsProfileFilterTests(SimpleTestCase):
    """Manager-level filter on the new scan API."""

    def setUp(self):
        _clear_script_cache()
        self.redis = FakeSessionRedis()
        self.manager = make_manager(self.redis)

    def _find(self, allowed=None, include_active=False):
        return [
            (m.session_id, m.active)
            for m in self.manager.find_matching_sessions(
                content_type="movie", content_uuid=CONTENT, client_ip=CLIENT_IP,
                client_user_agent=CLIENT_UA, user_id="unknown",
                include_active=include_active, allowed_m3u_profile_ids=allowed,
            )
        ]

    def test_xc_match_skips_newer_idle_session_from_ineligible_profile(self):
        _seed(self.redis, "enabled-a", profile_id=11, last_activity=100)
        _seed(self.redis, "disabled-b", profile_id=22, last_activity=200)

        self.assertEqual(self._find(allowed={"11"}), [("enabled-a", False)])

    def test_xc_wait_candidates_exclude_running_session_from_ineligible_profile(self):
        _seed(self.redis, "enabled-a", profile_id=11, last_activity=100, active_streams=1)
        _seed(self.redis, "disabled-b", profile_id=22, last_activity=200, active_streams=1)

        self.assertEqual(
            self._find(allowed=frozenset({"11"}), include_active=True),
            [("enabled-a", True)],
        )

    def test_xc_empty_eligible_set_matches_nothing(self):
        _seed(self.redis, "enabled-a", profile_id=11, last_activity=100)

        self.assertEqual(self._find(allowed=frozenset()), [])

    def test_xc_session_without_profile_id_is_never_matched(self):
        _seed(self.redis, "no-profile", profile_id=None, last_activity=100)

        self.assertEqual(self._find(allowed={"11"}), [])

    def test_non_xc_match_preserves_upstream_cross_profile_behaviour(self):
        _seed(self.redis, "enabled-a", profile_id=11, last_activity=100)
        _seed(self.redis, "disabled-b", profile_id=22, last_activity=200)

        self.assertEqual(
            self._find(), [("disabled-b", False), ("enabled-a", False)]
        )

    def test_find_matching_idle_session_forwards_eligible_set(self):
        _seed(self.redis, "disabled-b", profile_id=22, last_activity=200)

        self.assertIsNone(self.manager.find_matching_idle_session(
            "movie", CONTENT, CLIENT_IP, CLIENT_UA, "unknown",
            allowed_m3u_profile_ids={"11"},
        ))
        self.assertEqual(self.manager.find_matching_idle_session(
            "movie", CONTENT, CLIENT_IP, CLIENT_UA, "unknown",
        ), "disabled-b")


class _EligibilityFixture:
    """Account A has an enabled category relation; B's category is disabled."""

    def _build(self):
        from apps.m3u.models import M3UAccount
        from apps.vod.models import (
            M3UMovieRelation, M3UVODCategoryRelation, Movie, VODCategory,
        )

        def account(name, priority):
            return M3UAccount.objects.create(
                name=f"{name}-{uuid4().hex[:6]}", server_url=f"http://{name}.invalid",
                username="u", password="p", account_type=M3UAccount.Types.XC,
                is_active=True, priority=priority,
            )

        self.account_a = account("enabled-a", 1)
        self.account_b = account("disabled-b", 10)
        self.profile_a = self.account_a.profiles.get(is_default=True)
        self.profile_b = self.account_b.profiles.get(is_default=True)
        category = VODCategory.objects.create(name="Movies", category_type="movie")
        for acct, enabled in ((self.account_a, True), (self.account_b, False)):
            M3UVODCategoryRelation.objects.create(
                m3u_account=acct, category=category, enabled=enabled,
            )
        self.movie = Movie.objects.create(name="Shared Movie")
        self.content_uuid = str(self.movie.uuid)
        for acct, sid in ((self.account_a, "movie-a"), (self.account_b, "movie-b")):
            M3UMovieRelation.objects.create(
                movie=self.movie, m3u_account=acct, category=category,
                stream_id=sid, container_extension="mkv",
            )


class FindResumableVodSessionXCTests(_EligibilityFixture, TestCase):
    def setUp(self):
        _clear_script_cache()
        self._build()
        self.redis = FakeSessionRedis()
        self.manager = make_manager(self.redis)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch(
            "apps.proxy.vod_proxy.views.MultiWorkerVODConnectionManager.get_instance",
            return_value=self.manager,
        ))
        stack.enter_context(patch(f"{MANAGER}.SESSION_SETTLE_SECONDS", 0.05))
        stack.enter_context(patch(f"{MANAGER}._SETTLE_POLL_SECONDS", 0.01))

    def _resume(self, enforce, wait_for_active=True):
        from apps.proxy.vod_proxy.views import _find_resumable_vod_session

        return _find_resumable_vod_session(
            "movie", self.content_uuid, None, None, CLIENT_IP, CLIENT_UA, None,
            wait_for_active=wait_for_active, enforce_xc_category=enforce,
        )

    def test_xc_does_not_resume_idle_session_of_ineligible_provider(self):
        _seed(self.redis, "disabled-b", self.profile_b.id, 200, content_uuid=self.content_uuid)

        self.assertIsNone(self._resume(enforce=True))

    def test_xc_resumes_idle_session_of_eligible_provider_over_newer_ineligible(self):
        _seed(self.redis, "enabled-a", self.profile_a.id, 100, content_uuid=self.content_uuid)
        _seed(self.redis, "disabled-b", self.profile_b.id, 200, content_uuid=self.content_uuid)

        self.assertEqual(self._resume(enforce=True), "enabled-a")

    def test_xc_never_waits_on_running_session_of_ineligible_provider(self):
        _seed(self.redis, "disabled-b", self.profile_b.id, 200, active_streams=1,
              content_uuid=self.content_uuid)

        with patch.object(self.manager, "wait_for_any_session_idle") as wait:
            self.assertIsNone(self._resume(enforce=True))
        wait.assert_not_called()

    def test_xc_without_any_eligible_relation_never_scans(self):
        from apps.vod.models import M3UVODCategoryRelation

        M3UVODCategoryRelation.objects.update(enabled=False)
        _seed(self.redis, "enabled-a", self.profile_a.id, 100, content_uuid=self.content_uuid)

        with patch.object(self.manager, "find_matching_sessions") as scan:
            self.assertIsNone(self._resume(enforce=True))
        scan.assert_not_called()

    def test_non_xc_resume_keeps_upstream_cross_profile_behaviour(self):
        _seed(self.redis, "disabled-b", self.profile_b.id, 200, content_uuid=self.content_uuid)

        self.assertEqual(self._resume(enforce=False), "disabled-b")


class XCStreamVodWiringTests(_EligibilityFixture, TestCase):
    def setUp(self):
        self._build()
        self.factory = RequestFactory()

    def _request(self, path):
        request = self.factory.get(path, HTTP_USER_AGENT=CLIENT_UA, REMOTE_ADDR=CLIENT_IP)
        request.user = MagicMock(is_authenticated=False)
        return request

    def _manager(self, mock_manager_cls):
        manager = MagicMock()
        manager.stream_content_with_session.return_value = StreamingHttpResponse(
            streaming_content=iter([b"data"]), content_type="video/mp4"
        )
        mock_manager_cls.get_instance.return_value = manager
        return manager

    @patch("apps.proxy.vod_proxy.views.close_old_connections")
    @patch("apps.proxy.vod_proxy.views.MultiWorkerVODConnectionManager")
    @patch("core.models.CoreSettings.is_default_stream_profile_redirect", return_value=False)
    @patch("apps.proxy.vod_proxy.views.network_access_allowed", return_value=True)
    def test_xc_proxy_binds_connection_manager_to_eligible_profiles(
        self, _network_ok, _is_redirect, mock_manager_cls, _close
    ):
        manager = self._manager(mock_manager_cls)

        from apps.proxy.vod_proxy.views import stream_vod

        with patch("apps.proxy.vod_proxy.views._get_m3u_profile",
                   return_value=(self.profile_a, 0)), \
             patch("apps.proxy.vod_proxy.views._build_vod_stream_url",
                   return_value="http://enabled-a.invalid/movie-a.mkv"):
            response = stream_vod(
                self._request("/movie/u/p/movie-a.mkv?session_id=xc-session"),
                "movie", self.content_uuid, session_id="xc-session",
                enforce_xc_category=True,
            )

        self.assertIsInstance(response, StreamingHttpResponse)
        kwargs = manager.stream_content_with_session.call_args.kwargs
        self.assertEqual(kwargs["m3u_profile"], self.profile_a)
        allowed = kwargs["allowed_m3u_profile_ids"]
        self.assertIn(str(self.profile_a.id), allowed)
        self.assertNotIn(str(self.profile_b.id), allowed)

    @patch("apps.proxy.vod_proxy.views.close_old_connections")
    @patch("apps.proxy.vod_proxy.views.MultiWorkerVODConnectionManager")
    @patch("core.models.CoreSettings.is_default_stream_profile_redirect", return_value=False)
    @patch("apps.proxy.vod_proxy.views.network_access_allowed", return_value=True)
    def test_non_xc_proxy_does_not_bind_profiles(
        self, _network_ok, _is_redirect, mock_manager_cls, _close
    ):
        manager = self._manager(mock_manager_cls)

        from apps.proxy.vod_proxy.views import stream_vod

        with patch("apps.proxy.vod_proxy.views._get_m3u_profile",
                   return_value=(self.profile_b, 0)), \
             patch("apps.proxy.vod_proxy.views._build_vod_stream_url",
                   return_value="http://disabled-b.invalid/movie-b.mkv"):
            stream_vod(
                self._request(f"/proxy/vod/movie/{self.content_uuid}/s"),
                "movie", self.content_uuid, session_id="s",
            )

        self.assertIsNone(
            manager.stream_content_with_session.call_args.kwargs["allowed_m3u_profile_ids"]
        )

    @patch("apps.proxy.vod_proxy.views.close_old_connections")
    @patch("apps.proxy.vod_proxy.views._find_resumable_vod_session", return_value=None)
    @patch("apps.proxy.vod_proxy.views._select_vod_stream")
    @patch("core.models.CoreSettings.is_default_stream_profile_redirect", return_value=True)
    @patch("apps.proxy.vod_proxy.views.network_access_allowed", return_value=True)
    def test_xc_bare_url_resume_and_redirect_enforce_category(
        self, _network_ok, _is_redirect, mock_select, mock_find, _close
    ):
        mock_select.return_value = {
            "content_obj": self.movie, "m3u_account": self.account_a,
            "m3u_profile": self.profile_a, "current_connections": 0,
            "final_stream_url": "http://enabled-a.invalid/movie-a.mkv",
            "candidates": [],
        }

        from apps.proxy.vod_proxy.views import stream_vod

        response = stream_vod(
            self._request("/movie/u/p/movie-a.mkv"), "movie", self.content_uuid,
            enforce_xc_category=True,
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(mock_find.call_args.kwargs["enforce_xc_category"])
        self.assertTrue(mock_find.call_args.kwargs["wait_for_active"])
        self.assertTrue(mock_select.call_args.kwargs["enforce_xc_category"])


class XCConnectionManagerGuardTests(SimpleTestCase):
    """stream_content_with_session fails closed on an ineligible session."""

    def _content(self):
        content = MagicMock()
        content.uuid = CONTENT
        content.name = "Shared Movie"
        return content

    def _call(self, manager, session_id):
        return manager.stream_content_with_session(
            session_id=session_id, content_obj=self._content(),
            stream_url="http://a.invalid/movie-a.mkv",
            m3u_profile=MagicMock(id=11, name="Enabled A profile"),
            client_ip=CLIENT_IP, client_user_agent=CLIENT_UA,
            request=MagicMock(META={}), allowed_m3u_profile_ids=frozenset({"11"}),
        )

    def test_xc_explicit_url_session_from_ineligible_profile_is_rejected(self):
        _clear_script_cache()
        redis = FakeSessionRedis()
        _seed(redis, "disabled-b", profile_id=22, last_activity=200)
        manager = make_manager(redis)
        manager._check_and_reserve_profile_slot = MagicMock(return_value=True)

        response = self._call(manager, "disabled-b")

        self.assertEqual(response.status_code, 409)
        manager._check_and_reserve_profile_slot.assert_not_called()
        RedisBackedVODConnection, _ = _import_vod()
        self.assertEqual(
            RedisBackedVODConnection("disabled-b", redis).get_active_streams_count(), 0
        )

    def test_xc_adopted_idle_session_profile_mismatch_releases_reservation(self):
        _clear_script_cache()
        redis = FakeSessionRedis()
        _seed(redis, "disabled-b", profile_id=22, last_activity=200)
        manager = make_manager(redis)
        # Simulates the profile changing between the filtered scan and adoption.
        manager.find_matching_idle_session = MagicMock(return_value="disabled-b")
        manager._check_and_reserve_profile_slot = MagicMock(return_value=True)

        response = self._call(manager, "new-xc-session")

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            manager.find_matching_idle_session.call_args.kwargs["allowed_m3u_profile_ids"],
            frozenset({"11"}),
        )
        manager._check_and_reserve_profile_slot.assert_not_called()
        RedisBackedVODConnection, _ = _import_vod()
        self.assertEqual(
            RedisBackedVODConnection("disabled-b", redis).get_active_streams_count(), 0
        )


class XCCreateRaceProfileTests(TestCase):
    """The hash is absent until another worker wins create_connection."""

    def _race(self, initial_count, state_kind, enforce=True):
        from apps.m3u.models import M3UAccount, M3UAccountProfile

        _clear_script_cache()
        connection_cls, _ = _import_vod()
        account = M3UAccount.objects.create(name=f"Race provider {state_kind}-{initial_count}")
        selected = account.profiles.get(is_default=True)
        winner = M3UAccountProfile.objects.create(
            m3u_account=account, name="Winner", search_pattern="^(.*)$",
            replace_pattern="$1", max_streams=5,
        )
        bound = selected if state_kind == "matching" else winner
        redis = FakeSessionRedis()
        manager = make_manager(redis)
        manager.find_matching_idle_session = MagicMock(return_value=None)
        redis.set(f"profile_connections:{selected.id}", 4)
        redis.set(f"profile_connections:{winner.id}", initial_count)
        if bound == selected:
            redis.set(f"profile_connections:{selected.id}", 4 + initial_count)
        before_selected = int(redis.get(f"profile_connections:{selected.id}"))
        before_winner = int(redis.get(f"profile_connections:{winner.id}"))

        def reserve(profile):
            redis.incr(f"profile_connections:{profile.id}")
            return True

        manager._check_and_reserve_profile_slot = MagicMock(side_effect=reserve)
        manager._decrement_profile_connections = MagicMock(
            wraps=manager._decrement_profile_connections,
        )
        real_get = connection_cls._get_connection_state
        created = []

        def get_state(conn):
            if not created or state_kind == "unreadable":
                return None
            return real_get(conn)

        def lose_create(conn, **kwargs):
            self.assertFalse(created)
            self.assertIsNone(real_get(conn))
            created.append(kwargs)
            seed_session(
                redis, "xc-race", content_uuid=CONTENT, active_streams=initial_count,
                profile_id=None if state_kind == "missing_profile" else bound.id,
            )
            return "exists"

        upstream = MagicMock(headers={})
        content = MagicMock(uuid=CONTENT)
        with ExitStack() as stack:
            stack.enter_context(patch.object(connection_cls, "_get_connection_state", get_state))
            stack.enter_context(patch.object(connection_cls, "create_connection", lose_create))
            get_stream = stack.enter_context(
                patch.object(connection_cls, "get_stream", return_value=upstream))
            stack.enter_context(patch.object(
                connection_cls, "get_headers", return_value={"content_type": "video/mp4"}))
            stack.enter_context(patch.object(manager, "_send_vod_event"))
            decrement = stack.enter_context(patch.object(
                connection_cls, "decrement_active_streams", autospec=True,
                side_effect=connection_cls.decrement_active_streams,
            ))
            response = manager.stream_content_with_session(
                session_id="xc-race", content_obj=content,
                stream_url="http://selected.invalid/movie.mkv", m3u_profile=selected,
                client_ip=CLIENT_IP, client_user_agent=CLIENT_UA,
                request=MagicMock(META={}),
                allowed_m3u_profile_ids=frozenset({str(selected.id)}) if enforce else None,
            )
            self.assertEqual(len(created), 1)
            if enforce and state_kind != "matching":
                self.assertEqual(response.status_code, 409)
                get_stream.assert_not_called()
                decrement.assert_called_once()
                manager._check_and_reserve_profile_slot.assert_called_once_with(selected)
                manager._decrement_profile_connections.assert_called_once_with(selected.id)
                self.assertEqual(int(redis.get(f"profile_connections:{selected.id}")), before_selected)
                self.assertEqual(int(redis.get(f"profile_connections:{winner.id}")), before_winner)
                self.assertEqual(
                    connection_cls("xc-race", redis).get_active_streams_count(), initial_count)
            else:
                self.assertEqual(response.status_code, 200)
                get_stream.assert_called_once()
                self.assertEqual(
                    connection_cls("xc-race", redis).get_active_streams_count(), initial_count + 1)
                expected_selected = before_selected + (state_kind == "matching" and initial_count == 0)
                self.assertEqual(int(redis.get(f"profile_connections:{selected.id}")), expected_selected)
                expected_winner = before_winner + (state_kind != "matching" and initial_count == 0)
                self.assertEqual(int(redis.get(f"profile_connections:{winner.id}")), expected_winner)
                # No request_finished/body teardown inside the TestCase
                # transaction; no provider HTTP/body was opened.

    def test_xc_create_race_wrong_profile_releases_only_own_reservations(self):
        for initial_count in (0, 1):
            with self.subTest(initial_count=initial_count):
                self._race(initial_count, "wrong")

    def test_xc_create_race_unreadable_state_fails_closed(self):
        for initial_count in (0, 1):
            with self.subTest(initial_count=initial_count):
                self._race(initial_count, "unreadable")

    def test_xc_create_race_missing_profile_fails_closed(self):
        for initial_count in (0, 1):
            with self.subTest(initial_count=initial_count):
                self._race(initial_count, "missing_profile")

    def test_xc_create_race_matching_profile_succeeds(self):
        for initial_count in (0, 1):
            with self.subTest(initial_count=initial_count):
                self._race(initial_count, "matching")

    def test_non_xc_create_race_adopts_winner_profile_unchanged(self):
        for initial_count in (0, 1):
            with self.subTest(initial_count=initial_count):
                self._race(initial_count, "wrong", enforce=False)
