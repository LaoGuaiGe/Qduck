"""Offline camera handoff and scheduling tests. No device or subprocess access."""
from contextlib import contextmanager
from pathlib import Path
import struct
import unittest
from unittest.mock import Mock, patch

from deploy import k230d_camera as camera, k230d_isp as isp

JPEG = b'\xff\xd8\x01\xff\xd9'
IDR = b'\0\0\0\1\x67a\0\0\0\1\x68b\0\0\0\1\x65c'


class CameraTests(unittest.TestCase):
    def setUp(self):
        self.history = []
        self.isp = Mock()
        self.pool = camera.SharedCamera(self.h264, self.jpeg, isp=self.isp)
        self.addCleanup(self.pool.shutdown)

    @contextmanager
    def source(self, kind, payload):
        self.assertIsNone(self.pool.source)
        self.history.append(kind)
        try:
            stream = Mock()
            stream.recv.side_effect = lambda limit: self.frame(payload)
            yield stream
        finally:
            self.history.append('close')

    def jpeg(self, stats):
        return self.source('jpeg', JPEG)

    def h264(self, stats):
        return self.source('h264', IDR)

    @staticmethod
    def frame(payload):
        return struct.pack('<Q', camera.time.monotonic_ns()) + payload

    @patch.object(camera.select, 'select', lambda r, w, x, timeout: (r, [], []))
    def test_preview_switches_back_after_ai_and_releases_once(self):
        with self.pool.preview() as view:
            self.assertEqual(view.next(1)[1][9:], b'\2' + JPEG)
            with self.assertRaises(camera.Busy), self.pool.preview():
                self.fail('duplicate preview')
            with self.pool.ai({}, camera.wire.Camera()) as reader:
                self.pool.source.recv.side_effect = [bytes(8) + IDR, self.frame(IDR)]
                with self.assertRaises(BlockingIOError):
                    reader.recv(camera.LIMIT)
                self.assertEqual(reader.recv(camera.LIMIT)[8:], IDR)
                self.assertEqual(view.next(1)[1][9:], b'\1' + IDR)
            self.isp.close.assert_not_called()
            self.assertEqual(view.next(1)[1][9:], b'\2' + JPEG)
        self.assertEqual(self.history, ['jpeg', 'close', 'h264', 'close', 'jpeg', 'close'])
        self.isp.close.assert_called_once_with()

    def test_ai_continues_through_slow_or_closed_preview(self):
        with self.pool.ai({}, camera.wire.Camera()) as reader:
            with self.pool.preview() as view:
                for _ in range(4):
                    self.assertEqual(reader.recv(camera.LIMIT)[8:], IDR)
                self.assertEqual(view.dropped, 3)
                self.assertEqual(view.next(1)[1][9:], b'\1' + IDR)
            self.assertEqual(reader.recv(camera.LIMIT)[8:], IDR)
            self.isp.close.assert_not_called()
        self.assertEqual(self.history, ['h264', 'close'])
        self.isp.close.assert_called_once_with()

    def test_preflight_failure_never_starts_encoder_and_allows_retry(self):
        self.pool.before_video = Mock(side_effect=OSError('low memory'))
        with self.assertRaises(OSError), self.pool.ai({}, camera.wire.Camera()):
            self.fail('video preflight ignored')
        self.assertFalse(self.history)
        self.isp.close.assert_called_once_with()
        with self.pool.preview():
            self.assertEqual(self.history, ['jpeg'])


class IspTests(unittest.TestCase):
    def test_only_child_rr99_threads_change_policy(self):
        worker = isp.ISP()
        worker.proc = Mock(pid=21)
        worker.proc.poll.return_value = None
        cancel = worker._watch = Mock()
        cancel.is_set.side_effect = lambda: cancel.wait.called
        scheduler = Mock(SCHED_RR=2, SCHED_OTHER=0)
        scheduler.listdir.return_value = ['21', '22', '23', '24']
        scheduler.sched_getscheduler.side_effect = lambda tid: 1 if tid == 22 else 2
        scheduler.sched_getparam.side_effect = lambda tid: Mock(sched_priority=90 if tid == 23 else 99)
        scheduler.sched_param.return_value = 0

        def status(path):
            return b'Tgid:\t210\n' if path.parent.name == '24' else b'Tgid:\t21\n'

        with patch.object(isp, 'os', scheduler), patch.object(isp, 'identify'), \
                patch.object(Path, 'read_bytes', status):
            worker._balance(worker.proc, cancel)
        scheduler.sched_setscheduler.assert_called_once_with(21, 0, 0)
        self.assertIsNone(worker._watch)
