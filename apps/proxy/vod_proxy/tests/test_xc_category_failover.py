"""XC VOD selection never crosses into disabled provider categories."""

from unittest.mock import MagicMock, patch

from django.test import TestCase

from apps.m3u.models import M3UAccount
from apps.proxy.vod_proxy.views import _get_content_and_relation, _select_vod_stream
from apps.vod.models import (
    Episode,
    M3UEpisodeRelation,
    M3UMovieRelation,
    M3USeriesRelation,
    M3UVODCategoryRelation,
    Movie,
    Series,
    VODCategory,
)


class XCCategoryFailoverTests(TestCase):
    def setUp(self):
        self.enabled_account = M3UAccount.objects.create(
            name='Enabled A', server_url='http://a.invalid', username='a', password='a',
            account_type=M3UAccount.Types.XC, is_active=True, priority=1,
        )
        self.disabled_account = M3UAccount.objects.create(
            name='Disabled B', server_url='http://b.invalid', username='b', password='b',
            account_type=M3UAccount.Types.XC, is_active=True, priority=10,
        )
        self.movie_category = VODCategory.objects.create(name='Movies', category_type='movie')
        self.series_category = VODCategory.objects.create(name='Series', category_type='series')
        for account, enabled in ((self.enabled_account, True), (self.disabled_account, False)):
            M3UVODCategoryRelation.objects.create(
                m3u_account=account, category=self.movie_category, enabled=enabled,
            )
            M3UVODCategoryRelation.objects.create(
                m3u_account=account, category=self.series_category, enabled=enabled,
            )

        self.movie = Movie.objects.create(name='Shared Movie')
        self.movie_a = M3UMovieRelation.objects.create(
            movie=self.movie, m3u_account=self.enabled_account,
            category=self.movie_category, stream_id='movie-a', container_extension='mkv',
        )
        self.movie_b = M3UMovieRelation.objects.create(
            movie=self.movie, m3u_account=self.disabled_account,
            category=self.movie_category, stream_id='movie-b', container_extension='mkv',
        )

        self.series = Series.objects.create(name='Shared Series')
        self.series_a = M3USeriesRelation.objects.create(
            series=self.series, m3u_account=self.enabled_account,
            category=self.series_category, external_series_id='series-a',
        )
        self.series_b = M3USeriesRelation.objects.create(
            series=self.series, m3u_account=self.disabled_account,
            category=self.series_category, external_series_id='series-b',
        )
        self.episode = Episode.objects.create(
            series=self.series, name='Pilot', season_number=1, episode_number=1,
        )
        self.episode_a = M3UEpisodeRelation.objects.create(
            episode=self.episode, m3u_account=self.enabled_account,
            series_relation=self.series_a, stream_id='episode-a',
            container_extension='mkv',
        )
        self.episode_b = M3UEpisodeRelation.objects.create(
            episode=self.episode, m3u_account=self.disabled_account,
            series_relation=self.series_b, stream_id='episode-b',
            container_extension='mkv',
        )

    def _assert_only_enabled_candidate(self, content_type, content, disabled_stream):
        obj, selected, candidates = _get_content_and_relation(
            content_type,
            content.uuid,
            preferred_m3u_account_id=self.disabled_account.id,
            preferred_stream_id=disabled_stream,
            enforce_xc_category=True,
        )
        self.assertEqual(obj, content)
        self.assertEqual(selected.m3u_account_id, self.enabled_account.id)
        self.assertEqual([r.m3u_account_id for r in candidates], [self.enabled_account.id])

    def test_movie_client_preference_cannot_select_disabled_provider(self):
        self._assert_only_enabled_candidate('movie', self.movie, 'movie-b')

    def test_episode_client_preference_cannot_select_disabled_provider(self):
        self._assert_only_enabled_candidate('episode', self.episode, 'episode-b')

    def _assert_disabled_provider_is_not_failover(self, content_type, content):
        profile = MagicMock(id=1, max_streams=1)
        with patch(
            'apps.proxy.vod_proxy.views._get_m3u_profile', return_value=(profile, 0)
        ), patch(
            'apps.proxy.vod_proxy.views._build_vod_stream_url', return_value='http://a.invalid/test.mkv'
        ):
            selected = _select_vod_stream(
                content_type, content.uuid, enforce_xc_category=True,
            )
        self.assertEqual(selected['m3u_account'].id, self.enabled_account.id)

    def test_movie_failover_candidates_exclude_disabled_provider(self):
        self._assert_disabled_provider_is_not_failover('movie', self.movie)

    def test_episode_failover_candidates_exclude_disabled_provider(self):
        self._assert_disabled_provider_is_not_failover('episode', self.episode)

    def _assert_disabled_provider_is_never_fallback(self, content_type, content):
        with patch(
            'apps.proxy.vod_proxy.views._get_m3u_profile', return_value=None,
        ) as profile_mock:
            selected = _select_vod_stream(
                content_type, content.uuid, enforce_xc_category=True,
            )
        self.assertIsNone(selected)
        self.assertEqual(profile_mock.call_count, 1)
        self.assertEqual(profile_mock.call_args.args[0].id, self.enabled_account.id)

    def test_movie_disabled_provider_is_never_a_fallback(self):
        self._assert_disabled_provider_is_never_fallback('movie', self.movie)

    def test_episode_disabled_provider_is_never_a_fallback(self):
        self._assert_disabled_provider_is_never_fallback('episode', self.episode)