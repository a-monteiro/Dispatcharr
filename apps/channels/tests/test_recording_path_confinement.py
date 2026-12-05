"""DVR artifact paths from custom_properties are confined to the recordings root.

Ported (and reduced to the fixed /data/recordings root) from the v0.33 custom
B3 recovery-path, capture-boundary and artifact-root suites. The root is
pointed at a temporary directory; every destructive sink is either exercised
inside that directory or intercepted.
"""
import os
import shutil
import tempfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import RequestFactory, SimpleTestCase, TestCase
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet

from apps.channels import api_views as api
from apps.channels import recording_paths, tasks
from apps.channels.models import Channel, Recording
from apps.channels.recording_paths import confine_recording_path, rmtree_confined
from core.utils import resolve_safe_local_data_path


class _TmpRoot:
    def make_root(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "recordings"
        self.root.mkdir()
        self.outside = self.base / "recordings-sibling"
        self.outside.mkdir()
        self.sentinel = self.outside / "sentinel"
        self.sentinel.write_text("outside")
        self.root_sentinel = self.root / "sentinel"
        self.root_sentinel.write_text("root")
        self.hls = self.root / "Show" / ".dvr_7_hls"
        self.hls.mkdir(parents=True)
        (self.hls / "seg_00007.ts").write_bytes(b"segment")
        (self.hls / "index.m3u8").write_text("#EXTM3U\n#EXTINF:6,\nseg_00007.ts\n")
        self.final = self.root / "Show" / "show.mkv"
        (self.root / "root-alias").symlink_to(self.root, target_is_directory=True)
        (self.root / "escape").symlink_to(self.outside, target_is_directory=True)
        (self.root / "hls-link").symlink_to(self.hls, target_is_directory=True)
        (self.root / "Show" / "dir-alias").symlink_to(self.root / "Show", target_is_directory=True)
        patcher = patch.object(recording_paths, "RECORDINGS_ROOT", str(self.root))
        patcher.start()
        self.addCleanup(patcher.stop)

    def unconfined(self):
        return [
            None, "", 7, [], {}, "relative/show.mkv", "bad\x00path",
            str(self.root), str(self.root) + "/", str(self.root / "."),
            str(self.root / "Show" / ".."), str(self.root / "root-alias"),
            str(self.outside), str(self.sentinel),
            str(self.root / ".." / self.outside.name),
            str(self.root / "escape"), str(self.root / "escape" / "sentinel"),
            str(self.root / "hls-link"),  # symlink leaf, even to inside the root
        ]

    def tree_snapshot(self):
        return sorted(
            (str(p), p.read_bytes() if p.is_file() and not p.is_symlink() else None)
            for p in self.base.rglob("*")
        )


class ConfineRecordingPathTests(_TmpRoot, SimpleTestCase):
    def setUp(self):
        self.make_root()

    def test_rejects_root_aliases_escapes_symlink_leaves_and_junk(self):
        for value in self.unconfined():
            with self.subTest(value=value):
                self.assertIsNone(confine_recording_path(value))

    def test_accepts_children_and_canonicalises_parents(self):
        self.assertEqual(confine_recording_path(str(self.hls)), str(self.hls))
        # Missing leaf (MKV not written yet) under a real parent.
        self.assertEqual(confine_recording_path(str(self.final)), str(self.final))
        # Intermediate in-root directory alias resolves to the canonical path.
        alias = self.root / "Show" / "dir-alias" / ".dvr_7_hls"
        self.assertEqual(confine_recording_path(str(alias)), str(self.hls))

    def test_default_root_is_upstream_fixed_root(self):
        with patch.object(recording_paths, "RECORDINGS_ROOT", "/data/recordings"):
            self.assertIsNone(confine_recording_path("/data/recordings"))
            self.assertIsNone(confine_recording_path("/data/recordings/../etc"))
            self.assertIsNone(confine_recording_path("/data/recordings-other/x.mkv"))
            self.assertEqual(
                confine_recording_path("/data/recordings/TV/Show/.dvr_7_hls"),
                os.path.realpath("/data/recordings/TV/Show/.dvr_7_hls"),
            )

    def test_rmtree_confined_refuses_everything_but_a_child_directory(self):
        before = self.tree_snapshot()
        for value in self.unconfined() + [str(self.root_sentinel)]:
            with self.subTest(value=value):
                self.assertFalse(rmtree_confined(value))
        self.assertEqual(self.tree_snapshot(), before)
        self.assertTrue(rmtree_confined(str(self.hls)))
        self.assertFalse(self.hls.exists())
        self.assertEqual(self.sentinel.read_text(), "outside")
        self.assertEqual(self.root_sentinel.read_text(), "root")


class RecoverySinkConfinementTests(_TmpRoot, TestCase):
    def setUp(self):
        self.make_root()
        self.channel = Channel.objects.create(channel_number=902, name="Confinement")
        self.now = timezone.now()
        self.redis = MagicMock()
        self.redis.set.return_value = True
        self.redis.exists.return_value = False

    def _expired(self, cp):
        return Recording.objects.create(
            channel=self.channel,
            start_time=self.now - timedelta(hours=2),
            end_time=self.now - timedelta(minutes=5),
            custom_properties=dict(cp, status="recording"),
        )

    def _recover(self, remux_result=(True, False)):
        with patch("core.utils.RedisClient.get_client", return_value=self.redis), \
             patch("apps.channels.signals.revoke_task"), \
             patch("apps.channels.signals.schedule_recording_task"), \
             patch("core.utils.send_websocket_update"), \
             patch.object(tasks, "_dvr_emit_recording_end"), \
             patch.object(tasks.run_recording, "apply_async") as dispatch, \
             patch.object(tasks, "remux_hls_to_mkv", return_value=remux_result) as remux, \
             patch("shutil.rmtree", wraps=shutil.rmtree) as rmtree:
            self.assertEqual(tasks.recover_recordings_on_startup(), "Recovery complete")
        return remux, rmtree, dispatch

    def test_expired_recovery_never_remuxes_or_deletes_unconfined_paths(self):
        safe = {"file_path": str(self.final), "_hls_dir": str(self.hls)}
        before = self.tree_snapshot()
        for key in ("file_path", "_hls_dir"):
            for value in self.unconfined():
                if value is None or value == "" or (isinstance(value, str) and "\x00" in value):
                    continue  # absent, or not storable in PostgreSQL JSON
                with self.subTest(key=key, value=value):
                    rec = self._expired(dict(safe, **{key: value}))
                    remux, rmtree, _ = self._recover()
                    remux.assert_not_called()
                    rmtree.assert_not_called()
                    rec.refresh_from_db()
                    self.assertEqual(rec.custom_properties["status"], "interrupted")
                    self.assertIs(rec.custom_properties["remux_success"], False)
                    self.assertEqual(rec.custom_properties[key], value)
                    rec.delete()
        self.assertEqual(self.tree_snapshot(), before)

    def test_expired_recovery_with_confined_pair_remuxes_and_removes_hls(self):
        alias = self.root / "Show" / "dir-alias" / ".dvr_7_hls"
        rec = self._expired({"file_path": str(self.final), "_hls_dir": str(alias)})

        remux, rmtree, _ = self._recover()

        remux.assert_called_once()
        self.assertEqual(
            remux.call_args.args[:2], (str(self.hls / "index.m3u8"), str(self.final))
        )
        rmtree.assert_called_once_with(str(self.hls))
        self.assertFalse(self.hls.exists())
        rec.refresh_from_db()
        self.assertIs(rec.custom_properties["remux_success"], True)
        self.assertNotIn("_hls_dir", rec.custom_properties)
        self.assertEqual(self.sentinel.read_text(), "outside")

    def test_expired_recovery_failed_remux_keeps_hls(self):
        self._expired({"file_path": str(self.final), "_hls_dir": str(self.hls)})

        remux, rmtree, _ = self._recover(remux_result=(False, False))

        remux.assert_called_once()
        rmtree.assert_not_called()
        self.assertTrue((self.hls / "seg_00007.ts").is_file())

    def test_in_window_recovery_does_not_list_unconfined_hls_dir(self):
        Recording.objects.create(
            channel=self.channel,
            start_time=self.now - timedelta(minutes=10),
            end_time=self.now + timedelta(minutes=50),
            custom_properties={"status": "recording", "_hls_dir": str(self.outside),
                               "file_path": str(self.sentinel)},
        )
        with patch("os.listdir", wraps=os.listdir) as listdir:
            _, rmtree, dispatch = self._recover()
        self.assertNotIn(str(self.outside), [c.args[0] for c in listdir.call_args_list if c.args])
        rmtree.assert_not_called()
        dispatch.assert_called_once()


class _StopAfterPathDecision(BaseException):
    """Raised by the first call after the resume decision; escapes `except Exception`."""


class RunRecordingResumeConfinementTests(_TmpRoot, TestCase):
    def setUp(self):
        self.make_root()
        self.channel = Channel.objects.create(channel_number=903, name="Resume")
        now = timezone.now()
        self.start, self.end = now - timedelta(minutes=5), now + timedelta(minutes=30)

    def _run(self, cp):
        rec = Recording.objects.create(
            channel=self.channel, start_time=self.start, end_time=self.end,
            custom_properties=dict(cp, status="interrupted", program={"title": "Resume"}),
        )
        redis = MagicMock()
        redis.set.return_value = True
        with patch("core.utils.RedisClient.get_client", return_value=redis), \
             patch("core.utils.send_websocket_update"), \
             patch.object(tasks, "async_to_sync", return_value=MagicMock()), \
             patch.object(tasks, "_build_output_paths",
                          return_value=(str(self.final), str(self.hls), self.final.name)) as build, \
             patch.object(tasks, "_resolve_poster_for_program",
                          side_effect=_StopAfterPathDecision), \
             patch("subprocess.Popen") as popen, \
             patch("os.listdir", wraps=os.listdir) as listdir:
            try:
                tasks.run_recording.run(rec.pk, self.channel.pk, str(self.start), str(self.end))
            except _StopAfterPathDecision:
                pass
        return build, popen, listdir

    def test_unconfined_stored_paths_are_never_resumed(self):
        cases = [
            {"_hls_dir": str(self.outside), "file_path": str(self.final)},
            {"_hls_dir": str(self.root), "file_path": str(self.final)},
            {"_hls_dir": str(self.root / "escape"), "file_path": str(self.final)},
            {"_hls_dir": str(self.root / "hls-link"), "file_path": str(self.final)},
            {"_hls_dir": str(self.hls), "file_path": str(self.sentinel)},
            {"_hls_dir": str(self.hls), "file_path": str(self.root / "escape" / "x.mkv")},
        ]
        for cp in cases:
            with self.subTest(cp=cp):
                build, popen, listdir = self._run(cp)
                build.assert_called_once()
                popen.assert_not_called()
                self.assertNotIn(
                    cp["_hls_dir"], [c.args[0] for c in listdir.call_args_list if c.args]
                )
        self.assertEqual(self.sentinel.read_text(), "outside")

    def test_confined_stored_paths_are_resumed(self):
        build, _popen, _listdir = self._run(
            {"_hls_dir": str(self.hls), "file_path": str(self.final)}
        )
        build.assert_not_called()


class DeleteSinkRootTests(SimpleTestCase):
    """RecordingViewSet.destroy never hands the root, an alias or an escape to a delete sink."""

    def test_shared_resolver_allow_root_flag(self):
        Path("/data").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir="/data") as d:
            root = Path(d).resolve()
            (root / "child").mkdir()
            roots = (str(root),)
            # Default behaviour (logos) is unchanged: the root itself is allowed.
            self.assertEqual(resolve_safe_local_data_path(str(root), allowed_roots=roots), str(root))
            for path in (str(root), str(root) + "/", str(root / "child" / "..")):
                with self.subTest(path=path):
                    self.assertIsNone(
                        resolve_safe_local_data_path(path, allowed_roots=roots, allow_root=False)
                    )
            self.assertEqual(
                resolve_safe_local_data_path(str(root / "child"), allowed_roots=roots, allow_root=False),
                str(root / "child"),
            )
            with patch.object(api, "RECORDINGS_STORAGE_ROOT", str(root)):
                self.assertIsNone(api._resolve_recording_storage_path(str(root)))
                self.assertEqual(
                    api._resolve_recording_storage_path(str(root / "child")), str(root / "child")
                )

    def test_destroy_default_data_root_regression(self):
        Path("/data").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir="/data") as d:
            root = Path(d)
            sentinel = root / "sentinel"
            sentinel.write_text("root")
            alias = root.parent / (root.name + "-alias")
            alias.symlink_to(root, target_is_directory=True)
            outside = root.parent / (root.name + "-outside")
            outside.mkdir()
            child = root / "child"
            child.mkdir()
            try:
                for path in (str(root), str(root) + "/", str(root / "."), str(alias),
                             str(outside), str(root / ".." / outside.name), str(child)):
                    rec = SimpleNamespace(
                        pk=1, channel=SimpleNamespace(name="synthetic", uuid="synthetic"),
                        custom_properties={"status": "completed", "_hls_dir": path, "file_path": path},
                    )
                    view = api.RecordingViewSet()
                    with self.subTest(path=path), \
                         patch.object(api, "RECORDINGS_STORAGE_ROOT", str(root)), \
                         patch.object(view, "get_object", return_value=rec), \
                         patch.object(ModelViewSet, "destroy", return_value=Response(status=204)), \
                         patch.object(api.threading, "Thread",
                                      side_effect=lambda *, target, **kw: SimpleNamespace(start=target)), \
                         patch("core.utils.send_websocket_update"), \
                         patch("django.db.connection.close"), \
                         patch("shutil.rmtree") as rmtree, patch("os.remove") as remove, \
                         patch("os.rmdir") as rmdir:
                        self.assertEqual(view.destroy(RequestFactory().delete("/")).status_code, 204)
                        if path == str(child):
                            rmtree.assert_called_once_with(str(child))
                        else:
                            rmtree.assert_not_called()
                            remove.assert_not_called()
                        rmdir.assert_not_called()
                        self.assertEqual(sentinel.read_text(), "root")
            finally:
                alias.unlink()
                shutil.rmtree(outside, ignore_errors=True)
