"""M2 conversation integration over the existing EasyDuck web connection."""

from collections import OrderedDict
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException
from http.cookies import CookieError, SimpleCookie
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import tempfile
import threading
import time
from urllib.request import urlopen

from deploy import k230d_camera
from deploy.emotion import perception
from deploy.emotion.host_client import PlannerClient
from deploy.emotion.state import EmotionState
from deploy.k230d_guard_core import Recorder, fault, number
from deploy.k230d_live import Live, LiveError
from deploy.k230d_trace import trace
from deploy.m2_media import make_media
from deploy.m2_voice_motion import VoiceMotion


class SetupSessions:
    """Validate the same-host setup cookie over the fixed loopback route."""

    def __init__(self, port):
        self.port = port
        self.lock = threading.Lock()
        self.cache = OrderedDict()

    @staticmethod
    def token(cookie):
        try:
            value = SimpleCookie(cookie).get('easyduck_setup')
        except (CookieError, ValueError, TypeError):
            return None
        return value.value if value and re.fullmatch(r'[A-Za-z0-9_-]{43}', value.value) else None

    def valid(self, cookie, *, fresh=False):
        token = self.token(cookie)
        if not token:
            return False
        now = time.monotonic()
        with self.lock:
            cached = self.cache.get(token)
            if not fresh and cached and cached[0] > now:
                return cached[1]
        conn = HTTPConnection('127.0.0.1', self.port, timeout=.5)
        try:
            conn.request('GET', '/api/session-check', headers={'Cookie': f'easyduck_setup={token}'})
            reply = conn.getresponse()
            valid = reply.status == 200 and json.loads(reply.read(128)).get('ok') is True
        except (OSError, HTTPException, AttributeError, ValueError):
            valid = False
        finally:
            conn.close()
        with self.lock:
            self.cache[token] = (time.monotonic() + .85, valid)
            self.cache.move_to_end(token)
            while len(self.cache) > 32:
                self.cache.popitem(last=False)
        return valid


class LocalEmotion:
    """In-process fallback shared with the K230D emotion planner."""

    def __init__(self):
        self.state = EmotionState()
        self.lock = threading.Lock()

    def plan(self, text, prior=None, commit=True):
        with self.lock:
            self.state.decay()
            plan = perception.analyze(text, prior if prior is not None else self.state.prior())
            fields = plan.as_dict()
            if commit:
                self.state.apply_plan(fields)
            return {'plan': fields, 'instruction': perception.plan_instruction(plan),
                    'hint': perception.speech_hint(plan), 'source': 'local'}

    def snapshot(self):
        with self.lock:
            self.state.decay()
            return {'ok': True, 'state': self.state.snapshot()}


class GuardView:
    """Adapt only the current gateway's already available timestamps and state."""

    def __init__(self, gateway):
        self.gateway = gateway

    @property
    def sid(self):
        return self.gateway.generation or 0

    @property
    def pid(self):
        conn = self.gateway.rpc.sock
        if conn is not None:
            try:
                return struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]
            except (OSError, AttributeError, struct.error):
                pass
        return None

    @property
    def last(self):
        return self.gateway.heartbeat

    @property
    def last_pong(self):
        return self.gateway.last_pong

    @property
    def last_local(self):
        return self.gateway.snapshot.received

    @property
    def active(self):
        return bool(self.gateway.owner and self.gateway.control.get('ready') and
                    self.gateway.control.get('owner') == 'web')

    @property
    def started(self):
        return bool(self.gateway.snapshot.state.get('enabled'))


class Conversation:
    def __init__(self, gateway, state_dir=None, *, media_factory=make_media):
        state = Path(state_dir or '/var/lib/easyduck/conversation')
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        if state.is_symlink() or stat.S_IMODE(state.stat().st_mode) != 0o700:
            raise OSError('Conversation state directory is not private')
        self.accounts = SetupSessions(int(os.environ.get('EASYDUCK_SETUP_PORT', 80)))
        self.audio, self.camera = media_factory()
        self.guard = Recorder(Path('/run/easyduck-m2-guard.jsonl'), archive=None)
        self.drive = GuardView(gateway)
        self.motion = VoiceMotion(gateway, self.guard.emit)
        self.emotion = LocalEmotion()
        self.planner_url = os.environ.get('EASYDUCK_EMOTION_URL', '').strip().rstrip('/') or None
        self.emotion_path = state / 'emotion-enabled'
        try:
            self.emotion_enabled = self.emotion_path.read_text(encoding='ascii') == '1\n'
        except (OSError, UnicodeError):
            self.emotion_enabled = False
        self.planner = PlannerClient(self.planner_url) if self.planner_url else self.emotion
        self.live = Live(self.audio, self.motion.speech, state / 'conversation.key', self.motion.status,
                         settings_path=state / 'conversation-settings.json', head_gesture=self.motion.gesture,
                         persona_path=state / 'emotion-persona.json',
                         camera_pool=self.camera)
        self.live.planner = self.planner if self.emotion_enabled else None
        self.guard.start(self)
        trace.folder = state / 'records'
        trace.bind(lambda: self.motion)
        self.motion.start()
        self.lock = threading.Lock()
        self.peer = None
        self.stop = threading.Event()
        self.worker = threading.Thread(target=self.watch_session, name='conversation-session', daemon=True)
        self.worker.start()

    def watch_session(self):
        while not self.stop.wait(1):
            with self.lock:
                peer = self.peer
                if not peer:
                    continue
                if self.live.snapshot()['state'] in ('off', 'error'):
                    self.peer = None
                    self.motion.bind(None)
                    continue
            if not self.accounts.valid(peer):
                with self.lock:
                    if self.peer == peer:
                        self.motion.bind(None)
                        self.live.shutdown(wait=False)
                        self.peer = None

    def request(self, data, client, cookie):
        mode = data.get('mode')
        with self.lock:
            starting = mode in ('audio', 'video')
            if starting and self.live.snapshot()['state'] in ('off', 'error'):
                self.motion.bind(client)
                try:
                    result = self.live.request(data)
                except BaseException:
                    self.motion.bind(None)
                    raise
                self.peer = cookie
            else:
                result = self.live.request(data)
                if mode == 'off':
                    self.motion.bind(None)
                    self.peer = None
            self.guard.emit(0, 'conversation_request', mode=mode if mode in (
                'audio', 'video', 'off', 'forget', 'interrupt') else 'settings')
        return result

    def emotion_status(self):
        if not self.emotion_enabled:
            return {'ok': True, 'enabled': False}
        if not self.planner_url:
            return {**self.emotion.snapshot(), 'enabled': True}
        try:
            with urlopen(self.planner_url + '/v1/state?user_id=default', timeout=.6) as reply:
                data = json.loads(reply.read(65536))
                return {'ok': True, 'enabled': True, 'state': data['state']}
        except (OSError, ValueError, TypeError, KeyError):
            return {'ok': False, 'enabled': True, 'error': 'unavailable'}

    def set_emotion(self, value):
        if set(value) != {'enabled'} or type(value['enabled']) is not bool:
            raise ValueError('invalid')
        with self.lock:
            if self.live.snapshot()['state'] not in ('off', 'error'):
                raise LiveError('busy')
            with tempfile.NamedTemporaryFile(mode='w', dir=self.emotion_path.parent,
                                             encoding='ascii', delete=False) as stream:
                temporary = Path(stream.name)
                try:
                    stream.write('1\n' if value['enabled'] else '0\n')
                    stream.flush()
                    os.fsync(stream.fileno())
                    os.replace(temporary, self.emotion_path)
                finally:
                    temporary.unlink(missing_ok=True)
            self.emotion_enabled = value['enabled']
            self.live.planner = self.planner if self.emotion_enabled else None
        return self.emotion_status()

    def diagnostics(self):
        health = self.drive.gateway.snapshot.health
        pose = health.get('k230d_last_pose')
        return {'turns': self.live.recent_timings(), 'guard_dropped': self.guard.lost,
                'guard_errors': self.guard.errors, 'guard_samples': self.guard.samples,
                'motion_available': self.motion.started,
                'torque_off': fault(health.get('torque_off_reason')),
                'stand_pose_ms': number(pose.get('elapsed_us')) / 1000
                if isinstance(pose, dict) and number(pose.get('elapsed_us')) is not None else None}

    def preview(self, handler):
        if self.camera is None or not self.camera.available():
            return handler.reply({'error': 'camera'}, 503)
        return k230d_camera.serve(handler)

    @contextmanager
    def local_preview(self):
        if self.camera is None or not self.camera.available():
            raise OSError('Camera unavailable')
        stream_occupied = ('connecting', 'reconnecting', 'video')
        if self.live.snapshot()['state'] in stream_occupied:
            raise OSError('Camera in use')
        try:
            with self.camera.preview() as preview:
                def jpeg_frames():
                    while self.live.snapshot()['state'] not in stream_occupied:
                        frame = preview.next(1)
                        if frame is None:
                            raise OSError('Camera frame timed out')
                        _, packet = frame
                        if packet[9] != 2:
                            raise OSError('Camera in use')
                        yield packet[10:]
                yield jpeg_frames()
        except k230d_camera.Busy:
            raise OSError('Camera in use') from None

    def close(self):
        self.stop.set()
        self.worker.join(.7)
        self.motion.close()
        self.live.shutdown()
        if self.camera:
            self.camera.shutdown()
        self.audio.shutdown()
        self.guard.close()
