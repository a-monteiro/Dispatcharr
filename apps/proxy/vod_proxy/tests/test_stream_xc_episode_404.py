"""stream_xc_episode returns 404 when no M3U episode relation exists."""

from unittest.mock import MagicMock, patch

from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase

from apps.accounts.models import User
from apps.m3u.models import M3UAccount
from apps.vod.models import (
    Episode,
    M3UEpisodeRelation,
    M3USeriesRelation,
    M3UVODCategoryRelation,
    Series,
    VODCategory,
)


class TestStreamXcEpisodeMissingRelation(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _call(self, stream_id='missing-id'):
        from apps.proxy.vod_proxy.views import stream_xc_episode

        request = self.factory.get(f'/series/testuser/testpass/{stream_id}.mp4')
        return stream_xc_episode(request, 'testuser', 'testpass', stream_id, 'mp4')

    def _mock_user(self):
        user = MagicMock()
        user.custom_properties = {'xc_password': 'testpass'}
        return user

    def test_missing_relation_returns_clean_404_not_500(self):
        with patch('apps.proxy.vod_proxy.views.network_access_allowed', return_value=True), \
             patch('apps.proxy.vod_proxy.views.get_object_or_404', return_value=self._mock_user()), \
             patch('apps.output.views._xc_filter_enabled_vod_categories', side_effect=lambda queryset, **_: queryset), \
             patch('apps.vod.models.M3UEpisodeRelation') as RelMock:
            RelMock.objects.select_related.return_value.filter.return_value \
                .order_by.return_value.first.return_value = None

            response = self._call(stream_id='stale-id')

            self.assertEqual(response.status_code, 404)

    def test_valid_relation_still_streams(self):
        episode = MagicMock(uuid='real-uuid')
        relation = MagicMock(episode=episode)

        with patch('apps.proxy.vod_proxy.views.network_access_allowed', return_value=True), \
             patch('apps.proxy.vod_proxy.views.get_object_or_404', return_value=self._mock_user()), \
             patch('apps.output.views._xc_filter_enabled_vod_categories', side_effect=lambda queryset, **_: queryset), \
             patch('apps.vod.models.M3UEpisodeRelation') as RelMock, \
             patch('apps.proxy.vod_proxy.views.stream_vod', return_value=HttpResponse('STREAMED')) as stream_vod_mock:
            RelMock.objects.select_related.return_value.filter.return_value \
                .order_by.return_value.first.return_value = relation

            result = self._call(stream_id='real-id')

            stream_vod_mock.assert_called_once()
            self.assertEqual(stream_vod_mock.call_args[0][2], 'real-uuid')
            self.assertIs(stream_vod_mock.call_args.kwargs['enforce_xc_category'], True)
            self.assertEqual(result.content, b'STREAMED')


class TestStreamXcEpisodeCategoryAccess(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='episode-viewer',
            password='unused',
            custom_properties={'xc_password': 'xcpass'},
        )
        self.account = M3UAccount.objects.create(
            name='Episode provider',
            server_url='http://provider.invalid',
            username='provider-user',
            password='provider-pass',
            account_type=M3UAccount.Types.XC,
            is_active=True,
            priority=1,
        )
        self.other_account = M3UAccount.objects.create(
            name='Other provider',
            server_url='http://other.invalid',
            username='other-user',
            password='other-pass',
            account_type=M3UAccount.Types.XC,
            is_active=True,
            priority=10,
        )
        self.category = VODCategory.objects.create(
            name='Allowed series', category_type='series'
        )
        self.series = Series.objects.create(name='Direct URL Show')
        self.series_relation = M3USeriesRelation.objects.create(
            m3u_account=self.account,
            series=self.series,
            category=self.category,
            external_series_id='series-1',
        )
        self.episode = Episode.objects.create(
            series=self.series,
            name='Pilot',
            season_number=1,
            episode_number=1,
        )
        self.episode_relation = M3UEpisodeRelation.objects.create(
            m3u_account=self.account,
            episode=self.episode,
            series_relation=self.series_relation,
            stream_id='episode-1',
            container_extension='mkv',
        )
        M3UVODCategoryRelation.objects.create(
            m3u_account=self.other_account,
            category=self.category,
            enabled=True,
        )

    def _get_direct_episode(self):
        return self.client.get(
            f'/series/{self.user.username}/xcpass/{self.episode.id}.mkv'
        )

    @patch(
        'apps.proxy.vod_proxy.views.stream_vod',
        return_value=HttpResponse('STREAMED'),
    )
    @patch('apps.proxy.vod_proxy.views.network_access_allowed', return_value=True)
    def test_disabled_same_account_category_denies_guessed_episode_url(
        self, _network_ok, stream_vod_mock
    ):
        M3UVODCategoryRelation.objects.create(
            m3u_account=self.account,
            category=self.category,
            enabled=False,
        )

        response = self._get_direct_episode()

        self.assertEqual(response.status_code, 404)
        stream_vod_mock.assert_not_called()

    @patch(
        'apps.proxy.vod_proxy.views.stream_vod',
        return_value=HttpResponse('STREAMED'),
    )
    @patch('apps.proxy.vod_proxy.views.network_access_allowed', return_value=True)
    def test_unconfigured_same_account_category_denies_guessed_episode_url(
        self, _network_ok, stream_vod_mock
    ):
        response = self._get_direct_episode()

        self.assertEqual(response.status_code, 404)
        stream_vod_mock.assert_not_called()

    @patch(
        'apps.proxy.vod_proxy.views.stream_vod',
        return_value=HttpResponse('STREAMED'),
    )
    @patch('apps.proxy.vod_proxy.views.network_access_allowed', return_value=True)
    def test_enabled_same_account_category_allows_direct_episode(
        self, _network_ok, stream_vod_mock
    ):
        M3UVODCategoryRelation.objects.create(
            m3u_account=self.account,
            category=self.category,
            enabled=True,
        )

        response = self._get_direct_episode()

        self.assertEqual(response.status_code, 200)
        stream_vod_mock.assert_called_once()
        self.assertEqual(stream_vod_mock.call_args.args[1:3], ('episode', self.episode.uuid))
