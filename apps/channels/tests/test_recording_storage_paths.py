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
