"""Xtream VOD exposure for completed local DVR recordings."""
import os
import tempfile
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone
from django.test.client import RequestFactory
from django.http import Http404
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.channels.models import Channel, Recording
from apps.m3u.models import M3UAccount
from apps.vod.models import (
    Movie,
    M3UMovieRelation,
    M3UVODCategoryRelation,
    M3USeriesRelation,
    Series,
    VODCategory,
)
from apps.output.views import (
    xc_get_info,
    xc_get_series,
    xc_get_series_categories,
    xc_get_vod_categories,
    xc_get_vod_info,
    xc_get_vod_streams,
)


class XcRecordingVodTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.client = APIClient()
        self.user = User.objects.create_user(
            username=f"recording-vod-{uuid4().hex[:8]}",
            password="pass",
            user_level=10,
            custom_properties={"xc_password": "xcpass"},
        )
        self.channel = Channel.objects.create(
            channel_number=900,
            name="Recording source",
            hidden_from_output=False,
        )
        self.account = M3UAccount.objects.create(
            name=f"test-vod-{uuid4().hex[:8]}",
            server_url="http://example.com",
            is_active=True,
        )
        movie_category = VODCategory.objects.create(name="Action", category_type="movie")
        movie = Movie.objects.create(name="Existing movie")
        M3UMovieRelation.objects.create(
            m3u_account=self.account,
            movie=movie,
            category=movie_category,
            stream_id="existing-movie",
        )
        M3UVODCategoryRelation.objects.create(
            m3u_account=self.account, category=movie_category, enabled=True
        )
        self.file = tempfile.NamedTemporaryFile(suffix=".mkv", delete=False)
        self.file.write(b"recording data")
        self.file.close()
        now = timezone.now()
        self.recording = Recording.objects.create(
            channel=self.channel,
            start_time=now,
            end_time=now,
            custom_properties={
                "status": "completed",
                "file_path": self.file.name,
                "file_name": "race.mkv",
                "title": "Hungarian Grand Prix",
            },
        )
        self.recording_stream_id = str(900_000_000 + self.recording.id)

    def tearDown(self):
        if os.path.exists(self.file.name):
            os.unlink(self.file.name)

    def test_xc_server_info_uses_forwarded_public_origin(self):
        request = self.factory.get(
            "/player_api.php",
            {"username": self.user.username, "password": "xcpass"},
            HTTP_HOST="192.168.1.34:30356",
            HTTP_X_FORWARDED_HOST="tv.example.test",
            HTTP_X_FORWARDED_PROTO="https",
            HTTP_X_FORWARDED_PORT="443",
        )

        info = xc_get_info(request)

        self.assertEqual(info["server_info"]["url"], "tv.example.test")
        self.assertEqual(info["server_info"]["server_protocol"], "https")
        self.assertEqual(info["server_info"]["port"], "443")

    def test_completed_nonempty_recording_appears_in_dedicated_vod_category(self):
        categories = xc_get_vod_categories(self.user)
        self.assertEqual(
            categories[0],
            {"category_id": "999999999", "category_name": "Recordings", "parent_id": 0},
        )
        self.assertIn(
            {"category_id": "999999999", "category_name": "Recordings", "parent_id": 0},
            categories,
        )

        streams = xc_get_vod_streams(
            self.factory.get("/player_api.php"), self.user, "999999999"
        )
        self.assertEqual(len(streams), 1)
        self.assertEqual(streams[0]["stream_id"], self.recording_stream_id)
        self.assertEqual(streams[0]["name"], "Hungarian Grand Prix")
        self.assertEqual(streams[0]["container_extension"], "mkv")
        self.assertNotIn(self.file.name, str(streams[0]))

    def test_disabled_vod_category_configuration_hides_movie_and_series(self):
        movie_category = VODCategory.objects.create(name="|DE| Movies", category_type="movie")
        movie = Movie.objects.create(name="German catalogue movie")
        M3UMovieRelation.objects.create(
            m3u_account=self.account,
            movie=movie,
            category=movie_category,
            stream_id="german-movie",
        )
        M3UVODCategoryRelation.objects.create(
            m3u_account=self.account, category=movie_category, enabled=False
        )

        series_category = VODCategory.objects.create(name="|DE| Series", category_type="series")
        series = Series.objects.create(name="German catalogue series")
        relation = M3USeriesRelation.objects.create(
            m3u_account=self.account,
            series=series,
            category=series_category,
            external_series_id="german-series",
        )
        M3UVODCategoryRelation.objects.create(
            m3u_account=self.account, category=series_category, enabled=False
        )

        self.assertNotIn("|DE| Movies", [c["category_name"] for c in xc_get_vod_categories(self.user)])
        self.assertNotIn("german-movie", [str(s["stream_id"]) for s in xc_get_vod_streams(self.factory.get("/player_api.php"), self.user)])
        self.assertNotIn("|DE| Series", [c["category_name"] for c in xc_get_series_categories(self.user)])
        self.assertNotIn(str(relation.id), [str(s["series_id"]) for s in xc_get_series(self.factory.get("/player_api.php"), self.user)])

    def test_arabic_prefixed_movie_category_and_streams_are_hidden(self):
        category = VODCategory.objects.create(name="|AR| Movies", category_type="movie")
        movie = Movie.objects.create(name="Arabic catalogue movie")
        M3UMovieRelation.objects.create(
            m3u_account=self.account,
            movie=movie,
            category=category,
            stream_id="arabic-movie",
        )

        M3UVODCategoryRelation.objects.create(
            m3u_account=self.account, category=category, enabled=False
        )

        self.assertNotIn("|AR| Movies", [c["category_name"] for c in xc_get_vod_categories(self.user)])
        self.assertNotIn("arabic-movie", [str(s["stream_id"]) for s in xc_get_vod_streams(self.factory.get("/player_api.php"), self.user)])

    def test_arabic_prefixed_series_category_and_series_are_hidden(self):
        category = VODCategory.objects.create(name="|AR| Series", category_type="series")
        series = Series.objects.create(name="Arabic catalogue series")
        relation = M3USeriesRelation.objects.create(
            m3u_account=self.account,
            series=series,
            category=category,
            external_series_id="arabic-series",
        )

        M3UVODCategoryRelation.objects.create(
            m3u_account=self.account, category=category, enabled=False
        )

        self.assertNotIn("|AR| Series", [c["category_name"] for c in xc_get_series_categories(self.user)])
        self.assertNotIn(str(relation.id), [str(s["series_id"]) for s in xc_get_series(self.factory.get("/player_api.php"), self.user)])

    def test_hindi_chinese_and_russian_vod_categories_are_hidden(self):
        movie_stream_ids = []
        series_relation_ids = []
        for tag, language in (
            ("IN", "Hindi"),
            ("CN", "Chinese"),
            ("RU", "Russian"),
            ("IR", "Persian"),
            ("PK", "Urdu"),
        ):
            movie_category = VODCategory.objects.create(
                name=f"|{tag}| {language} Movies", category_type="movie"
            )
            movie = Movie.objects.create(name=f"{language} catalogue movie")
            stream_id = f"{tag.lower()}-movie"
            M3UMovieRelation.objects.create(
                m3u_account=self.account,
                movie=movie,
                category=movie_category,
                stream_id=stream_id,
            )
            M3UVODCategoryRelation.objects.create(
                m3u_account=self.account, category=movie_category, enabled=False
            )
            movie_stream_ids.append(stream_id)

            series_category = VODCategory.objects.create(
                name=f"|{tag}| {language} Series", category_type="series"
            )
            series = Series.objects.create(name=f"{language} catalogue series")
            relation = M3USeriesRelation.objects.create(
                m3u_account=self.account,
                series=series,
                category=series_category,
                external_series_id=f"{tag.lower()}-series",
            )
            M3UVODCategoryRelation.objects.create(
                m3u_account=self.account, category=series_category, enabled=False
            )
            series_relation_ids.append(str(relation.id))

        movie_categories = [c["category_name"] for c in xc_get_vod_categories(self.user)]
        movie_streams = [str(s["stream_id"]) for s in xc_get_vod_streams(self.factory.get("/player_api.php"), self.user)]
        series_categories = [c["category_name"] for c in xc_get_series_categories(self.user)]
        series_ids = [str(s["series_id"]) for s in xc_get_series(self.factory.get("/player_api.php"), self.user)]

        self.assertFalse(any(name.startswith(("|IN|", "|CN|", "|RU|", "|IR|", "|PK|")) for name in movie_categories))
        self.assertFalse(any(stream_id in movie_streams for stream_id in movie_stream_ids))
        self.assertFalse(any(name.startswith(("|IN|", "|CN|", "|RU|", "|IR|", "|PK|")) for name in series_categories))
        self.assertFalse(any(series_id in series_ids for series_id in series_relation_ids))

    def test_unfiltered_vod_streams_include_completed_recordings_for_clients_that_filter_locally(self):
        streams = xc_get_vod_streams(self.factory.get("/player_api.php"), self.user)
        self.assertIn(
            self.recording_stream_id,
            [row["stream_id"] for row in streams],
        )

    def test_incomplete_or_missing_recording_is_not_exposed(self):
        now = timezone.now()
        Recording.objects.create(
            channel=self.channel,
            start_time=now,
            end_time=now,
            custom_properties={"status": "recording", "file_path": self.file.name},
        )
        Recording.objects.create(
            channel=self.channel,
            start_time=now,
            end_time=now,
            custom_properties={"status": "completed", "file_path": "/missing/file.mkv"},
        )
        streams = xc_get_vod_streams(
            self.factory.get("/player_api.php"), self.user, "999999999"
        )
        self.assertEqual([row["stream_id"] for row in streams], [self.recording_stream_id])

    def test_xc_movie_route_streams_completed_recording_with_range_support(self):
        with patch("apps.proxy.vod_proxy.views.network_access_allowed", return_value=True), patch(
            "apps.channels.api_views.network_access_allowed", return_value=True
        ):
            response = self.client.get(
                f"/movie/{self.user.username}/xcpass/{self.recording_stream_id}.mkv",
                HTTP_RANGE="bytes=0-3",
            )
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response["Content-Range"], "bytes 0-3/14")

    def test_recording_info_is_available_only_to_authorized_user(self):
        info = xc_get_vod_info(
            self.factory.get("/player_api.php"), self.user, self.recording_stream_id
        )
        self.assertEqual(info["movie_data"]["stream_id"], self.recording_stream_id)
        self.assertNotIn(self.file.name, str(info))

        self.channel.hidden_from_output = True
        self.channel.save(update_fields=["hidden_from_output"])
        with self.assertRaises(Http404):
            xc_get_vod_info(
                self.factory.get("/player_api.php"), self.user, self.recording_stream_id
            )
