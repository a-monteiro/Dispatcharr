"""Xtream VOD exposure for completed, authorized local DVR recordings."""

import os
import tempfile
from unittest.mock import patch
from uuid import uuid4

from django.http import Http404
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.channels.models import (
    Channel,
    ChannelProfile,
    ChannelProfileMembership,
    Recording,
)
from apps.m3u.models import M3UAccount
from apps.output.views import (
    RECORDING_VOD_CATEGORY_ID,
    RECORDING_VOD_STREAM_ID_BASE,
    xc_get_info,
    xc_get_series,
    xc_get_series_categories,
    xc_get_vod_categories,
    xc_get_vod_info,
    xc_get_vod_streams,
)
from apps.vod.models import (
    M3UMovieRelation,
    M3USeriesRelation,
    M3UVODCategoryRelation,
    Movie,
    Series,
    VODCategory,
)


class XcRecordingVodTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.client = APIClient()
        os.makedirs("/data/recordings", exist_ok=True)
        self.storage = tempfile.TemporaryDirectory(dir="/data/recordings")
        self.settings_override = override_settings(
            DISPATCHARR_RECORDINGS_ROOT=self.storage.name
        )
        self.settings_override.enable()
        self.user = User.objects.create_user(
            username=f"recording-vod-{uuid4().hex[:8]}",
            password="pass",
            user_level=1,
            custom_properties={"xc_password": "xcpass", "dvr_access": "view"},
        )
        self.channel = Channel.objects.create(
            channel_number=900,
            name="Recording source",
            user_level=1,
            hidden_from_output=False,
        )
        self.account = M3UAccount.objects.create(
            name=f"test-vod-{uuid4().hex[:8]}",
            server_url="http://example.com",
            is_active=True,
        )
        self.movie_category = VODCategory.objects.create(
            name="Action", category_type="movie"
        )
        self.movie = Movie.objects.create(name="Existing movie")
        M3UMovieRelation.objects.create(
            m3u_account=self.account,
            movie=self.movie,
            category=self.movie_category,
            stream_id="existing-movie",
        )
        M3UVODCategoryRelation.objects.create(
            m3u_account=self.account, category=self.movie_category, enabled=True
        )
        self.file_path = os.path.join(self.storage.name, "race.mkv")
        with open(self.file_path, "wb") as recording_file:
            recording_file.write(b"recording data")
        now = timezone.now()
        self.recording = Recording.objects.create(
            channel=self.channel,
            start_time=now,
            end_time=now,
            custom_properties={
                "status": "completed",
                "file_path": self.file_path,
                "file_name": "race.mkv",
                "title": "Hungarian Grand Prix",
                "description": "Race recording",
            },
        )
        self.recording_stream_id = str(
            RECORDING_VOD_STREAM_ID_BASE + self.recording.id
        )

    def tearDown(self):
        self.settings_override.disable()
        self.storage.cleanup()

    def _vod_streams(self, user=None, category_id=None):
        return xc_get_vod_streams(
            self.factory.get("/player_api.php"), user or self.user, category_id
        )

    def test_recordings_category_is_first_and_movie_remains_visible(self):
        categories = xc_get_vod_categories(self.user)
        self.assertEqual(
            categories[0],
            {
                "category_id": "999999999",
                "category_name": "Recordings",
                "parent_id": 0,
            },
        )
        self.assertIn("Action", [row["category_name"] for row in categories])

        filtered = self._vod_streams(category_id=RECORDING_VOD_CATEGORY_ID)
        unfiltered = self._vod_streams()
        self.assertEqual([row["stream_id"] for row in filtered], [self.recording_stream_id])
        self.assertIn(self.recording_stream_id, [str(row["stream_id"]) for row in unfiltered])
        self.assertIn(self.movie.id, [row["stream_id"] for row in unfiltered])
        self.assertTrue(self.recording_stream_id.isdecimal())
        self.assertNotIn(self.file_path, str(filtered[0]))

    def test_recording_info_uses_virtual_numeric_id_without_path_disclosure(self):
        info = xc_get_vod_info(
            self.factory.get("/player_api.php"), self.user, self.recording_stream_id
        )
        self.assertEqual(info["movie_data"]["stream_id"], self.recording_stream_id)
        self.assertEqual(info["movie_data"]["category_id"], RECORDING_VOD_CATEGORY_ID)
        self.assertNotIn(self.file_path, str(info))

    def test_movies_and_dvr_view_are_both_required(self):
        self.user.custom_properties = {
            "xc_password": "xcpass",
            "dvr_access": "view",
            "vod_movies_enabled": False,
        }
        self.user.save(update_fields=["custom_properties"])
        self.assertEqual(xc_get_vod_categories(self.user), [])
        self.assertEqual(self._vod_streams(), [])
        with self.assertRaises(Http404):
            xc_get_vod_info(
                self.factory.get("/player_api.php"), self.user, self.recording_stream_id
            )

        self.user.custom_properties = {
            "xc_password": "xcpass",
            "dvr_access": "none",
            "vod_movies_enabled": True,
        }
        self.user.save(update_fields=["custom_properties"])
        self.assertNotIn(
            RECORDING_VOD_CATEGORY_ID,
            [row["category_id"] for row in xc_get_vod_categories(self.user)],
        )
        self.assertNotIn(
            self.recording_stream_id,
            [str(row["stream_id"]) for row in self._vod_streams()],
        )

    def test_streamer_is_denied_recordings_even_if_dvr_view_is_configured(self):
        self.user.user_level = 0
        self.user.save(update_fields=["user_level"])
        self.assertEqual(
            self._vod_streams(category_id=RECORDING_VOD_CATEGORY_ID), []
        )

    def test_view_user_is_channel_profile_scoped(self):
        profile = ChannelProfile.objects.create(name=f"limited-{uuid4().hex[:6]}")
        ChannelProfileMembership.objects.filter(channel_profile=profile).delete()
        self.user.channel_profiles.add(profile)
        self.assertEqual(
            self._vod_streams(category_id=RECORDING_VOD_CATEGORY_ID), []
        )
        ChannelProfileMembership.objects.create(
            channel_profile=profile, channel=self.channel, enabled=True
        )
        self.assertEqual(
            [row["stream_id"] for row in self._vod_streams(category_id=RECORDING_VOD_CATEGORY_ID)],
            [self.recording_stream_id],
        )

    def test_hidden_and_mature_recordings_are_not_exposed_to_view_user(self):
        self.channel.hidden_from_output = True
        self.channel.save(update_fields=["hidden_from_output"])
        self.assertEqual(self._vod_streams(category_id=RECORDING_VOD_CATEGORY_ID), [])
        self.channel.hidden_from_output = False
        self.channel.is_adult = True
        self.channel.save(update_fields=["hidden_from_output", "is_adult"])
        self.user.custom_properties["hide_adult_content"] = True
        self.user.save(update_fields=["custom_properties"])
        self.assertEqual(self._vod_streams(category_id=RECORDING_VOD_CATEGORY_ID), [])

    def test_incomplete_empty_missing_nonregular_and_escape_paths_are_excluded(self):
        now = timezone.now()
        empty = os.path.join(self.storage.name, "empty.mkv")
        open(empty, "wb").close()
        missing = os.path.join(self.storage.name, "missing.mkv")
        outside_dir = tempfile.mkdtemp(dir="/data")
        outside = os.path.join(outside_dir, "outside.mkv")
        with open(outside, "wb") as outside_file:
            outside_file.write(b"outside")
        escaped_link = os.path.join(self.storage.name, "escaped.mkv")
        os.symlink(outside, escaped_link)
        bad_rows = (
            {"status": "recording", "file_path": self.file_path},
            {"status": "completed", "file_path": empty},
            {"status": "completed", "file_path": missing},
            {"status": "completed", "file_path": self.storage.name},
            {"status": "completed", "file_path": outside},
            {"status": "completed", "file_path": escaped_link},
        )
        try:
            for cp in bad_rows:
                Recording.objects.create(
                    channel=self.channel, start_time=now, end_time=now, custom_properties=cp
                )
            self.assertEqual(
                [row["stream_id"] for row in self._vod_streams(category_id=RECORDING_VOD_CATEGORY_ID)],
                [self.recording_stream_id],
            )
        finally:
            os.unlink(outside)
            os.rmdir(outside_dir)

    def test_virtual_id_bounds_and_malformed_values_do_not_alias_recordings(self):
        for vod_id in (
            str(RECORDING_VOD_STREAM_ID_BASE),
            str(int(RECORDING_VOD_CATEGORY_ID)),
            str(int(RECORDING_VOD_CATEGORY_ID) + 1),
            "900000001.0",
            "+900000001",
            "recording-1",
        ):
            with self.assertRaises(Http404):
                xc_get_vod_info(self.factory.get("/player_api.php"), self.user, vod_id)

    def test_credentialed_movie_route_serves_recording_range(self):
        with patch(
            "apps.proxy.vod_proxy.views.network_access_allowed", return_value=True
        ):
            response = self.client.get(
                f"/movie/{self.user.username}/xcpass/{self.recording_stream_id}.mkv",
                HTTP_RANGE="bytes=0-3",
            )
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response["Content-Range"], "bytes 0-3/14")
        self.assertEqual(b"".join(response.streaming_content), b"reco")

    def test_recording_route_preserves_bad_auth_and_network_statuses(self):
        with patch(
            "apps.proxy.vod_proxy.views.network_access_allowed", return_value=True
        ):
            bad_auth = self.client.get(
                f"/movie/{self.user.username}/wrong/{self.recording_stream_id}.mkv"
            )
        self.assertEqual(bad_auth.status_code, 401)
        with patch(
            "apps.proxy.vod_proxy.views.network_access_allowed", return_value=False
        ):
            blocked = self.client.get(
                f"/movie/{self.user.username}/xcpass/{self.recording_stream_id}.mkv"
            )
        self.assertEqual(blocked.status_code, 403)

    def test_recording_route_returns_404_if_file_races_away(self):
        os.unlink(self.file_path)
        with patch(
            "apps.proxy.vod_proxy.views.network_access_allowed", return_value=True
        ):
            response = self.client.get(
                f"/movie/{self.user.username}/xcpass/{self.recording_stream_id}.mkv"
            )
        self.assertEqual(response.status_code, 404)

    def test_server_info_uses_forwarded_origin_only_for_trusted_proxy(self):
        request = self.factory.get(
            "/player_api.php",
            {"username": self.user.username, "password": "xcpass"},
            HTTP_HOST="192.168.1.34:30356",
            HTTP_X_FORWARDED_HOST="tv.example.test",
            HTTP_X_FORWARDED_PROTO="https",
            HTTP_X_FORWARDED_PORT="443",
        )
        with patch("apps.output.views.network_access_allowed", return_value=True), patch(
            "dispatcharr.utils.request_from_trusted_proxy", return_value=True
        ):
            trusted = xc_get_info(request)
        self.assertEqual(trusted["server_info"]["url"], "tv.example.test")
        self.assertEqual(trusted["server_info"]["server_protocol"], "https")
        self.assertEqual(trusted["server_info"]["port"], "443")

        with patch("apps.output.views.network_access_allowed", return_value=True), patch(
            "dispatcharr.utils.request_from_trusted_proxy", return_value=False
        ):
            untrusted = xc_get_info(request)
        self.assertEqual(untrusted["server_info"]["url"], "192.168.1.34")
        self.assertEqual(untrusted["server_info"]["server_protocol"], "http")
        self.assertEqual(untrusted["server_info"]["port"], "30356")


class XcConfiguredCategoryTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user = User.objects.create_user(
            username=f"configured-vod-{uuid4().hex[:8]}",
            password="pass",
            user_level=1,
        )
        self.account = M3UAccount.objects.create(
            name=f"configured-{uuid4().hex[:8]}",
            server_url="http://example.com",
            is_active=True,
        )

    def _movie(self, name, category, *, account=None):
        movie = Movie.objects.create(name=name)
        M3UMovieRelation.objects.create(
            m3u_account=account or self.account,
            movie=movie,
            category=category,
            stream_id=f"movie-{uuid4().hex}",
        )
        return movie

    def _series(self, name, category, *, account=None):
        series = Series.objects.create(name=name)
        return M3USeriesRelation.objects.create(
            m3u_account=account or self.account,
            series=series,
            category=category,
            external_series_id=f"series-{uuid4().hex}",
        )

    def test_disabled_movie_category_is_hidden_from_discovery_and_lists(self):
        category = VODCategory.objects.create(name="Disabled Movies", category_type="movie")
        movie = self._movie("Disabled movie", category)
        M3UVODCategoryRelation.objects.create(
            m3u_account=self.account, category=category, enabled=False
        )
        self.assertNotIn(
            category.id, [int(row["category_id"]) for row in xc_get_vod_categories(self.user)]
        )
        self.assertNotIn(
            movie.id,
            [row["stream_id"] for row in xc_get_vod_streams(self.factory.get("/"), self.user)],
        )
        self.assertEqual(
            xc_get_vod_streams(self.factory.get("/"), self.user, str(category.id)), []
        )

    def test_disabled_series_category_is_hidden_from_discovery_and_lists(self):
        category = VODCategory.objects.create(name="Disabled Series", category_type="series")
        relation = self._series("Disabled series", category)
        M3UVODCategoryRelation.objects.create(
            m3u_account=self.account, category=category, enabled=False
        )
        self.assertNotIn(
            category.id,
            [int(row["category_id"]) for row in xc_get_series_categories(self.user)],
        )
        self.assertNotIn(
            relation.id,
            [row["series_id"] for row in xc_get_series(self.factory.get("/"), self.user)],
        )
        self.assertEqual(
            xc_get_series(self.factory.get("/"), self.user, str(category.id)), []
        )

    def test_category_enablement_is_matched_to_the_content_account(self):
        other = M3UAccount.objects.create(
            name=f"other-{uuid4().hex[:8]}", server_url="http://other.test", is_active=True
        )
        category = VODCategory.objects.create(name="Mixed", category_type="movie")
        hidden = self._movie("Wrong-account enabled", category)
        visible = self._movie("Same-account enabled", category, account=other)
        M3UVODCategoryRelation.objects.create(
            m3u_account=self.account, category=category, enabled=False
        )
        M3UVODCategoryRelation.objects.create(
            m3u_account=other, category=category, enabled=True
        )
        stream_ids = [
            row["stream_id"]
            for row in xc_get_vod_streams(self.factory.get("/"), self.user)
        ]
        self.assertNotIn(hidden.id, stream_ids)
        self.assertIn(visible.id, stream_ids)

    def test_no_language_prefix_is_hardcoded_when_category_is_enabled(self):
        movie_category = VODCategory.objects.create(name="|AR| Movies", category_type="movie")
        series_category = VODCategory.objects.create(name="|RU| Series", category_type="series")
        movie = self._movie("Arabic movie", movie_category)
        series_relation = self._series("Russian series", series_category)
        M3UVODCategoryRelation.objects.create(
            m3u_account=self.account, category=movie_category, enabled=True
        )
        M3UVODCategoryRelation.objects.create(
            m3u_account=self.account, category=series_category, enabled=True
        )
        self.assertIn(
            movie.id,
            [row["stream_id"] for row in xc_get_vod_streams(self.factory.get("/"), self.user)],
        )
        self.assertIn(
            series_relation.id,
            [row["series_id"] for row in xc_get_series(self.factory.get("/"), self.user)],
        )
