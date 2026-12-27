"""MOSS-Live 1.1 wire format. No devices, persistent storage or editable endpoint."""
import base64
from collections import deque
import hashlib
import json
import os
import re
import socket
import ssl
import struct
import time

HOST = 'api.mosi.cn'
PATH = '/v1/realtime?model=moss-live-1.1'
LIMIT = 512 * 1024
MAGIC = b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11'


class LiveError(Exception):
    """Only fixed public status codes cross the HTTP boundary."""


def valid_key(key):
    return isinstance(key, str) and re.fullmatch(r'[\x21-\x7e]{12,512}', key) is not None


def frame(kind, raw):
    """RFC 6455 client frames must have a fresh mask, even over TLS."""
    size = len(raw)
    if size > LIMIT or (kind >= 8 and size > 125):
        raise LiveError('protocol')
    length = (bytes([128 + size]) if size < 126 else
              struct.pack('!BH', 254, size) if size < 65536 else
              struct.pack('!BQ', 255, size))
    key = os.urandom(4)
    mask = (key * ((size + 3) // 4))[:size]
    data = int.from_bytes(raw, 'little') ^ int.from_bytes(mask, 'little')
    return bytes([128 + kind]) + length + key + data.to_bytes(size, 'little')


class WebSocket:
    """One owner, bounded queues. Slow uplinks shed video before microphone data."""
    def __init__(self, sock):
        self.sock = sock
        self.rx = bytearray()
        self.parts = bytearray()
        self.kind = None
        self.tx = deque()
        self.pending = 0
        self.last_rx = self.ping = time.monotonic()

    def handshake(self, key):
        if not valid_key(key):
            raise LiveError('key')
        nonce = base64.b64encode(os.urandom(16))
        request = (f'GET {PATH} HTTP/1.1\r\nHost: {HOST}\r\n'
                   'Upgrade: websocket\r\nConnection: Upgrade\r\n'
                   'Sec-WebSocket-Version: 13\r\n'
                   f'Sec-WebSocket-Key: {nonce.decode()}\r\n'
                   f'Authorization: Bearer {key}\r\n\r\n')
        self.sock.sendall(request.encode('ascii'))
        end = time.monotonic() + 7
        while b'\r\n\r\n' not in self.rx:
            if len(self.rx) >= 16384 or time.monotonic() > end:
                raise LiveError('handshake')
            self.read()
        head, _, self.rx = self.rx.partition(b'\r\n\r\n')
        first, *lines = bytes(head).split(b'\r\n')
        status = first.split()[1:2]
        if status in ([b'401'], [b'403']):
            raise LiveError('key')
        if status == [b'429']:
            raise LiveError('capacity')
        fields = {k.lower(): v.strip() for k, _, v in (line.partition(b':') for line in lines)}
        expected = base64.b64encode(hashlib.sha1(nonce + MAGIC).digest())
        if (status != [b'101'] or fields.get(b'sec-websocket-accept') != expected or
                fields.get(b'upgrade', b'').lower() != b'websocket' or
                b'upgrade' not in (v.strip() for v in fields.get(b'connection', b'').lower().split(b',')) or
                b'sec-websocket-extensions' in fields):
            raise LiveError('handshake')
        self.sock.setblocking(False)

    def queue(self, kind, raw):
        packet = frame(kind, raw)
        if self.pending + len(packet) > 192 * 1024:
            raise ConnectionError('uplink')
        self.tx.append(packet)
        self.pending += len(packet)

    def event(self, action, **data):
        self.queue(1, json.dumps(dict(action=action, **data), separators=(',', ':')).encode())

    def flush(self):
        while self.tx:
            try:
                count = self.sock.send(self.tx[0])
            except (ssl.SSLWantWriteError, ssl.SSLWantReadError, BlockingIOError):
                return
            if not count:
                raise ConnectionError('closed')
            self.pending -= count
            if count < len(self.tx[0]):
                self.tx[0] = self.tx[0][count:]
                return
            self.tx.popleft()

    def read(self):
        try:
            data = self.sock.recv(16384)
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
            return
        if not data:
            raise ConnectionError('closed')
        self.rx.extend(data)
        self.last_rx = time.monotonic()

    def messages(self):
        while len(self.rx) >= 2:
            first, size = self.rx[:2]
            kind, final = first & 15, first & 128
            if first & 112 or size & 128 or kind not in (0, 1, 2, 8, 9, 10):
                raise LiveError('protocol')
            start = 2 if size < 126 else 4 if size == 126 else 10
            if len(self.rx) < start:
                break
            if start > 2:
                size = int.from_bytes(self.rx[2:start], 'big')
            if size > LIMIT or (kind >= 8 and (not final or size > 125)):
                raise LiveError('protocol')
            if len(self.rx) < start + size:
                break
            body = bytes(self.rx[start:start + size])
            del self.rx[:start + size]
            if kind == 8:
                raise ConnectionError('closed')
            if kind == 9:
                self.queue(10, body)
            if kind >= 8:
                continue
            if (kind == 0) != (self.kind is not None) or len(self.parts) + size > LIMIT:
                raise LiveError('protocol')
            self.kind = kind or self.kind
            self.parts.extend(body)
            if final:
                message = bytes(self.parts)
                opcode, self.kind = self.kind, None
                self.parts.clear()
                if opcode == 2:
                    yield message
                else:
                    obj = json.loads(message.decode('utf-8'))
                    if not isinstance(obj, dict):
                        raise LiveError('protocol')
                    yield obj

    def heartbeat(self, now):
        if now - self.last_rx > 25:
            raise ConnectionError('timeout')
        if now - self.ping > 10:
            self.queue(9, b'')
            self.ping = now


def connect(key, ca):
    context = ssl.create_default_context(cafile=str(ca))
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    with socket.create_connection((HOST, 443), timeout=5) as plain:
        sock = context.wrap_socket(plain, server_hostname=HOST)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 16384)
        ws = WebSocket(sock)
        ws.handshake(key)
        return ws
    except BaseException:
        sock.close()
        raise


class OpusInput:
    """One 16 kHz mono encoder per connection. Keep capture and AEC in PCM."""
    def __init__(self):
        import ctypes as c
        lib = c.CDLL('libopus.so.0')
        lib.opus_encoder_get_size.argtypes = [c.c_int]
        lib.opus_encoder_init.argtypes = [c.c_void_p, c.c_int, c.c_int, c.c_int]
        lib.opus_encoder_ctl.argtypes = [c.c_void_p, c.c_int]
        lib.opus_encode.argtypes = [c.c_void_p, c.c_void_p, c.c_int, c.c_void_p, c.c_int]
        size = lib.opus_encoder_get_size(1)
        if size <= 0 or size > 1024*1024:
            raise LiveError('media')
        self.state = c.create_string_buffer(size)
        self.buf = c.create_string_buffer(1276)
        # OPUS_APPLICATION_VOIP, OPUS_SET_BITRATE and OPUS_SET_COMPLEXITY.
        if (lib.opus_encoder_init(self.state, 16000, 1, 2048) or
                lib.opus_encoder_ctl(self.state, 4002, c.c_int(24000)) or
                lib.opus_encoder_ctl(self.state, 4010, c.c_int(4))):
            raise LiveError('media')
        self.lib = lib
        self.prev = None

    def push(self, pcm):
        if len(pcm) != 640:
            raise LiveError('media')
        n = self.lib.opus_encode(self.state, pcm, 320, self.buf, len(self.buf))
        if not 0 < n <= len(self.buf):
            raise LiveError('media')
        block = self.buf[:n]
        if self.prev is None:
            self.prev = block
            return None
        first, self.prev = self.prev, None
        # MLD1 uses a little-endian count and big-endian packet sizes.
        return b'MLD1\x02\x00' + struct.pack('!HH', len(first), n) + first + block


def input_encoder():
    try:
        return OpusInput()
    except (ImportError, AttributeError, OSError, LiveError):
        return None


def configure(ws, video, encoder=None):
    capture = (dict(format='opus', sample_rate=16000, bitrate=24000) if encoder is not None
               else dict(format='pcm16'))
    cfg = dict(input_audio=capture,
               output_audio=dict(format='pcm16', sample_rate=16000), playback='client')
    if video:
        ws.event('media.mode', binary_protocol='tagged-v1')
        cfg['video'] = {'stream': dict(codecs=['h264'], fps=10, bitrate_kbps=400,
                                      keyframe_interval_ms=2000, max_long_side=640)}
    ws.event('media.configure', **cfg)


def check_media(data, encoder=None):
    if data.get('error'):
        raise LiveError('media')
    for name in ('input_audio', 'output_audio'):
        stream = data.get(name) or {}
        if stream.get('channels', 1) != 1 or stream.get('sample_rate') != 16000:
            raise LiveError('media')
        if name == 'input_audio' and encoder is not None and stream.get('format') == 'opus':
            if stream.get('framing', 'mld1') != 'mld1':
                raise LiveError('media')
        elif stream.get('format') != 'pcm16':
            raise LiveError('media')
    stream = (data.get('video') or {}).get('stream') or {}
    return (stream.get('codec') == 'h264' and stream.get('max_long_side', 640) >= 640
            and stream.get('fps', 10) >= 10 and stream.get('bitrate_kbps', 400) >= 400)


class Camera:
    """MVX may deliver SPS and PPS separately. Resume only on a complete IDR."""
    def __init__(self):
        self.headers = {}
        self.synced = False

    def packet(self, access_unit, samples, congested):
        slices = []
        key = False
        for nal in re.split(b'\x00\x00\x00?\x01', access_unit)[1:]:
            if not nal:
                continue
            kind = nal[0] & 31
            if kind in (7, 8):
                self.headers[kind] = nal
            elif kind in (1, 5):
                key |= kind == 5
                slices.append(nal)
        if congested:
            self.synced = False
        if not slices or congested:
            return None
        if key:
            if len(self.headers) != 2:
                return None
            slices[:0] = [self.headers[7], self.headers[8]]
            self.synced = True
        if self.synced:
            return struct.pack('<BQB', 5, samples, key) + b''.join(
                b'\0\0\0\1' + nal for nal in slices)
        return None
