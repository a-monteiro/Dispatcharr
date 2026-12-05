"""Configuration, not names, controls the entire XC VOD boundary."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.http import Http404, HttpResponse
from django.test import RequestFactory
from django.utils import timezone

from apps.proxy.vod_proxy.tests.test_xc_category_failover import XCCategoryFailoverTests
from apps.output import views
from apps.proxy.vod_proxy.views import stream_xc_movie, stream_xc_episode, _get_content_and_relation
from apps.vod.models import M3UVODCategoryRelation, M3UEpisodeRelation, Series


class XCCategoryBoundaryTests(XCCategoryFailoverTests):
    def setUp(self):
        Series.objects.create(name='Series ID spacer')
        super().setUp()
        self.movie_b.container_extension = 'mp4'
        self.movie_b.save()
        self.user = get_user_model().objects.create_user(username='category-test', user_level=10)
        self.request = RequestFactory().get('/player_api.php')
        self.movie_a.last_advanced_refresh = timezone.now()
        self.movie_a.custom_properties = {'detailed_fetched': True}
        self.movie_a.save()
        for relation in (self.series_a, self.series_b):
            relation.last_episode_refresh = timezone.now()
            relation.custom_properties = {'episodes_fetched': True, 'detailed_fetched': True}
            relation.save()

    def _disable_all(self):
        M3UVODCategoryRelation.objects.all().delete()

    def test_lists_select_enabled_lower_priority_source(self):
        movies = views.xc_get_vod_streams(self.request, self.user)
        shows = views.xc_get_series(self.request, self.user)
        self.assertEqual([row['stream_id'] for row in movies], [self.movie.id])
        self.assertEqual(movies[0]['container_extension'], 'mkv')
        self.assertEqual([row['series_id'] for row in shows], [self.series.id])

    def test_no_config_fails_closed_for_all_discovery(self):
        self._disable_all()
        self.assertEqual(views.xc_get_vod_categories(self.user), [])
        self.assertEqual(views.xc_get_series_categories(self.user), [])
        for category in (None, str(self.movie_category.id)):
            self.assertEqual(views.xc_get_vod_streams(self.request, self.user, category), [])
        for category in (None, str(self.series_category.id)):
            self.assertEqual(views.xc_get_series(self.request, self.user, category), [])

    def test_null_categories_are_denied_even_with_account_configuration(self):
        self.movie_a.category = None
        self.movie_a.save()
        self.series_a.category = None
        self.series_a.save()
        self.assertEqual(views.xc_get_vod_streams(self.request, self.user), [])
        self.assertEqual(views.xc_get_series(self.request, self.user), [])

    def test_other_account_enablement_without_relations_cannot_expose_content(self):
        self.movie_a.delete()
        self.series_a.delete()
        self.assertEqual(views.xc_get_vod_categories(self.user), [])
        self.assertEqual(views.xc_get_series_categories(self.user), [])
        self.assertEqual(views.xc_get_vod_streams(self.request, self.user), [])
        self.assertEqual(views.xc_get_series(self.request, self.user), [])

    def test_metadata_uses_enabled_source(self):
        with patch('apps.vod.tasks.refresh_movie_advanced_data') as refresh:
            info = views.xc_get_vod_info(self.request, self.user, str(self.movie.id))
        refresh.assert_not_called()
        self.assertEqual(info['info']['name'], 'Shared Movie')
        info = views.xc_get_series_info(self.request, self.user, str(self.series.id))
        self.assertEqual(info['episodes'][1][0]['id'], self.episode.id)

    def test_metadata_without_config_is_404(self):
        self._disable_all()
        with patch('apps.vod.tasks.refresh_movie_advanced_data'), self.assertRaises(Http404):
            views.xc_get_vod_info(self.request, self.user, str(self.movie.id))
        with self.assertRaises(Http404):
            views.xc_get_series_info(self.request, self.user, str(self.series.id))

    def test_disabled_episode_metadata_is_not_exposed(self):
        self.episode_b.container_extension = 'disabled'
        self.episode_b.save()
        self.episode_a.container_extension = 'enabled'
        self.episode_a.save()
        info = views.xc_get_series_info(self.request, self.user, str(self.series.id))
        self.assertEqual(info['episodes'][1][0]['container_extension'], 'enabled')
        self.episode_a.delete()
        info = views.xc_get_series_info(self.request, self.user, str(self.series.id))
        self.assertEqual(info['episodes'], {})

    def test_cross_account_episode_link_is_not_eligible(self):
        self.episode_a.series_relation = self.series_b
        self.episode_a.save()
        _, selected, candidates = _get_content_and_relation('episode', self.episode.uuid, enforce_xc_category=True)
        self.assertIsNone(selected)
        self.assertEqual(candidates, [])

    def test_non_xc_retains_unconfigured_provider_selection(self):
        self._disable_all()
        for kind, content in [('movie', self.movie), ('episode', self.episode)]:
            _, selected, candidates = _get_content_and_relation(kind, content.uuid)
            self.assertEqual(selected.m3u_account_id, self.disabled_account.id)
            self.assertEqual(len(candidates), 2)

    def test_routes_keep_upstream_auth_and_enable_policy(self):
        for route, content in [(stream_xc_movie, self.movie), (stream_xc_episode, self.episode)]:
            request = RequestFactory().get('/movie/category-test/test/1.mkv')
            with patch('apps.proxy.vod_proxy.views.authorize_xc_client', return_value=(self.user, None)) as auth, patch('apps.proxy.vod_proxy.views.stream_vod', return_value=HttpResponse('ok')) as stream:
                response = route(request, 'category-test', 'test', str(content.id), 'mkv')
            self.assertEqual(response.status_code, 200)
            auth.assert_called_once()
            self.assertEqual(auth.call_args.args[3], 'XC_API')
            self.assertFalse(stream.call_args.kwargs['check_network'])
            self.assertTrue(stream.call_args.kwargs['enforce_xc_category'])

    def test_unconfigured_routes_are_404_before_proxy(self):
        self._disable_all()
        for route, content in [(stream_xc_movie, self.movie), (stream_xc_episode, self.episode)]:
            with patch('apps.proxy.vod_proxy.views.authorize_xc_client', return_value=(self.user, None)), patch('apps.proxy.vod_proxy.views.stream_vod', return_value=HttpResponse('unexpected')) as stream:
                response = route(self.request, 'category-test', 'test', str(content.id), 'mkv')
            self.assertEqual(response.status_code, 404)
            stream.assert_not_called()
