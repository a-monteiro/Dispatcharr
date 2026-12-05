"""Recording XC contracts adapted from pinned v0.30 implementation/tests."""
import os
import tempfile
from datetime import timedelta
from unittest.mock import patch
from django.http import Http404
from django.test import TransactionTestCase, RequestFactory
from django.utils import timezone
from rest_framework.test import APIClient
from apps.accounts.models import User
from apps.channels.models import Channel, Recording, ChannelProfile, ChannelProfileMembership
from apps.m3u.models import M3UAccount
from apps.vod.models import Movie, VODCategory, M3UMovieRelation, M3UVODCategoryRelation
from apps.output.views import xc_get_vod_categories, xc_get_vod_streams, xc_get_vod_info

CATEGORY = '999999999'
BASE = 900_000_000

class RecordingVodTests(TransactionTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.client = APIClient()
        os.makedirs('/data/recordings', exist_ok=True)
        self.storage = tempfile.TemporaryDirectory(dir='/data/recordings')
        self.addCleanup(self.storage.cleanup)
        self.user = User.objects.create_user(username='viewer', password='pass', user_level=1,
            custom_properties={'xc_password': 'xcpass', 'dvr_access': 'view'})
        self.channel = Channel.objects.create(channel_number=900, name='Source', user_level=1)
        self.account = M3UAccount.objects.create(name='Synthetic', server_url='http://example.test', is_active=True)
        self.category = VODCategory.objects.create(name='Action', category_type='movie')
        self.movie = Movie.objects.create(name='Existing movie')
        M3UMovieRelation.objects.create(m3u_account=self.account, movie=self.movie, category=self.category,
            stream_id='synthetic', last_advanced_refresh=timezone.now(), custom_properties={'detailed_fetched': True})
        M3UVODCategoryRelation.objects.create(m3u_account=self.account, category=self.category, enabled=True)
        self.path = os.path.join(self.storage.name, 'race.mkv')
        with open(self.path, 'wb') as handle:
            handle.write(b'recording data')
        now = timezone.now()
        self.recording = Recording.objects.create(channel=self.channel, start_time=now, end_time=now,
            custom_properties={'status': 'completed', 'file_path': self.path, 'file_name': 'race.mkv',
                'title': 'Hungarian Grand Prix', 'description': 'Race recording'})
        self.sid = str(BASE + self.recording.id)

    def rows(self, category=None):
        return xc_get_vod_streams(self.factory.get('/'), self.user, category)

    def info(self, sid=None):
        return xc_get_vod_info(self.factory.get('/'), self.user, sid or self.sid)

    def playback(self, value=None, password='xcpass', allowed=True):
        with patch('apps.accounts.xc_auth.network_access_allowed', return_value=allowed):
            return self.client.get(f'/movie/viewer/{password}/{self.sid}.mkv',
                **({'HTTP_RANGE': value} if value else {}))

    def test_discovery_multiple_and_ordinary_vod(self):
        second = Recording.objects.create(channel=self.channel, start_time=self.recording.start_time,
            end_time=self.recording.end_time + timedelta(seconds=1), custom_properties=self.recording.custom_properties)
        expected = [str(BASE + second.id), self.sid]
        self.assertEqual(xc_get_vod_categories(self.user)[0],
            {'category_id': CATEGORY, 'category_name': 'Recordings', 'parent_id': 0})
        self.assertEqual([r['stream_id'] for r in self.rows(CATEGORY)], expected)
        self.assertEqual([r['stream_id'] for r in self.rows()], [self.movie.id] + expected)
        self.assertEqual([r['num'] for r in self.rows()], [1, 2, 3])
        self.assertEqual([r['stream_id'] for r in self.rows(str(self.category.id))], [self.movie.id])

    def test_title_and_plot_fall_back_to_programme_guide(self):
        cp = {k: v for k, v in self.recording.custom_properties.items() if k not in ('title', 'description')}
        cp['program'] = {'title': 'MotoGP: Aragon Grand Prix', 'sub_title': 'Race', 'description': 'Guide plot'}
        self.recording.custom_properties = cp
        self.recording.save(update_fields=['custom_properties'])
        row, info = self.rows(CATEGORY)[0], self.info()
        self.assertEqual(row['name'], 'MotoGP: Aragon Grand Prix — Race')
        self.assertEqual(row['plot'], 'Guide plot')
        self.assertEqual(info['info']['name'], 'MotoGP: Aragon Grand Prix — Race')
        cp['program'] = {'title': 'Aragon — Race', 'sub_title': 'race'}
        self.recording.custom_properties = cp
        self.recording.save(update_fields=['custom_properties'])
        self.assertEqual(self.rows(CATEGORY)[0]['name'], 'Aragon — Race')
        cp['program'] = {'title': '  '}
        self.recording.custom_properties = cp
        self.recording.save(update_fields=['custom_properties'])
        self.assertEqual(self.rows(CATEGORY)[0]['name'], 'Source')

    def test_metadata(self):
        row, info = self.rows(CATEGORY)[0], self.info()
        for key, value in {'name': 'Hungarian Grand Prix', 'plot': 'Race recording',
            'year': self.recording.end_time.year, 'release_date': self.recording.end_time.date().isoformat(),
            'container_extension': 'mkv', 'category_id': CATEGORY}.items():
            self.assertEqual(row[key], value)
        self.assertEqual(info['movie_data']['stream_id'], self.sid)
        self.assertEqual(info['movie_data']['category_ids'], [CATEGORY])
        self.assertEqual(info['info']['plot'], row['plot'])
        self.assertNotIn(self.path, str((row, info)))
        self.assertEqual(self.info(str(self.movie.id))['movie_data']['stream_id'], self.movie.id)

    def assert_denied(self):
        self.assertEqual(self.rows(CATEGORY), [])
        self.assertNotIn(self.sid, [str(r['stream_id']) for r in self.rows()])
        with self.assertRaises(Http404):
            self.info()
        self.assertIn(self.playback().status_code, (403, 404))

    def test_permissions(self):
        for props, level in [({'vod_movies_enabled': False, 'dvr_access': 'view'}, 1),
            ({'dvr_access': 'none'}, 1), ({'dvr_access': 'view'}, 0)]:
            self.user.custom_properties = dict(props, xc_password='xcpass')
            self.user.user_level = level
            self.user.save()
            self.assert_denied()
        self.user.user_level = 1
        self.user.save()
        profile = ChannelProfile.objects.create(name='Limited')
        ChannelProfileMembership.objects.filter(channel_profile=profile).delete()
        self.user.channel_profiles.add(profile)
        self.assert_denied()
        ChannelProfileMembership.objects.create(channel_profile=profile, channel=self.channel, enabled=True)
        self.assertEqual(len(self.rows(CATEGORY)), 1)
        self.channel.hidden_from_output = True
        self.channel.save()
        self.assert_denied()
        self.channel.hidden_from_output = False
        self.channel.is_adult = True
        self.channel.save()
        self.user.custom_properties['hide_adult_content'] = True
        self.user.save()
        self.assert_denied()

    def test_file_eligibility(self):
        empty = os.path.join(self.storage.name, 'empty.mkv')
        open(empty, 'wb').close()
        with tempfile.TemporaryDirectory(dir='/data') as outside_dir:
            outside = os.path.join(outside_dir, 'outside.mkv')
            with open(outside, 'wb') as handle:
                handle.write(b'outside')
            link = os.path.join(self.storage.name, 'link.mkv')
            os.symlink(outside, link)
            for status, path in [('recording', self.path), ('completed', empty),
                ('completed', self.path + '.missing'), ('completed', self.storage.name),
                ('completed', outside), ('completed', link)]:
                with self.subTest(status=status, path=path):
                    self.recording.custom_properties.update(status=status, file_path=path)
                    self.recording.save()
                    self.assert_denied()

    def test_playback_ranges(self):
        for value, status, body, cr in [(None, 200, b'recording data', None),
            ('bytes=0-3', 206, b'reco', 'bytes 0-3/14'), ('bytes=-4', 206, b'data', 'bytes 10-13/14'),
            ('bytes=10-', 206, b'data', 'bytes 10-13/14')]:
            response = self.playback(value)
            self.assertEqual(response.status_code, status)
            self.assertEqual(response['Content-Length'], str(len(body)))
            self.assertEqual(response['Accept-Ranges'], 'bytes')
            if cr:
                self.assertEqual(response['Content-Range'], cr)
            self.assertEqual(b''.join(response.streaming_content), body)
            response.close()
        for value in ['bytes=14-', 'bytes=4-3', 'bytes=abc-def', 'bytes=0-1,3-4', 'bytes=-0']:
            response = self.playback(value)
            self.assertEqual(response.status_code, 416)
            self.assertEqual(response['Content-Range'], 'bytes */14')
        self.assertEqual(self.playback(password='wrong').status_code, 401)
        self.assertEqual(self.playback(allowed=False).status_code, 403)

    def test_namespace_collisions(self):
        for sid in [str(BASE), CATEGORY, str(int(CATEGORY) + 1), '0' + self.sid,
            '+' + self.sid, self.sid + '.0', 'recording-1']:
            with self.subTest(sid=sid), self.assertRaises(Http404):
                self.info(sid)
        collision = Movie.objects.create(id=int(self.sid), name='Colliding movie')
        M3UMovieRelation.objects.create(m3u_account=self.account, movie=collision, category=self.category,
            stream_id='collision', last_advanced_refresh=timezone.now(), custom_properties={'detailed_fetched': True})
        self.assertEqual(self.rows(CATEGORY), [])
        self.assertEqual(self.info()['movie_data']['name'], 'Colliding movie')
        category = VODCategory.objects.create(id=int(CATEGORY), name='Provider Recordings', category_type='movie')
        M3UMovieRelation.objects.filter(movie=collision).update(category=category)
        M3UVODCategoryRelation.objects.create(m3u_account=self.account, category=category, enabled=True)
        self.assertEqual([r['stream_id'] for r in self.rows(CATEGORY)], [collision.id])
        self.assertEqual([r['category_name'] for r in xc_get_vod_categories(self.user)
            if r['category_id'] == CATEGORY], ['Provider Recordings'])

    def test_disappearance(self):
        with patch('apps.output.views._xc_recording_file', side_effect=[self.path, None]):
            self.assertEqual(self.rows(CATEGORY), [])
        with patch('apps.output.views._xc_recording_file', side_effect=[self.path, None]):
            self.assertEqual([r['stream_id'] for r in self.rows()], [self.movie.id])
        with patch('apps.output.views._xc_recording_file', side_effect=[self.path, None]), self.assertRaises(Http404):
            self.info()
        with patch('os.open', side_effect=FileNotFoundError):
            self.assertEqual(self.playback().status_code, 404)