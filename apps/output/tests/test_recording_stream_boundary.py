"""Synthetic Linux filesystem regressions; no provider or production storage."""
import builtins
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from django.http import Http404
from django.test import SimpleTestCase, RequestFactory
from apps.output import views


class RecordingStreamBoundaryTests(SimpleTestCase):
    def setUp(self):
        os.makedirs('/data/recordings', exist_ok=True)
        self.root = tempfile.TemporaryDirectory(dir='/data/recordings')
        self.addCleanup(self.root.cleanup)
        self.outside = tempfile.TemporaryDirectory(dir='/data')
        self.addCleanup(self.outside.cleanup)
        self.parent = os.path.join(self.root.name, 'parent')
        os.mkdir(self.parent)
        self.path = os.path.join(self.parent, 'clip.mkv')
        self.payload = b'0123456789'
        with open(self.path, 'wb') as handle:
            handle.write(self.payload)
        self.secret = os.path.join(self.outside.name, 'clip.mkv')
        with open(self.secret, 'wb') as handle:
            handle.write(b'SYNTHETIC OUTSIDE JAIL')
        self.recording = SimpleNamespace(custom_properties={'file_path': self.path})
        self.factory = RequestFactory()

    def serve(self, range_header=None):
        return views.serve_xc_recording_file(self.factory.get('/', **(
            {'HTTP_RANGE': range_header} if range_header else {})), self.recording)

    def replacement(self, kind):
        real_open, real_builtin = os.open, builtins.open
        fired = False

        def replace():
            nonlocal fired
            if fired:
                return
            fired = True
            if kind == 'parent':
                os.rename(self.parent, self.parent + '.old')
                os.symlink(self.outside.name, self.parent)
            else:
                # Retain the original inode so allocator reuse cannot mask replacement.
                os.rename(self.path, self.path + '.old')
                if kind == 'symlink':
                    os.symlink(self.secret, self.path)
                else:
                    with real_builtin(self.path, 'wb') as handle:
                        handle.write(b'REPLACEMENT')

        def descriptor_open(path, flags, *args, **kwargs):
            if os.fspath(path) == 'clip.mkv' and not flags & os.O_PATH:
                replace()
            return real_open(path, flags, *args, **kwargs)

        def legacy_open(path, *args, **kwargs):
            replace()
            return real_builtin(path, *args, **kwargs)

        with patch('os.open', descriptor_open), patch.object(views, 'open', legacy_open, create=True):
            with self.assertRaises(Http404):
                response = self.serve()
                try:
                    b''.join(response.streaming_content)
                finally:
                    response.close()
        self.assertTrue(fired)

    def test_final_symlink_replacement_rejected(self):
        self.replacement('symlink')

    def test_final_regular_replacement_rejected(self):
        self.replacement('regular')

    def test_parent_replacement_rejected(self):
        self.replacement('parent')

    def test_fifo_open_is_nonblocking_and_rejected(self):
        real_open = os.open
        fired = False

        def descriptor_open(path, flags, *args, **kwargs):
            nonlocal fired
            if os.fspath(path) == 'clip.mkv' and not flags & os.O_PATH:
                fired = True
                os.unlink(self.path)
                os.mkfifo(self.path)
                self.assertTrue(flags & os.O_NONBLOCK)
            return real_open(path, flags, *args, **kwargs)

        def legacy_open(*args, **kwargs):
            self.fail('ordinary open can block on replacement FIFO')

        with patch('os.open', descriptor_open), patch.object(views, 'open', legacy_open, create=True):
            with self.assertRaises(Http404):
                self.serve()
        self.assertTrue(fired)

    def track_handle(self, failure=None):
        real_fdopen = os.fdopen
        handles = []

        class Observed:
            def __init__(self, handle):
                self.handle = handle

            @property
            def closed(self):
                return self.handle.closed

            def __getattr__(self, key):
                return getattr(self.handle, key)

            def read(self, size=-1):
                if failure == 'read':
                    raise OSError('injected read failure')
                return self.handle.read(size)

            def seek(self, *args):
                if failure == 'seek':
                    raise OSError('injected seek failure')
                return self.handle.seek(*args)

        def wrap(*args, **kwargs):
            handle = Observed(real_fdopen(*args, **kwargs))
            handles.append(handle)
            return handle

        return patch('os.fdopen', wrap), handles

    def test_handle_lifetime(self):
        for header in (None, 'bytes=0-9'):
            for mode in ('unstarted', 'partial', 'exhausted', 'invalid', 'seek', 'read', 'construct'):
                with self.subTest(header=header, mode=mode):
                    tracker, handles = self.track_handle(mode)
                    try:
                        with tracker:
                            if mode == 'construct':
                                with patch.object(views, 'StreamingHttpResponse', side_effect=RuntimeError('construct')), patch('django.http.FileResponse', side_effect=RuntimeError('construct')):
                                    with self.assertRaises(RuntimeError):
                                        self.serve(header)
                            else:
                                response = self.serve('bytes=999-' if mode == 'invalid' else header)
                                if mode in ('seek', 'read'):
                                    with self.assertRaises(OSError):
                                        b''.join(response.streaming_content)
                                elif mode == 'partial':
                                    next(iter(response.streaming_content))
                                elif mode == 'exhausted':
                                    self.assertEqual(b''.join(response.streaming_content), self.payload)
                                    self.assertTrue(handles[-1].closed)
                                response.close()
                                response.close()
                            self.assertTrue(handles)
                            self.assertTrue(all(handle.closed for handle in handles))
                    finally:
                        for handle in handles:
                            handle.close()

    def test_fstat_failure_closes_all_descriptors(self):
        real_open, real_fstat = os.open, os.fstat
        descriptors = []

        def track(*args, **kwargs):
            fd = real_open(*args, **kwargs)
            descriptors.append(fd)
            return fd

        with patch('os.open', track), patch('os.fstat', side_effect=OSError('fstat')):
            with self.assertRaises(Http404):
                self.serve()
        self.assertTrue(descriptors)
        for fd in descriptors:
            with self.assertRaises(OSError):
                real_fstat(fd)

    def test_snapshot_budget_and_chunk_bound(self):
        payload = b'x' * 25000
        for header, expected in ((None, payload), ('bytes=1-', payload[1:])):
            with self.subTest(header=header):
                with open(self.path, 'wb') as handle:
                    handle.write(payload)
                response = self.serve(header)
                iterator = iter(response.streaming_content)
                first = next(iterator)
                with open(self.path, 'ab') as handle:
                    handle.write(b'APPENDED' * 5000)
                chunks = [first, *iterator]
                response.close()
                self.assertEqual(b''.join(chunks), expected)
                self.assertEqual(int(response['Content-Length']), len(expected))
                self.assertTrue(all(0 < len(chunk) <= 8192 for chunk in chunks))

    def test_truncation_stops_at_eof(self):
        for header in (None, 'bytes=0-9'):
            with self.subTest(header=header):
                with open(self.path, 'wb') as handle:
                    handle.write(self.payload)
                response = self.serve(header)
                with open(self.path, 'wb') as handle:
                    handle.write(b'01')
                self.assertEqual(response['Content-Length'], '10')
                self.assertEqual(b''.join(response.streaming_content), b'01')
                response.close()

    def test_static_special_files_and_symlinks_rejected(self):
        os.unlink(self.path)
        os.mkfifo(self.path)
        with self.assertRaises(Http404):
            self.serve()
        os.unlink(self.path)
        os.symlink(self.secret, self.path)
        with self.assertRaises(Http404):
            self.serve()
