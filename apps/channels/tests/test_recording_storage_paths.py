"""Tests for server-owned DVR storage paths and API write protections."""
import os
import shutil
import tempfile
import uuid
from datetime import timedelta
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.channels.models import Channel, Recording
from apps.channels.serializers import RecordingSerializer


@override_settings(ALLOWED_HOSTS=["testserver"])
class RecordingStoragePathWriteTests(TestCase):
    def setUp(self):
        self.recordings_root = Path(tempfile.mkdtemp(prefix="dvr_storage_root_"))
        self.settings_override = override_settings(
            DISPATCHARR_RECORDINGS_ROOT=str(self.recordings_root)
        )
        self.settings_override.enable()
        User = get_user_model()
        self.admin, _ = User.objects.get_or_create(
            username="recording_storage_admin",
            defaults={"user_level": User.UserLevel.ADMIN},
        )
        self.admin.user_level = User.UserLevel.ADMIN
        self.admin.set_password("pass")
        self.admin.save()
        self.channel = Channel.objects.create(
            channel_number=77, name="Storage Path Channel"
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.admin)
        now = timezone.now()
        self.recording = Recording.objects.create(
            channel=self.channel,
            start_time=now + timedelta(minutes=5),
            end_time=now + timedelta(hours=1),
            custom_properties={
                "status": "scheduled",
                "file_path": str(self.recordings_root / "safe.mkv"),
                "_hls_dir": str(self.recordings_root / ".dvr_safe_hls"),
                "file_name": "safe.mkv",
                "program": {"title": "Keep Me"},
            },
        )

    def tearDown(self):
        self.settings_override.disable()
        shutil.rmtree(self.recordings_root, ignore_errors=True)

    def test_serializer_strips_server_owned_keys_on_create(self):
        now = timezone.now()
        serializer = RecordingSerializer(
            data={
                "channel": self.channel.id,
                "start_time": now + timedelta(minutes=10),
                "end_time": now + timedelta(hours=1),
                "custom_properties": {
                    "program": {"title": "New"},
                    "file_path": "/etc/passwd",
                    "_hls_dir": "/data/../app",
                    "file_name": "evil.mkv",
                },
            }
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        cleaned = serializer.validated_data["custom_properties"]
        self.assertEqual(cleaned.get("program", {}).get("title"), "New")
        self.assertNotIn("file_path", cleaned)
        self.assertNotIn("_hls_dir", cleaned)
        self.assertNotIn("file_name", cleaned)

    def test_partial_update_preserves_existing_storage_paths(self):
        serializer = RecordingSerializer(
            self.recording,
            data={
                "custom_properties": {
                    "program": {"title": "Updated"},
                    "file_path": "/etc/passwd",
                    "_hls_dir": "/data/../tmp/evil",
                }
            },
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        serializer.save()
        self.recording.refresh_from_db()
        props = self.recording.custom_properties or {}
        self.assertEqual(props.get("program", {}).get("title"), "Updated")
        self.assertEqual(props.get("file_path"), str(self.recordings_root / "safe.mkv"))
        self.assertEqual(
            props.get("_hls_dir"), str(self.recordings_root / ".dvr_safe_hls")
        )

    def test_custom_properties_only_patch_preserves_storage_paths_without_500(self):
        response = self.client.patch(
            f"/api/channels/recordings/{self.recording.id}/",
            {
                "custom_properties": {
                    "label": "Patched",
                    "file_path": "/etc/passwd",
                    "_hls_dir": "/tmp/evil-hls",
                    "file_name": "evil.mkv",
                }
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.recording.refresh_from_db()
        props = self.recording.custom_properties or {}
        self.assertEqual(props.get("label"), "Patched")
        self.assertEqual(
            props.get("file_path"), str(self.recordings_root / "safe.mkv")
        )
        self.assertEqual(
            props.get("_hls_dir"), str(self.recordings_root / ".dvr_safe_hls")
        )
        self.assertEqual(props.get("file_name"), "safe.mkv")

    def test_resolve_helper_rejects_traversal(self):
        from apps.channels.api_views import _resolve_recording_storage_path

        name = f"_resolve_{uuid.uuid4().hex}.mkv"
        target = self.recordings_root / name
        target.write_bytes(b"x")
        try:
            self.assertEqual(
                _resolve_recording_storage_path(str(target)),
                str(target.resolve()),
            )
            self.assertIsNone(
                _resolve_recording_storage_path("/data/../etc/passwd")
            )
            self.assertIsNone(_resolve_recording_storage_path("/etc/passwd"))
            self.assertIsNone(
                _resolve_recording_storage_path(str(self.recordings_root))
            )
        finally:
            target.unlink(missing_ok=True)

    def test_resolve_helper_rejects_symlink_escape(self):
        from apps.channels.api_views import _resolve_recording_storage_path

        link = self.recordings_root / "escape"
        try:
            os.symlink("/etc", link)
            self.assertIsNone(_resolve_recording_storage_path(str(link / "passwd")))
        finally:
            link.unlink(missing_ok=True)

    def test_output_paths_use_configured_recordings_root(self):
        from apps.channels.tasks import CoreSettings, _build_output_paths
        from unittest.mock import MagicMock, patch

        channel = MagicMock(name="Configured Root Channel")
        channel.name = "Configured Root Channel"
        now = timezone.now()
        with patch.object(
            CoreSettings,
            "get_dvr_tv_fallback_template",
            return_value="TV/{show}/{start}.mkv",
        ), patch("os.stat", side_effect=OSError), patch("os.makedirs"):
            final_path, hls_dir, _ = _build_output_paths(
                channel, {"title": "Show"}, now, now + timedelta(hours=1), 321
            )

        self.assertTrue(Path(final_path).is_relative_to(self.recordings_root))
        self.assertTrue(Path(hls_dir).is_relative_to(self.recordings_root))

    def test_output_paths_reject_existing_hls_symlink_outside_recordings_root(self):
        from apps.channels.tasks import CoreSettings, _build_output_paths
        from unittest.mock import MagicMock, patch

        channel = MagicMock(name="Configured Root Channel")
        channel.name = "Configured Root Channel"
        now = timezone.now()
        show_dir = self.recordings_root / "TV" / "Show"
        show_dir.mkdir(parents=True)
        outside = Path(tempfile.mkdtemp(prefix="dvr_hls_outside_"))
        hls_link = show_dir / ".dvr_321_hls"
        hls_link.symlink_to(outside, target_is_directory=True)
        try:
            with patch.object(
                CoreSettings,
                "get_dvr_tv_fallback_template",
                return_value="TV/{show}/{start}.mkv",
            ):
                with self.assertRaisesRegex(ValueError, "HLS.*recordings root"):
                    _build_output_paths(
                        channel,
                        {"title": "Show"},
                        now,
                        now + timedelta(hours=1),
                        321,
                    )
        finally:
            hls_link.unlink(missing_ok=True)
            shutil.rmtree(outside, ignore_errors=True)

    def test_output_paths_reject_absolute_template_escape(self):
        from apps.channels.tasks import CoreSettings, _build_output_paths
        from unittest.mock import MagicMock, patch

        channel = MagicMock(name="Configured Root Channel")
        channel.name = "Configured Root Channel"
        now = timezone.now()
        with patch.object(
            CoreSettings,
            "get_dvr_tv_fallback_template",
            return_value="/etc/{show}.mkv",
        ):
            with self.assertRaises(ValueError):
                _build_output_paths(
                    channel, {"title": "Show"}, now, now + timedelta(hours=1), 322
                )

    def test_recovery_paths_reject_poisoned_custom_properties(self):
        from apps.channels.tasks import _resolve_recovery_output_paths

        outside = Path(tempfile.mkdtemp(prefix="dvr_recovery_outside_"))
        outside_file = outside / "victim.mkv"
        outside_file.write_bytes(b"keep")
        outside_hls = outside / "hls"
        outside_hls.mkdir()
        try:
            self.assertEqual(
                _resolve_recovery_output_paths(
                    {"file_path": str(outside_file), "_hls_dir": str(outside_hls)}
                ),
                (None, None),
            )
        finally:
            shutil.rmtree(outside, ignore_errors=True)

    def test_hls_segments_reject_absolute_outside_and_symlink_entries(self):
        from apps.channels.tasks import _get_hls_segments

        hls_dir = self.recordings_root / "segments"
        hls_dir.mkdir()
        good = hls_dir / "seg_00001.ts"
        good.write_bytes(b"good")
        outside = Path(tempfile.mkdtemp(prefix="dvr_segment_outside_"))
        victim = outside / "victim.ts"
        victim.write_bytes(b"outside")
        (hls_dir / "escape.ts").symlink_to(victim)
        playlist = hls_dir / "index.m3u8"
        playlist.write_text(
            "#EXTM3U\n"
            "seg_00001.ts\n"
            f"{victim}\n"
            "../../victim.ts\n"
            "escape.ts\n",
            encoding="utf-8",
        )
        try:
            self.assertEqual(_get_hls_segments(str(playlist), str(hls_dir)), [str(good.resolve())])
        finally:
            shutil.rmtree(outside, ignore_errors=True)

    def test_hls_segments_reject_playlist_and_root_outside_recordings_jail(self):
        from apps.channels.tasks import _get_hls_segments

        outside = Path(tempfile.mkdtemp(prefix="dvr_playlist_outside_"))
        segment = outside / "seg_00001.ts"
        segment.write_bytes(b"outside")
        playlist = outside / "index.m3u8"
        playlist.write_text("#EXTM3U\nseg_00001.ts\n", encoding="utf-8")
        linked_playlist = self.recordings_root / "linked.m3u8"
        linked_playlist.symlink_to(playlist)
        try:
            self.assertEqual(_get_hls_segments(str(playlist), str(outside)), [])
            self.assertEqual(
                _get_hls_segments(str(linked_playlist), str(self.recordings_root)), []
            )
        finally:
            linked_playlist.unlink(missing_ok=True)
            shutil.rmtree(outside, ignore_errors=True)

    def test_artifact_cleanup_never_deletes_outside_recordings_jail(self):
        from apps.channels.tasks import _remove_recording_artifacts

        safe_file = self.recordings_root / "safe-delete.mkv"
        safe_file.write_bytes(b"safe")
        safe_hls = self.recordings_root / "safe-delete-hls"
        safe_hls.mkdir()
        outside = Path(tempfile.mkdtemp(prefix="dvr_delete_outside_"))
        victim = outside / "victim.mkv"
        victim.write_bytes(b"keep")
        victim_dir = outside / "keep-hls"
        victim_dir.mkdir()
        try:
            _remove_recording_artifacts(str(victim_dir), str(victim))
            self.assertTrue(victim.exists())
            self.assertTrue(victim_dir.exists())

            _remove_recording_artifacts(str(self.recordings_root), None)
            self.assertTrue(self.recordings_root.exists())

            _remove_recording_artifacts(str(safe_hls), str(safe_file))
            self.assertFalse(safe_file.exists())
            self.assertFalse(safe_hls.exists())
        finally:
            shutil.rmtree(outside, ignore_errors=True)
