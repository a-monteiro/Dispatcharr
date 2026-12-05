"""XC catch-up served from local DVR recordings (custom)."""

import io
import os
import shutil
import tempfile
from datetime import timedelta
from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.core.cache import cache
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.channels.models import Channel, ChannelGroup, Recording
from apps.output.views import xc_get_epg, xc_get_live_streams
from apps.timeshift import local_recordings as lr
from apps.timeshift import views as ts_views


def _ts_bytes(tag, packets=4):
    """Fake TS payload: 188-byte packets carrying an identifying tag."""
    body = tag.encode().ljust(187, b"\x00")
    return (b"\x47" + body) * packets


def _playlist(entries):
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:5",
             "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:EVENT"]
    for name, duration in entries:
        lines += [f"#EXTINF:{duration:.6f},", name]
    return "\n".join(lines) + "\n"


def _write_hls(hls_dir, entries):
    os.makedirs(hls_dir, exist_ok=True)
    for name, _duration in entries:
        path = os.path.join(hls_dir, name)
        if not os.path.exists(path):
            with open(path, "wb") as handle:
                handle.write(_ts_bytes(name))
    with open(os.path.join(hls_dir, "index.m3u8"), "w") as handle:
        handle.write(_playlist(entries))


class _RootMixin:
    def make_root(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="dvr-root-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        patcher = patch("apps.channels.recording_paths.RECORDINGS_ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)


class PlaylistAndSegmentSelectionTests(_RootMixin, SimpleTestCase):
    def test_extinf_durations_drive_offset_to_segment(self):
        segments = lr.parse_hls_playlist(_playlist([
            ("seg_00000.ts", 4.0), ("seg_00001.ts", 3.5), ("seg_00002.ts", 6.25),
            ("seg_00003.ts", 4.0),
        ]))
        self.assertEqual([d for _n, d in segments], [4.0, 3.5, 6.25, 4.0])
        self.assertEqual(lr.select_start_segment(segments, 0), (0, 0.0))
        self.assertEqual(lr.select_start_segment(segments, 3.99), (0, 0.0))
        self.assertEqual(lr.select_start_segment(segments, 7.4), (1, 4.0))
        # 4 + 3.5 = 7.5; a fixed 4 s assumption would pick index 1 here.
        self.assertEqual(lr.select_start_segment(segments, 7.6), (2, 7.5))
        self.assertEqual(lr.select_start_segment(segments, 13.8), (3, 13.75))
        # Past the end (in progress): live edge = last segment.
        self.assertEqual(lr.select_start_segment(segments, 999), (3, 13.75))
        self.assertEqual(lr.select_start_segment([], 5), (None, 0.0))

    def test_playlist_uris_outside_dir_are_dropped(self):
        text = "\n".join([
            "#EXTM3U", "#EXTINF:4.0,", "../escape.ts", "#EXTINF:4.0,", "/etc/seg_00001.ts",
            "#EXTINF:4.0,", "sub/seg_00002.ts", "#EXTINF:4.0,", "seg_00003.ts",
            "#EXT-X-DISCONTINUITY", "#EXTINF:2.0,", "seg_00004.ts",
        ])
        self.assertEqual(lr.parse_hls_playlist(text), [("seg_00003.ts", 4.0), ("seg_00004.ts", 2.0)])

    def test_hls_reader_starts_at_offset_segment(self):
        self.make_root()
        hls = os.path.join(self.root, ".dvr_1_hls")
        _write_hls(hls, [("seg_00000.ts", 4.0), ("seg_00001.ts", 3.5), ("seg_00002.ts", 4.0)])
        out = b"".join(lr.iter_hls_recording(hls, 7.6, idle_after_finish=0))
        self.assertEqual(out, _ts_bytes("seg_00002.ts"))

    def test_hls_reader_honours_duration_budget(self):
        self.make_root()
        hls = os.path.join(self.root, ".dvr_1_hls")
        _write_hls(hls, [(f"seg_{i:05d}.ts", 4.0) for i in range(6)])
        out = b"".join(lr.iter_hls_recording(hls, 0, max_media_seconds=8, idle_after_finish=0))
        self.assertEqual(out, _ts_bytes("seg_00000.ts") + _ts_bytes("seg_00001.ts"))

    def test_follow_tail_picks_up_segment_added_while_streaming(self):
        self.make_root()
        hls = os.path.join(self.root, ".dvr_1_hls")
        entries = [("seg_00000.ts", 4.0), ("seg_00001.ts", 4.0)]
        _write_hls(hls, entries)
        clock = {"t": 0.0}
        state = {"sleeps": 0}

        def fake_sleep(seconds):
            state["sleeps"] += 1
            clock["t"] += seconds
            if state["sleeps"] == 2:  # ffmpeg closes a new segment
                _write_hls(hls, entries + [("seg_00002.ts", 4.0)])

        finished = {"value": False}
        out = []
        for chunk in lr.iter_hls_recording(
            hls, 4.5, is_finished=lambda: finished["value"],
            idle_while_recording=60, idle_after_finish=3,
            sleep=fake_sleep, clock=lambda: clock["t"],
        ):
            out.append(chunk)
            if b"seg_00002" in chunk:
                finished["value"] = True  # capture stops after this segment
        self.assertEqual(b"".join(out), _ts_bytes("seg_00001.ts") + _ts_bytes("seg_00002.ts"))
        self.assertGreaterEqual(state["sleeps"], 3)

    def test_hls_dir_removed_mid_stream_ends_cleanly(self):
        self.make_root()
        hls = os.path.join(self.root, ".dvr_1_hls")
        _write_hls(hls, [("seg_00000.ts", 4.0), ("seg_00001.ts", 4.0)])
        gen = lr.iter_hls_recording(hls, 0, is_finished=lambda: False,
                                    sleep=lambda s: None, clock=lambda: 0.0)
        first = next(gen)
        shutil.rmtree(hls)  # remux finished, working set removed
        self.assertEqual(first, _ts_bytes("seg_00000.ts"))
        self.assertEqual(list(gen), [])

    def test_symlinked_segment_is_not_followed(self):
        self.make_root()
        hls = os.path.join(self.root, ".dvr_1_hls")
        _write_hls(hls, [("seg_00000.ts", 4.0)])
        outside = tempfile.NamedTemporaryFile(delete=False)
        outside.write(b"SECRET")
        outside.close()
        self.addCleanup(os.unlink, outside.name)
        os.unlink(os.path.join(hls, "seg_00000.ts"))
        os.symlink(outside.name, os.path.join(hls, "seg_00000.ts"))
        self.assertEqual(b"".join(lr.iter_hls_recording(hls, 0, idle_after_finish=0)), b"")

    def test_ffmpeg_args_copy_mpegts_from_offset(self):
        args = lr.build_ffmpeg_args("/data/recordings/race.mkv", 754.5, 3900)
        self.assertEqual(args, [
            "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
            "-ss", "754.500", "-i", "/data/recordings/race.mkv", "-t", "3900.000",
            "-map", "0:v?", "-map", "0:a?", "-c", "copy", "-f", "mpegts", "pipe:1",
        ])
        self.assertNotIn("-t", lr.build_ffmpeg_args("/x", 0))

    def test_ffmpeg_killed_when_client_disconnects(self):
        proc = MagicMock()
        proc.stdout = io.BytesIO(b"x" * (lr.CHUNK_SIZE * 3))
        proc.poll.return_value = None
        gen = lr.iter_ffmpeg_output(["ffmpeg"], popen=MagicMock(return_value=proc))
        next(gen)
        gen.close()
        proc.kill.assert_called_once()


class LocalCatchupViewTests(_RootMixin, TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.make_root()
        self.client = APIClient()
        self.user = User.objects.create_user(
            username=f"tv-{uuid4().hex[:6]}", password="pass", user_level=1,
            custom_properties={"xc_password": "xcpass", "dvr_access": "view"},
        )
        self.group = ChannelGroup.objects.create(name=f"G {uuid4().hex[:6]}")
        self.channel = Channel.objects.create(
            name="DAZN 5", channel_number=1045, channel_group=self.group, user_level=0,
        )
        self.other = Channel.objects.create(
            name="No recordings", channel_number=1046, channel_group=self.group, user_level=0,
        )
        now = timezone.now().replace(microsecond=0)
        self.now = now
        # In-progress recording that started 30 minutes ago.
        self.hls = os.path.join(self.root, "DAZN", ".dvr_77_hls")
        _write_hls(self.hls, [(f"seg_{i:05d}.ts", 4.0) for i in range(5)])
        self.live = Recording.objects.create(
            channel=self.channel, start_time=now - timedelta(minutes=30),
            end_time=now + timedelta(minutes=90),
            custom_properties={"status": "recording", "_hls_dir": self.hls,
                               "file_path": os.path.join(self.root, "DAZN", "race.mkv")},
        )
        net = patch("apps.accounts.xc_auth.network_access_allowed", return_value=True)
        net.start()
        self.addCleanup(net.stop)
        # Views release DB connections before streaming; keep the test's
        # transaction connection open (same approach as upstream tests).
        for target in ("apps.timeshift.views.close_old_connections",
                       "django.db.close_old_connections"):
            closer = patch(target)
            closer.start()
            self.addCleanup(closer.stop)
        # Never touch provider machinery on the local path.
        self.reserve = patch.object(ts_views, "reserve_profile_slot",
                                    side_effect=AssertionError("provider slot reserved"))
        self.reserve.start()
        self.addCleanup(self.reserve.stop)

    def _ts(self, dt):
        return dt.strftime("%Y-%m-%d:%H-%M")

    def get(self, start, channel=None, duration=60, password="xcpass", user=None):
        user = user or self.user
        channel = channel or self.channel
        return self.client.get(
            f"/timeshift/{user.username}/{password}/{duration}/{start}/{channel.id}.ts"
        )

    def body(self, response):
        return b"".join(response.streaming_content)

    def test_in_progress_recording_served_from_offset_segment(self):
        # Start + 9 s → third 4 s segment (index 2); finish quickly after tail.
        Recording.objects.filter(pk=self.live.pk).update(
            custom_properties={**self.live.custom_properties, "status": "recording"},
        )
        start = self.live.start_time + timedelta(seconds=9)
        with patch.object(lr, "IDLE_AFTER_FINISH_SECONDS", 0), \
                patch.object(lr, "_make_status_probe", return_value=lambda: True), \
                patch.object(ts_views, "get_channel_catchup_streams") as provider_streams:
            response = self.client.get(
                f"/streaming/timeshift.php?username={self.user.username}&password=xcpass"
                f"&stream={self.channel.id}&start={int(start.timestamp())}"
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "video/mp2t")
            self.assertEqual(response["X-Dispatcharr-Catchup-Source"], "local-recording")
            data = self.body(response)
        provider_streams.assert_not_called()
        self.assertEqual(data, b"".join(_ts_bytes(f"seg_{i:05d}.ts") for i in (2, 3, 4)))

    def test_local_path_never_touches_provider_machinery(self):
        # Even when the channel also has a provider archive, local wins.
        Channel.objects.filter(pk=self.channel.pk).update(is_catchup=True, catchup_days=7)
        with patch.object(lr, "IDLE_AFTER_FINISH_SECONDS", 0), \
                patch.object(lr, "_make_status_probe", return_value=lambda: True), \
                patch.object(ts_views, "reserve_profile_slot") as reserve, \
                patch.object(ts_views, "pool_has_capacity_for_profile") as capacity, \
                patch.object(ts_views, "get_channel_catchup_streams",
                             return_value=[MagicMock()]) as provider_streams, \
                patch.object(ts_views, "_find_matching_pool_session") as pool, \
                patch.object(ts_views, "_stream_from_provider") as provider_stream, \
                patch.object(ts_views.requests, "get") as http_get, \
                patch("apps.proxy.live_proxy.services.channel_service."
                      "ChannelService.initialize_channel") as live:
            response = self.get(self._ts(self.live.start_time))
            self.assertEqual(response.status_code, 200)
            self.body(response)
        for mocked in (reserve, capacity, provider_streams, pool, provider_stream, http_get, live):
            mocked.assert_not_called()

    def test_requested_start_slightly_before_recording_clamps_to_zero(self):
        start = self.live.start_time - timedelta(minutes=1)
        with patch.object(lr, "IDLE_AFTER_FINISH_SECONDS", 0), \
                patch.object(lr, "_make_status_probe", return_value=lambda: True):
            response = self.get(self._ts(start))
            self.assertEqual(response.status_code, 200)
            self.assertTrue(self.body(response).startswith(_ts_bytes("seg_00000.ts")))

    def test_guide_programme_starting_before_recording_plays_from_start(self):
        # Televizo asked for 13:46 with a 141-minute programme; recording began 13:50.
        start = self.live.start_time - timedelta(minutes=4)
        with patch.object(lr, "IDLE_AFTER_FINISH_SECONDS", 0), \
                patch.object(lr, "_make_status_probe", return_value=lambda: True):
            response = self.get(self._ts(start), duration=141)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(self.body(response).startswith(_ts_bytes("seg_00000.ts")))

    def test_programme_ending_before_recording_falls_through(self):
        start = self.live.start_time - timedelta(minutes=50)
        with patch.object(ts_views, "get_channel_catchup_streams", return_value=[]):
            response = self.get(self._ts(start), duration=30)
        self.assertEqual(response.status_code, 400)

    def test_completed_recording_streams_ffmpeg_copy_from_offset(self):
        path = os.path.join(self.root, "DAZN", "done.mkv")
        with open(path, "wb") as handle:
            handle.write(b"matroska")
        done = Recording.objects.create(
            channel=self.channel, start_time=(self.now - timedelta(days=3)).replace(second=0),
            end_time=self.now - timedelta(days=3) + timedelta(hours=2),
            custom_properties={"status": "completed", "file_path": path},
        )
        proc = MagicMock()
        proc.stdout = io.BytesIO(_ts_bytes("mkv"))
        proc.poll.return_value = None
        with patch("apps.timeshift.local_recordings.subprocess.Popen", return_value=proc) as popen:
            response = self.get(self._ts(done.start_time + timedelta(minutes=10)), duration=45)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.body(response), _ts_bytes("mkv"))
        args = popen.call_args[0][0]
        self.assertEqual(args[args.index("-ss") + 1], "600.000")
        self.assertEqual(args[args.index("-i") + 1], os.path.realpath(path))
        self.assertEqual(args[args.index("-t") + 1], f"{(45 + 5) * 60:.3f}")
        self.assertEqual(args[-5:], ["-c", "copy", "-f", "mpegts", "pipe:1"])

    def test_outside_window_falls_through_to_upstream(self):
        later = self.live.end_time + timedelta(minutes=5)
        with patch.object(ts_views, "get_channel_catchup_streams", return_value=[]) as provider:
            response = self.get(self._ts(later))
        provider.assert_called_once()
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Timeshift not supported", response.content)

    def test_channel_without_recording_falls_through(self):
        response = self.get(self._ts(self.live.start_time), channel=self.other)
        self.assertEqual(response.status_code, 400)

    def test_user_without_dvr_view_falls_through(self):
        self.user.custom_properties = {**self.user.custom_properties, "dvr_access": "none"}
        self.user.save(update_fields=["custom_properties"])
        response = self.get(self._ts(self.live.start_time))
        self.assertEqual(response.status_code, 400)

    def test_streamer_user_does_not_get_local_recording(self):
        streamer = User.objects.create_user(
            username=f"st-{uuid4().hex[:6]}", password="pass", user_level=0,
            custom_properties={"xc_password": "xcpass"},
        )
        response = self.get(self._ts(self.live.start_time), user=streamer)
        self.assertEqual(response.status_code, 400)

    def test_inaccessible_channel_is_not_found(self):
        Channel.objects.filter(pk=self.channel.pk).update(user_level=10)
        response = self.get(self._ts(self.live.start_time))
        self.assertEqual(response.status_code, 404)

    def test_wrong_password_denied(self):
        response = self.get(self._ts(self.live.start_time), password="nope")
        self.assertIn(response.status_code, (401, 403))

    def test_catchup_disabled_for_user_denied(self):
        self.user.custom_properties = {**self.user.custom_properties, "catchup_enabled": False}
        self.user.save(update_fields=["custom_properties"])
        response = self.get(self._ts(self.live.start_time))
        self.assertEqual(response.status_code, 403)

    def test_hidden_channel_recording_not_served(self):
        Channel.objects.filter(pk=self.channel.pk).update(hidden_from_output=True)
        source = lr.find_local_recording(self.user, self.channel, self.live.start_time)
        self.assertIsNone(source)

    def test_path_escape_in_custom_properties_rejected(self):
        outside = os.path.realpath(tempfile.mkdtemp(prefix="outside-"))
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        _write_hls(outside, [("seg_00000.ts", 4.0)])
        for bad in (outside, os.path.join(self.root, "..", os.path.basename(outside)),
                    self.root, "relative/.dvr_hls"):
            Recording.objects.filter(pk=self.live.pk).update(
                custom_properties={"status": "recording", "_hls_dir": bad},
            )
            self.assertIsNone(
                lr.find_local_recording(self.user, self.channel, self.live.start_time), bad,
            )
        # Symlinked HLS dir inside the root is refused too.
        link = os.path.join(self.root, ".dvr_99_hls")
        os.symlink(outside, link)
        Recording.objects.filter(pk=self.live.pk).update(
            custom_properties={"status": "recording", "_hls_dir": link},
        )
        self.assertIsNone(lr.find_local_recording(self.user, self.channel, self.live.start_time))
        mkv_outside = os.path.join(outside, "x.mkv")
        with open(mkv_outside, "wb") as handle:
            handle.write(b"x")
        Recording.objects.filter(pk=self.live.pk).update(
            custom_properties={"status": "completed", "file_path": mkv_outside},
        )
        self.assertIsNone(lr.find_local_recording(self.user, self.channel, self.live.start_time))

    def test_tv_archive_advertised_only_for_channels_with_eligible_recordings(self):
        request = RequestFactory().get("/player_api.php")
        stale = Recording.objects.create(
            channel=self.other, start_time=self.now - timedelta(days=2) + timedelta(hours=1),
            end_time=self.now - timedelta(days=2) + timedelta(hours=2),
            custom_properties={"status": "completed",
                               "file_path": os.path.join(self.root, "missing.mkv")},
        )
        rows = {r["stream_id"]: r for r in xc_get_live_streams(request, self.user)}
        self.assertEqual(rows[self.channel.id]["tv_archive"], 1)
        self.assertEqual(rows[self.channel.id]["tv_archive_duration"], 1)
        # Recording whose file does not exist is not eligible.
        self.assertEqual(rows[self.other.id]["tv_archive"], 0)
        self.assertEqual(rows[self.other.id]["tv_archive_duration"], 0)

        # Days reach back to the oldest eligible recording, capped at 30.
        path = os.path.join(self.root, "old.mkv")
        with open(path, "wb") as handle:
            handle.write(b"x")
        stale.custom_properties = {"status": "completed", "file_path": path}
        stale.save(update_fields=["custom_properties"])
        Recording.objects.create(
            channel=self.channel, start_time=self.now - timedelta(days=40),
            end_time=self.now - timedelta(days=29, hours=23),
            custom_properties={"status": "completed", "file_path": path},
        )
        rows = {r["stream_id"]: r for r in xc_get_live_streams(request, self.user)}
        self.assertEqual(rows[self.other.id]["tv_archive_duration"], 2)
        self.assertEqual(rows[self.channel.id]["tv_archive_duration"], 30)

        # Users without DVR view, or with catch-up disabled, see nothing new.
        self.user.custom_properties = {**self.user.custom_properties, "dvr_access": "none"}
        rows = {r["stream_id"]: r for r in xc_get_live_streams(request, self.user)}
        self.assertEqual(rows[self.channel.id]["tv_archive"], 0)
        self.user.custom_properties = {"xc_password": "xcpass", "catchup_enabled": False}
        rows = {r["stream_id"]: r for r in xc_get_live_streams(request, self.user)}
        self.assertEqual(rows[self.other.id]["tv_archive"], 0)

    def test_epg_has_archive_for_programmes_inside_local_recording(self):
        from apps.epg.models import EPGData, EPGSource, ProgramData

        source = EPGSource.objects.create(name=f"src-{uuid4().hex[:6]}", source_type="xmltv")
        data = EPGData.objects.create(tvg_id="dazn5", name="DAZN 5", epg_source=source)
        Channel.objects.filter(pk=self.channel.pk).update(epg_data=data)
        race = ProgramData.objects.create(
            epg=data, tvg_id="dazn5", title="Race",
            start_time=self.live.start_time + timedelta(minutes=10),
            end_time=self.now + timedelta(minutes=60),
        )
        future = ProgramData.objects.create(
            epg=data, tvg_id="dazn5", title="Later",
            start_time=self.now + timedelta(minutes=60),
            end_time=self.now + timedelta(minutes=120),
        )
        self.assertEqual(lr.local_archive_windows(self.user, self.channel.id, now=self.now),
                         [(self.live.start_time, self.live.end_time)])
        self.assertEqual(lr.local_archive_windows(self.user, self.other.id, now=self.now), [])
        request = RequestFactory().get("/player_api.php", {"stream_id": str(self.channel.id)})
        rows = {r["id"]: r for r in xc_get_epg(request, self.user)["epg_listings"]}
        self.assertEqual(rows[str(race.id)]["has_archive"], 1)
        self.assertEqual(rows[str(future.id)]["has_archive"], 0)
        self.user.custom_properties = {**self.user.custom_properties, "dvr_access": "none"}
        rows = {r["id"]: r for r in xc_get_epg(request, self.user)["epg_listings"]}
        self.assertEqual(rows[str(race.id)]["has_archive"], 0)
