"""One K230D encoder. AI reads its original socket whenever it is present."""
from contextlib import contextmanager, ExitStack
from collections import deque
import os
import json
import select
import socket
import ssl
import struct
import subprocess
import threading
import time

from deploy import moss_live as wire

LIMIT = 160 * 1024
MAX_AGE_NS = 500_000_000


class Busy(Exception):
    pass


class SharedCamera:
    def __init__(self, factory, jpeg_factory=None, before_video=None, isp=None):
        self.isp = isp
        self.warm = None
        self.before_video = before_video
        self.factory = factory
        self.jpeg_factory = jpeg_factory
        # Only lifecycle operations take gate. No condition held across
        # process launch/reaping, select(), or a browser write.
        self.gate = threading.Lock()
        self.changed = threading.Condition()
        self.source = self.viewer = self.reader = None
        self.closed = self.failed = self.jpeg = False
        self.parameters = wire.Camera()
        self.stats = {}
        self.generation = 0

    def _release_isp(self):
        # Call only with gate held. The ISP outlives a JPEG/H.264 handoff.
        if (self.isp is not None and self.warm is None and self.reader is None
                and self.viewer is None and self.source is None):
            self.isp.close()

    @contextmanager
    def prewarm(self):
        # The video caller has already validated its request. No capture,
        # encoder or media socket is created while negotiating the session.
        ticket = threading.Event()
        def warm():
            with self.gate:
                if (self.warm is ticket and not ticket.is_set()
                        and not self.closed and self.source is None):
                    try:
                        self.isp.start()
                    except OSError:
                        pass  # The actual acquire has its normal voice fallback.
            # Reuse this worker for cancellation, even when preview owned
            # the ISP at entry. Never wait for the signal holding gate.
            ticket.wait()
            with self.gate:
                if self.warm is ticket:
                    self.warm = None
                    self._release_isp()
        with self.gate:
            if self.isp is not None and not self.closed and self.warm is None and self.reader is None:
                self.warm = ticket
                try:
                    threading.Thread(target=warm, name='isp-warm', daemon=True).start()
                except RuntimeError:
                    self.warm = None
        try:
            yield
        finally:
            with self.gate:
                if self.warm is ticket:
                    self._detach_warm()
                    self._release_isp()

    def cancel_warm(self):
        # Audio fallback must not wait for ISP startup or teardown.
        ticket = self.warm
        if ticket is not None:
            ticket.set()

    def _detach_warm(self):
        # Caller owns gate and takes responsibility for the ISP.
        ticket, self.warm = self.warm, None
        if ticket is not None:
            ticket.set()

    def _close(self):
        with self.changed:
            if self.source is None:
                return
            self.source = None
            self.generation += 1
            if self.viewer is not None:
                self.viewer.reset()
            self.changed.notify_all()
        try:
            self.stack.close()
        except BaseException:
            # After a failed reap, don't risk opening a second capture.
            self.closed = True
            raise

    def _open(self, jpeg, report=None):
        if self.closed:
            raise OSError('closed')
        if self.source is not None and self.jpeg != jpeg:
            self._close()
        if self.source is None:
            if self.isp is not None:
                self.isp.start()
            if not jpeg and self.before_video is not None:
                self.before_video(report)
            stats = {}
            factory = self.jpeg_factory if jpeg else self.factory
            stack = ExitStack()
            source = stack.enter_context(factory(stats))
            with self.changed:
                self.stats, self.stack, self.source = stats, stack, source
                self.parameters = wire.Camera()
                self.jpeg, self.failed = jpeg, False
                self.changed.notify_all()
        if self.failed:
            raise OSError('camera')

    def shutdown(self):
        with self.gate:
            with self.changed:
                self.closed = True
                self._detach_warm()
                self.viewer = self.reader = None
                self.changed.notify_all()
            self._close()
            self._release_isp()

    @contextmanager
    def ai(self, stats, h264):
        with self.gate:
            if self.reader is not None:
                raise OSError('busy')
            joined = time.monotonic_ns()
            since = joined if self.viewer else 0
            self._detach_warm()
            try:
                self._open(False, stats)
            except BaseException:
                self._release_isp()
                raise
            with self.changed:
                h264.headers.update(self.parameters.headers)
                reader = self.reader = _Reader(self, since, h264, joined if self.jpeg_factory else since)
                self.changed.notify_all()
        try:
            yield reader
        finally:
            with self.gate:
                with self.changed:
                    ours = self.reader is reader
                    if ours:
                        self.reader = None
                        self.changed.notify_all()
                if ours:
                    if self.viewer is None or self.jpeg_factory is not None:
                        self._close()
                    self._release_isp()
                    if 'camera_rc' in self.stats:
                        stats['camera_rc'] = self.stats['camera_rc']

    @contextmanager
    def preview(self):
        with self.gate:
            if self.viewer is not None:
                raise Busy()
            try:
                self._open(self.reader is None and self.jpeg_factory is not None)
            except BaseException:
                self._release_isp()
                raise
            with self.changed:
                viewer = self.viewer = _Preview(self)
        try:
            yield viewer
        finally:
            with self.gate:
                with self.changed:
                    if self.viewer is viewer:
                        self.viewer = None
                    viewer.frames.clear()
                    self.changed.notify_all()
                if self.reader is None:
                    self._close()
                    self._release_isp()

    def _receive(self, limit):
        try:
            data = self.source.recv(limit)
        except BlockingIOError:
            raise
        except OSError:
            self.failed = True
            self.changed.notify_all()
            raise
        if not 8 < len(data) <= LIMIT or (not self.jpeg and data.startswith(b'\xff\xd8', 8)):
            self.failed = True
            self.changed.notify_all()
            return b''
        if not self.jpeg and len(self.parameters.headers) < 2:
            self.parameters.packet(data[8:], 0, True)
        return data


class _Reader:
    def __init__(self, pool, since, h264, not_before):
        self.not_before = not_before
        self.pool, self.since = pool, since
        self.h264 = h264
        self.fileno = pool.source.fileno

    def recv(self, limit):
        pool = self.pool
        with pool.changed:
            if pool.reader is not self or pool.failed or pool.jpeg:
                return b''
            data = pool._receive(limit)
            if not pool.failed:
                if self.not_before and struct.unpack_from('<Q', data)[0] < self.not_before:
                    self.h264.headers.update(pool.parameters.headers)
                    raise BlockingIOError()
                viewer = pool.viewer
                if viewer is not None:
                    if len(viewer.frames) == 3:
                        viewer.dropped += len(viewer.frames)
                        viewer.frames.clear()
                        viewer.gap = True
                    viewer.frames.append(data)
                    pool.changed.notify_all()
            return data


class _Preview:
    def __init__(self, pool):
        self.pool = pool
        self.frames = deque()
        self.dropped = 0
        self.reset()
        self.h264.headers.update(pool.parameters.headers)

    def reset(self):
        self.dropped += len(self.frames)
        self.frames.clear()
        self.gap = False
        self.h264 = wire.Camera()
        self.since = time.monotonic_ns()

    def next(self, timeout):
        pool = self.pool
        deadline = time.monotonic() + timeout
        while True:
            with pool.changed:
                if pool.viewer is not self or pool.closed:
                    raise EOFError
                remain = deadline - time.monotonic()
                if remain <= 0:
                    return None
                source = pool.source
                version = pool.generation
                jpeg, h264 = pool.jpeg, self.h264
                data = None
                if source is None:
                    pass
                elif self.frames:
                    data = self.frames.popleft()
                    if self.gap:
                        h264.synced = self.gap = False
                        h264.headers.update(pool.parameters.headers)
                elif pool.reader is not None or (pool.jpeg_factory and not jpeg):
                    # AI owns this socket until it closes the H.264 process.
                    pool.changed.wait(remain)
                    continue
                elif pool.failed:
                    raise EOFError
            if source is None:
                # After AI leaves, let the browser thread reopen the ISP.
                # Never block voice fallback on starting local preview.
                if not pool.gate.acquire(timeout=remain):
                    return None
                try:
                    if pool.viewer is self and pool.source is None:
                        pool._open(pool.jpeg_factory is not None)
                finally:
                    pool.gate.release()
                continue
            if data is None:
                try:
                    ready = select.select([source], [], [], remain)[0]
                except (ValueError, OSError):
                    if version != pool.generation:
                        continue
                    raise
                with pool.changed:
                    if pool.viewer is not self:
                        raise EOFError
                    if not ready or version != pool.generation or pool.reader or self.frames:
                        continue
                    try:
                        data = pool._receive(LIMIT + 1)
                    except BlockingIOError:
                        continue
                    if pool.failed:
                        raise EOFError
            stamp = struct.unpack_from('<Q', data)[0]
            stale = stamp < self.since or time.monotonic_ns() - stamp > MAX_AGE_NS
            if jpeg:
                if stale or len(data) > 128*1024+8 or not data.startswith(b'\xff\xd8',8) or not data.endswith(b'\xff\xd9'):
                    self.dropped += 1
                    continue
                packet = b'\0'*9 + b'\2' + data[8:]
            else:
                packet = h264.packet(data[8:], 0, stale)
                if packet is None:
                    if stale:
                        self.dropped += 1
                    continue
            if version == pool.generation and len(packet) <= 192*1024 + 10:
                return stamp, packet
            self.dropped += 1
            h264.synced = False


def ai_state(status):
    state, mode = status.get('state'), status.get('mode')
    if state in ('off', 'error'):
        return 0
    if state in ('connecting', 'reconnecting', 'audio', 'video'):
        if mode == 'audio':
            return 1
        if mode == 'video':
            if state == 'video':
                return 3
            if status.get('warning') in ('camera', 'codec'):
                return 4
            return 2
    return 5


def _disconnected(connection):
    if not select.select([connection], [], [], 0)[0]:
        return False
    # A TLS control record may also wake select. Let OpenSSL consume it;
    # EOF or new application data ends this single-use, response-only stream.
    connection.setblocking(False)
    try:
        connection.recv(1)
        return True
    except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
        return False
    finally:
        connection.settimeout(1)


REPORT = '/run/easyduck-preview.json'


def _record(info, viewer, begin):
    # Only counters and relative durations. No client, URL, pixels or cookie.
    info.update(total_ms=round((time.monotonic()-begin)*1000),
                dropped=viewer.dropped if viewer is not None else 0)
    try:
        tmp = REPORT+'.tmp'
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd,'w') as out:
            json.dump(info, out)
        os.replace(tmp,REPORT)
    except (OSError, AttributeError):
        pass


def serve(handler):
    """One close-delimited HTTP response. Never retain an encoded frame on disk."""
    app = handler.server.app
    cookie = handler.headers.get('Cookie', '')
    connection = handler.connection
    handler.close_connection = True
    started = False
    viewer = None
    begin = time.monotonic()
    info = dict(frames=0, jpeg=0, h264=0, switches=0, max_gap_ms=0, end='open')
    try:
        with app.camera.preview() as viewer:
            connection.settimeout(1)
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 32*1024)
            now = time.monotonic()
            info['opened_ms'] = round((now-begin)*1000)
            last = None
            revision = app.camera.generation
            expires, check, heartbeat, log = now + 10, now, now, now
            while True:
                frame = viewer.next(.2)
                now = time.monotonic()
                if _disconnected(connection):
                    info['end'] = 'client'
                    return
                if now >= check:
                    if not app.accounts.valid(cookie):
                        info['end'] = 'expired'
                        if not started:
                            handler.reply({'error':'login'}, 401)
                        return
                    check = now + 1
                if revision != app.camera.generation:
                    revision = app.camera.generation
                    info['switches'] += 1
                    expires = now + 6
                if frame is None:
                    if now >= expires:
                        info['end'] = 'timeout'
                        break
                    if not started or now < heartbeat:
                        continue
                    stamp, key, payload = time.monotonic_ns(), 0, b''
                else:
                    stamp, packet = frame
                    key, payload = packet[9], memoryview(packet)[10:]
                    expires = now + 4
                if not started:
                    started = True
                    handler.send_response(200)
                    handler.send_header('Content-Type', 'application/octet-stream')
                    handler.send_header('Connection', 'close')
                    handler.end_headers()
                state = ai_state(app.live.snapshot())
                handler.wfile.write(struct.pack('>IBBHQ', len(payload), key, state, 0, stamp//1000))
                if payload:
                    handler.wfile.write(payload)
                    info['frames'] += 1
                    info['jpeg' if key == 2 else 'h264'] += 1
                    if last is None:
                        info['first_ms'] = round((now-begin)*1000)
                    else:
                        info['max_gap_ms'] = max(info['max_gap_ms'],round((now-last)*1000))
                    last = now
                if now >= log:
                    _record(info,viewer,begin)
                    log = now + 5
                heartbeat = now + .5
                frame = payload = packet = None
    except Busy:
        return handler.reply({'error':'busy'}, 409)
    except (OSError, EOFError, subprocess.SubprocessError, ValueError) as exc:
        info['end'] = type(exc).__name__
    finally:
        if viewer is not None:
            _record(info,viewer,begin)
    if not started:
        handler.reply({'error':'camera'}, 503)
