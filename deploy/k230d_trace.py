"""Bounded, local B+ call history. Producers never touch storage or the robot."""
from collections import deque
import json
import math
import os
from pathlib import Path
import re
import threading
import time

# Keep the directory outside web assets and the factory program allowlist.
ROOT = Path(__file__).resolve().parents[1] / 'bplus-records'
PRIVATE = re.compile(r'(?i)(?:sk-[\w-]{8,}|bearer\s+\S+|api[\s_-]*key|access[\s_-]*token|'
                     r'password|passphrase|密钥|密码|口令|验证码|令牌|(?:wifi|wi-fi)\s*[:：=])')
BAD_KEY = re.compile(r'(?i)(?:api.?key|cookie|token|secret|password|authorization|credential|pcm|raw_audio)')
MAX_BYTES = 1024 * 1024
MAX_FILES = 4

def _filter(v):
    if isinstance(v, str):
        v = v[:1536]
        return '[redacted]' if PRIVATE.search(v) else v
    if isinstance(v, dict):
        return {key: _filter(x) for key, x in v.items()
                if isinstance(key, str) and not BAD_KEY.search(key)}
    if isinstance(v, (list, tuple)):
        return [_filter(x) for x in v[:24]]
    if isinstance(v, float):
        return round(v, 4) if math.isfinite(v) else None
    return v if type(v) in (int, bool) else None

def _ms():
    return time.monotonic_ns() // 1_000_000

def _deg(v):
    return [round(math.degrees(a), 2) for a in v] if v else []

class CallTrace:
    def __init__(self, folder=ROOT):
        self.folder = Path(folder)
        self.sid = None
        self._input = deque(maxlen=384)
        self._wake = threading.Event()
        self._source = None
        self._dropped = self._errors = 0
        self._stamp = self._stream = None
        self._bytes = 0
        self._worker = None

    def bind(self, source):
        # One passive consumer, asleep when no voice call is running.
        self._source = source
        if self._worker is None:
            self._worker = threading.Thread(name='reply-history', target=self._run, daemon=True)
            self._worker.start()

    def begin(self):
        self.sid = '%x-%x' % (time.time_ns(), time.monotonic_ns())
        self.emit('start', v=1, wall_ms=time.time_ns() // 1_000_000,
                  axes=['neck','pitch','yaw','roll','mouth'])
        self._wake.set()

    def emit(self, kind, **fields):
        sid = self.sid
        if sid is None:
            return
        if len(self._input) == self._input.maxlen:
            self._dropped += 1
        self._input.append((sid, _ms(), kind, fields))

    def end(self):
        self.emit('end', dropped=self._dropped, errors=self._errors)
        self.sid = None
        self._wake.set()

    def _open(self):
        self.folder.mkdir(mode=0o700, exist_ok=True)
        if self.folder.is_symlink():
            raise OSError('invalid history directory')
        os.chmod(self.folder, 0o700)
        dst = self.folder / 'chat.jsonl'
        size = dst.stat().st_size if dst.is_file() else 0
        if size >= MAX_BYTES:
            for n in reversed(range(MAX_FILES-1)):
                src = self.folder / ('chat.%s.jsonl' % n) if n else dst
                if src.is_file():
                    os.replace(src, self.folder / ('chat.%s.jsonl' % (n+1)))
            size = 0
        flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0)
        self._stream = os.fdopen(os.open(dst, flags, 0o600), 'ab', buffering=8192)
        self._bytes = size

    def _close(self):
        f, self._stream = self._stream, None
        if f is not None:
            try:
                f.close()
            except OSError:
                self._errors += 1

    def _write(self, sid, stamp, event, fields):
        if self._stream is None:
            self._open()
        data = dict(sid=sid, ms=stamp, ev=event, data=_filter(fields))
        line = (json.dumps(data, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
                + '\n').encode('utf-8', 'replace')
        self._stream.write(line)
        self._bytes += len(line)
        if self._bytes >= MAX_BYTES:
            self._close()

    def _motion(self, sid):
        # No serial I/O and no new RPC. Every sample below comes from the
        # existing robotd subscriber. Never label an expired target as feedback.
        drive = self._source()
        now = _ms()
        reason = 'unowned'
        if drive and drive.started and not drive.stopping.is_set():
            v = drive.gateway.snapshot.view()
            age, s = v.get('state_age_s'), v.get('state') or {}
            joints, goals = s.get('joints') or [], s.get('targets') or []
            t = s.get('t')
            reason = 'unavailable'
            if (not v.get('connection_error') and t is not None and len(joints) >= 10
                    and age is not None and 0 <= age <= .30):
                stamp = (sid, id(drive), t)
                if self._stamp == stamp:
                    return
                self._stamp = stamp
                loop, move, safe = (s.get(k) or {} for k in ('loop','move','safety'))
                self._write(sid, now, 'feedback', dict(
                    measured_ms=now-round(age*1000), age_ms=round(age*1000), t=t,
                    deg=_deg(joints[5:10]), target_deg=_deg(goals[5:10]),
                    manual=any(s.get('head') or ()), move=move.get('requested'),
                    applied=move.get('applied'), policy=s.get('policy'), enabled=s.get('enabled'),
                    fallen=safe.get('fallen'), limp=safe.get('limp'),
                    hz=loop.get('hz'), missed=loop.get('missed')))
                return
        if self._stamp != (sid,reason):
            self._stamp = (sid,reason)
            self._write(sid,now,'no_feedback',dict(reason=reason))

    def _run(self):
        next_flush = 0
        while True:
            if self.sid is None and not self._input:
                self._close()
                self._wake.wait()
                self._wake.clear()
            try:
                for _ in range(48):
                    if not self._input:
                        break
                    self._write(*self._input.popleft())
                sid = self.sid
                if sid is not None:
                    self._motion(sid)
                if self._stream is not None and time.monotonic() >= next_flush:
                    self._stream.flush()
                    next_flush = time.monotonic() + .6
            except Exception:
                # Storage may be unavailable. Telemetry cannot interrupt control.
                self._errors += 1
                self._close()
                time.sleep(.30)
            if self.sid is not None:
                time.sleep(.05)

trace = CallTrace()
