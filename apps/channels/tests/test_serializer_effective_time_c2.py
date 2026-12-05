"""Bounded RecordingSerializer PATCH regressions; no DB, broker or scheduling."""
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from apps.channels.models import Recording
from apps.channels.serializers import RecordingSerializer


@override_settings(TIME_ZONE="UTC", USE_TZ=True)
class RecordingEffectiveTimeTests(SimpleTestCase):
    now = datetime(2030, 1, 1, 12, tzinfo=dt_timezone.utc)

    def setUp(self):
        self.clock = patch("apps.channels.serializers.timezone.now", return_value=self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.start = self.now + timedelta(hours=1)
        self.end = self.now + timedelta(hours=2)
        self.paths = {
            "file_path": "/data/recordings/a.mkv",
            "_hls_dir": "/data/recordings/a.hls",
            "file_name": "a.mkv",
            "file_url": "/file/a",
            "output_file_url": "/output/a",
        }
        self.instance = Recording(
            start_time=self.start, end_time=self.end, custom_properties=self.paths.copy()
        )

    def serializer(self, data):
        return RecordingSerializer(self.instance, data=data, partial=True)

    def test_future_cp_only_without_program_preserves_times_and_paths(self):
        serializer = self.serializer({"custom_properties": {"label": "renamed"}})
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["custom_properties"], dict(self.paths, label="renamed"))
        self.assertNotIn("start_time", serializer.validated_data)
        self.assertNotIn("end_time", serializer.validated_data)
        self.assertEqual(self.instance.start_time, self.start)
        self.assertEqual(self.instance.end_time, self.end)

    def test_future_partial_time_matrix(self):
        cases = [
            ({}, {}),
            ({"end_time": self.end + timedelta(hours=1)}, {"end_time": self.end + timedelta(hours=1)}),
            ({"start_time": self.start + timedelta(minutes=5)}, {"start_time": self.start + timedelta(minutes=5)}),
        ]
        for payload, expected in cases:
            with self.subTest(payload=payload):
                serializer = self.serializer(payload)
                self.assertTrue(serializer.is_valid(), serializer.errors)
                self.assertEqual(dict(serializer.validated_data), expected)

    def test_invalid_effective_order_and_past_end(self):
        for payload, message in [
            ({"end_time": self.start}, "after start"),
            ({"end_time": self.start - timedelta(seconds=1)}, "after start"),
            ({"start_time": self.end}, "after start"),
            ({"end_time": self.now - timedelta(seconds=1)}, "in the future"),
        ]:
            with self.subTest(payload=payload):
                serializer = self.serializer(payload)
                self.assertFalse(serializer.is_valid())
                self.assertIn(message, str(serializer.errors))

    def test_immediate_and_past_start_clamp(self):
        for start in (self.now, self.now - timedelta(hours=1)):
            with self.subTest(start=start):
                serializer = self.serializer({"start_time": start})
                self.assertTrue(serializer.is_valid(), serializer.errors)
                self.assertEqual(serializer.validated_data["start_time"], self.now)
        self.instance.start_time = self.now - timedelta(hours=1)
        serializer = self.serializer({})
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["start_time"], self.now)
        serializer = self.serializer({"end_time": self.now})
        self.assertFalse(serializer.is_valid())
        self.assertIn("after start", str(serializer.errors))

    def test_naive_and_aware_effective_times(self):
        for tz in (None, dt_timezone.utc, dt_timezone(timedelta(hours=2))):
            with self.subTest(tz=tz), timezone.override("UTC"):
                start = self.start.replace(tzinfo=None) if tz is None else self.start.astimezone(tz)
                end = self.end.replace(tzinfo=None) if tz is None else self.end.astimezone(tz)
                self.instance.start_time, self.instance.end_time = start, end
                serializer = self.serializer({})
                self.assertTrue(serializer.is_valid(), serializer.errors)
                effective_start = serializer.validated_data.get("start_time", start)
                effective_end = serializer.validated_data.get("end_time", end)
                self.assertEqual(effective_start, self.start)
                self.assertEqual(effective_end, self.end)
                # Exercise DRF's incoming naive/aware parsing as well as fallback.
                serializer = self.serializer({"start_time": start.isoformat(), "end_time": end.isoformat()})
                self.assertTrue(serializer.is_valid(), serializer.errors)
                self.assertEqual(serializer.validated_data["start_time"], self.start)
                self.assertEqual(serializer.validated_data["end_time"], self.end)

    def test_epg_offsets_precede_clamp_and_effective_order(self):
        with patch("core.models.CoreSettings.get_dvr_pre_offset_minutes", return_value=5), patch(
            "core.models.CoreSettings.get_dvr_post_offset_minutes", return_value=10
        ):
            serializer = self.serializer({"custom_properties": {"program": {}}})
            self.assertTrue(serializer.is_valid(), serializer.errors)
            self.assertEqual(serializer.validated_data["start_time"], self.start - timedelta(minutes=5))
            self.assertEqual(serializer.validated_data["end_time"], self.end + timedelta(minutes=10))
            # Initially reversed pair is valid after the unchanged offsets.
            serializer = self.serializer({"start_time": self.start, "end_time": self.start - timedelta(minutes=1), "custom_properties": {"program": {}}})
            self.assertTrue(serializer.is_valid(), serializer.errors)
            serializer = self.serializer({"start_time": self.now + timedelta(minutes=2), "end_time": self.now - timedelta(minutes=10), "custom_properties": {"program": {}}})
            self.assertFalse(serializer.is_valid())
            self.assertIn("after start", str(serializer.errors))
            serializer = self.serializer({"start_time": self.now + timedelta(minutes=2), "custom_properties": {"program": {}}})
            self.assertTrue(serializer.is_valid(), serializer.errors)
            self.assertEqual(serializer.validated_data["start_time"], self.now)

    def test_server_owned_properties_create_update_and_object_shape(self):
        malicious = dict.fromkeys(self.paths, "client-controlled")
        create = RecordingSerializer()
        self.assertEqual(create.validate_custom_properties(dict(malicious, label="ok")), {"label": "ok"})
        serializer = self.serializer({"custom_properties": dict(malicious, label="ok")})
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["custom_properties"], dict(self.paths, label="ok"))
        for value in ([], "not-an-object", 1):
            with self.subTest(value=value):
                serializer = self.serializer({"custom_properties": value})
                self.assertFalse(serializer.is_valid())
                self.assertIn("must be an object", str(serializer.errors))
