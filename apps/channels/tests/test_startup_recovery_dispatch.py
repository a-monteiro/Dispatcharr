"""Startup recovery re-dispatches run_recording with the recording's own window.

recover_recordings_on_startup used to pass ``str(now)`` as start_time_str, so
the resumed task saw a start time that was not the recording's. It must pass
the stored ``rec.start_time`` and ``rec.end_time`` unchanged.
"""
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.utils import timezone

from apps.channels import tasks
from apps.channels.models import Channel, Recording


class StartupRecoveryDispatchTests(TestCase):
    def setUp(self):
        self.now = timezone.now().replace(microsecond=0)
        self.channel = Channel.objects.create(channel_number=901, name="Recovery dispatch")
        self.redis = MagicMock()
        self.redis.set.return_value = True
        self.redis.exists.return_value = False

    def _recover(self):
        with patch("core.utils.RedisClient.get_client", return_value=self.redis), \
             patch("django.utils.timezone.now", return_value=self.now), \
             patch("apps.channels.signals.revoke_task"), \
             patch("apps.channels.signals.schedule_recording_task"), \
             patch.object(tasks.run_recording, "apply_async") as dispatch:
            self.assertEqual(tasks.recover_recordings_on_startup(), "Recovery complete")
        return dispatch

    def test_in_window_recording_is_dispatched_with_its_stored_start_time(self):
        rec = Recording.objects.create(
            channel=self.channel,
            start_time=self.now - timedelta(minutes=20),
            end_time=self.now + timedelta(minutes=40),
            custom_properties={"status": "recording"},
            task_id="old-task",
        )

        dispatch = self._recover()

        dispatch.assert_called_once()
        kwargs = dispatch.call_args.kwargs
        self.assertEqual(
            kwargs["args"],
            [rec.pk, self.channel.pk, str(rec.start_time), str(rec.end_time)],
        )
        self.assertNotEqual(kwargs["args"][2], str(self.now))
        self.assertEqual(kwargs["eta"], self.now)
        self.assertEqual(kwargs["task_id"], f"dvr-recover-{rec.pk}")
        rec.refresh_from_db()
        self.assertEqual(rec.custom_properties["status"], "interrupted")
        self.assertEqual(rec.custom_properties["interrupted_reason"], "server_restarted")
        self.assertEqual(rec.start_time, self.now - timedelta(minutes=20))

    def test_terminal_recording_is_not_dispatched(self):
        Recording.objects.create(
            channel=self.channel,
            start_time=self.now - timedelta(minutes=20),
            end_time=self.now + timedelta(minutes=40),
            custom_properties={"status": "completed"},
        )

        self._recover().assert_not_called()
