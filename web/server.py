#!/usr/bin/env python3
"""XGO web controls over robotd IPC with optional USB camera preview."""
from __future__ import annotations

import argparse
import base64
from collections import deque
import hashlib
import json
import os
import math
from pathlib import Path
import sys as _network_sys
_network_root = Path(__file__).resolve().parents[1]
if not (_network_root / 'deploy/network_routes.py').is_file(): _network_root = _network_root.parent
_network_sys.path.insert(0, str(_network_root))
from deploy.local_auth import Auth, default_user
from deploy.network_routes import addresses as network_addresses, client_script as navigation_client
import signal
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs

try:
    from .intercom import Intercom, IntercomError, PACKET
    from .usb_camera import capture_frames
except ImportError:
    from intercom import Intercom, IntercomError, PACKET
    from usb_camera import capture_frames

IDS = [20, 21, 22, 23, 24, 30, 31, 32, 33, 34, 10, 11, 12, 13, 14]
HEAD_KEYS = ('neck_pitch', 'head_pitch', 'head_yaw', 'head_roll')
ASSETS = Path(__file__).resolve().parent / 'assets'
LED_SETTINGS = Path('/var/lib/easyduck/battery-led/settings.json')
LED_SERVICE = Path('/etc/systemd/system/easyduck-battery-led.service')
LED_STATUS = Path('/run/easyduck-battery-led/status.json')


def load_led_settings():
    try:
        settings = json.loads(LED_SETTINGS.read_text())
    except (OSError, ValueError):
        settings = {}
    if not isinstance(settings, dict):
        settings = {}
    brightness = settings.get('brightness', 70)
    if type(brightness) is not int or not 1 <= brightness <= 100:
        brightness = 70
    speed = settings.get('speed', 5)
    if type(speed) is not int or not 1 <= speed <= 5:
        speed = 5
    return {'enabled': settings.get('enabled') is not False, 'brightness': brightness, 'speed': speed}


def save_led_settings(settings):
    LED_SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=LED_SETTINGS.parent, delete=False) as stream:
        path = Path(stream.name)
        try:
            json.dump(settings, stream)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(path, LED_SETTINGS)
        finally:
            path.unlink(missing_ok=True)


class ApiError(Exception):
    def __init__(self, detail, status=400):
        super().__init__(detail)
        self.status = status


def dumps(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


class Rpc:
    """Newline JSON-RPC, a dedicated request connection, no action retries."""
    def __init__(self, path):
        self.path, self.seq = path, 0
        self.lock = threading.Lock()
        self.sock = self.reader = None

    def close(self):
        if self.reader is not None:
            self.reader.close()
        if self.sock is not None:
            self.sock.close()
        self.sock = self.reader = None

    def call(self, method, params=None):
        with self.lock:
            return self._exchange(method, params)

    def hint(self, method, params):
        """A speech hint may use an idle, already authenticated control socket."""
        if not self.lock.acquire(blocking=False):
            return None
        try:
            sock = self.sock
            if sock is None:
                return None
            sock.settimeout(.035)
            try:
                result = self._exchange(method, params)
                return True if result is None else result
            except ApiError:
                return None
            finally:
                if self.sock is sock:
                    sock.settimeout(2)
        finally:
            self.lock.release()

    def _exchange(self, method, params):
        try:
            if self.sock is None:
                self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self.sock.settimeout(2)
                self.sock.connect(self.path)
                self.reader = self.sock.makefile('rb')
            self.seq += 1
            self.sock.sendall((dumps(dict(jsonrpc='2.0', id=self.seq, method=method,
                                         params=params or {})) + '\n').encode())
            line = self.reader.readline(1024 * 1024)
            if not line or not line.endswith(b'\n'):
                raise OSError('robotd回复中断或过长')
            answer = json.loads(line)
            if answer.get('id') != self.seq:
                raise OSError('robotd回复ID不匹配')
            if 'error' in answer:
                raise ApiError(answer['error'].get('message', 'robotd拒绝请求'), 409)
            result = answer.get('result')
            if isinstance(result, dict) and result.get('accepted') is False:
                raise ApiError(result.get('reason') or 'robotd拒绝请求', 409)
            return result
        except (OSError, ValueError) as exc:
            self.close()
            raise ApiError(f'robotd通信失败：{exc}；没有自动重发动作', 503) from exc


class Snapshot:
    def __init__(self):
        self.lock = threading.Lock()
        self.state, self.models, self.health = {}, {}, {}
        self.received, self.error, self.log = 0.0, '', ''
        self.times = deque(maxlen=100)

    def update(self, state):
        with self.lock:
            self.state = state
            self.received = time.monotonic()
            self.times.append(self.received)
            self.error = ''

    def view(self):
        with self.lock:
            age = time.monotonic() - self.received if self.received else None
            hz = ((len(self.times) - 1) / (self.times[-1] - self.times[0])
                  if len(self.times) > 1 and self.times[-1] > self.times[0] else None)
            return dict(state=self.state, models=self.models, health=self.health,
                        state_age_s=age, received_hz=hz, connection_error=self.error,
                        recent_log=self.log, ids=IDS)


CALIBRATION = '/etc/robot/visual_calibration.json'
ROBOTD = '/opt/robot/daemon/bin/robotd'
# robotd builds known to load the web calibration at startup (same list as the calibration page).
CALIBRATION_READERS = {'6cddf3a2b0bcbbc71dc783fb1b0312849d2f69b5bb223090414cac309827f1d2',
                       '99bcb02b2bea293159b94ea0cd7bee971497057cf2b9bd749d7a9592ca6a6eff'}
CALIBRATION_MARKER = b'cannot read visual calibration'


class CalibrationStatus:
    """Infers whether robotd runs with the saved web calibration; files and systemd only, no IPC."""
    def __init__(self, ttl=2.0):
        self.lock, self.ttl = threading.Lock(), ttl
        self.cached, self.cached_at, self.binaries = None, 0.0, {}

    def binary(self, path):
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size, st.st_ino)
        if key not in self.binaries:
            data = Path(path).read_bytes()
            sha = hashlib.sha256(data).hexdigest()
            self.binaries = {key: (sha, sha in CALIBRATION_READERS or CALIBRATION_MARKER in data)}
        return self.binaries[key]

    def read(self):
        out = dict(state='unknown', file_sha256=None, saved_at=None, file_mtime=None,
                   robotd_pid=None, robotd_started=None, robotd_sha256=None, robotd_reads=None,
                   inferred=True, error='')
        try:
            data = Path(CALIBRATION).read_bytes()
            out['file_sha256'] = hashlib.sha256(data).hexdigest()[:8]
            out['file_mtime'] = os.stat(CALIBRATION).st_mtime
            out['saved_at'] = json.loads(data).get('saved_at')
        except (OSError, ValueError, AttributeError) as exc:
            out['error'] = f'标定文件不可读：{exc}'
        try:
            r = subprocess.run(['systemctl', 'show', 'robotd', '-p', 'MainPID', '-p', 'ExecMainStartTimestampMonotonic'],
                               capture_output=True, text=True, timeout=2)
            props = dict(line.split('=', 1) for line in r.stdout.splitlines() if '=' in line)
            pid = int(props.get('MainPID') or 0)
            mono = int(props.get('ExecMainStartTimestampMonotonic') or 0)
            if pid > 0:
                out['robotd_pid'] = pid
                # The board's RTC is wrong until NTP syncs, so systemd's wall-clock start time can be
                # months off after a boot. Rebase the monotonic start onto the current wall clock.
                out['robotd_started'] = time.time() - (time.monotonic() - mono / 1e6) if mono else None
                # Hash the running image; fall back to the installed path if /proc is unreadable.
                try:
                    sha, reads = self.binary(f'/proc/{pid}/exe')
                except OSError:
                    sha, reads = self.binary(ROBOTD)
                out['robotd_sha256'], out['robotd_reads'] = sha, reads
            else:
                out['error'] = out['error'] or 'robotd未运行'
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            out['error'] = out['error'] or f'无法读取robotd信息：{exc}'
        if out['robotd_reads'] is False:
            out['state'] = 'unsupported'
        elif out['robotd_reads'] and out['file_mtime'] is not None and out['robotd_started'] is not None:
            out['state'] = 'applied' if out['file_mtime'] < out['robotd_started'] else 'pending_restart'
        return out

    def view(self):
        with self.lock:
            now = time.monotonic()
            if self.cached is None or now - self.cached_at > self.ttl:
                self.cached, self.cached_at = self.read(), now
            return dict(self.cached)


def padd_active():
    # padd 常驻运行不等于手柄已连接；以 robotctl 的真实连接状态为准。
    try:
        result = subprocess.run(
            ['/opt/robot/daemon/current/bin/robotctl', 'pad', 'status'],
            capture_output=True, text=True, timeout=1,
        )
        if result.returncode:
            raise ApiError('无法确认手柄连接状态，请检查robotctl', 503)
        return any(
            line.strip().lower().startswith('pad ') and
            ' connected' in line.strip().lower() and
            'not connected' not in line.strip().lower()
            for line in result.stdout.splitlines()
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ApiError(f'无法确认手柄连接状态：{exc}', 503) from exc


def vector(value, limits):
    if not isinstance(value, list) or len(value) != len(limits):
        raise ApiError('指令维数不正确')
    if any(isinstance(v, bool) or not isinstance(v, (float, int)) or
           not math.isfinite(v) or abs(v) > limit for v, limit in zip(value, limits)):
        raise ApiError('指令不是有效数值或超出原版网页范围')
    return value


class Gateway:
    """Web input adapter; robotd owns arbitration and connection-loss handling."""
    def __init__(self, rpc, snapshot, pad_check=padd_active, clock=time.monotonic, *, timely=False):
        self.rpc, self.snapshot = rpc, snapshot
        self.timely = timely
        self.calibration = CalibrationStatus()
        self.pad_check, self.clock = pad_check, clock
        self.lock = threading.RLock()
        self.owner, self.heartbeat = None, 0.0
        self.mode = 'robotd'
        self.command = [0.0] * 3
        self.head = [0.0] * 4
        self.mouth = 0.0
        self.vocal = 0.0
        self.last_error, self.last_request = '', None
        self.session, self.session_at = None, 0.0
        self.control = {}
        self.generation = None
        self.neutral = True
        self.preference = 'auto'
        self.connection_token = None
        self.last_pong = 0.0
        self.control_error = (None, '')
        self.command_order = (None, 0)

    def poll_control(self, rpc):
        current = self.control
        try:
            control = rpc.call('robot.control.status')
            error = ''
        except ApiError as exc:
            legacy = 'unknown method' in str(exc)
            control = self.local_control() if legacy else {}
            error = '' if legacy else str(exc)
        # A heartbeat or action may already have refreshed ownership during this read.
        with self.lock:
            if self.control is current:
                if not error:
                    self.update_control(control)
                self.control_error = (self.control, error)

    def open_connection(self, client, token):
        with self.lock:
            if not self.presence(client, self.neutral):
                return False
            self.connection_token = token
            self.last_pong = 0.0
            return True

    def connection_alive(self, client, token):
        """Native WebSocket pong renews presence even when page timers are suspended."""
        with self.lock:
            if self.connection_token is not token or self.session != client:
                return False
            if not self.presence(client, self.neutral):
                return False
            self.last_pong = self.clock()
            if (self.owner == client and self.control.get('owner') == 'web'
                    and self.control.get('ready') and self.clock()-self.heartbeat > .2):
                self.stop_vocal()
                # Preserve policy/recovery, but never replay a stale walking velocity.
                self.rpc.call('robot.xgo.command',
                    {'twist':[0.0]*3, 'head':[0.0]*4 if self.timely else self.head,
                     'mouth':0.0 if self.timely else self.mouth/30})
                self.command = [0.0]*3
                if self.timely:
                    self.head, self.mouth = [0.0]*4, 0.0
            return True

    def stop_vocal(self):
        if self.vocal:
            self.rpc.call("robot.sound", {"tag":"wheee", "hold":False, "volume":0})
            self.vocal = 0.0
            self.mouth = 0.0

    def close_connection(self, client, token):
        with self.lock:
            if self.connection_token is token:
                self.connection_token = None
                self.request('release', {}, client)

    def local_control(self):
        """Fallback arbitration for robotd builds without robot.control.* IPC."""
        pad = self.pad_check()
        owner = 'web' if self.owner is not None else ('pad' if pad else None)
        return {'owner': owner, 'ready': owner == 'web',
                'generation': self.generation or 0, 'pad_connected': pad,
                'preference': self.preference,
                'reason': 'pad_connected' if pad else 'no_pad',
                'web_connected': self.owner is not None}

    def update_control(self, value):
        if self.generation is not None and value.get('generation') != self.generation:
            self.vocal = 0.0
            self.owner = None
            self.mode = 'robotd'
            self.command, self.head, self.mouth = [0.0]*3, [0.0]*4, 0.0
        self.generation = value.get('generation')
        self.control = value
        return value

    def presence(self, client, neutral, claim=False):
        if not client or len(client)>80:
            raise ApiError('控制页面标识无效，请刷新页面')
        now = self.clock()
        if self.session and self.session != client:
            if not claim and now-self.session_at <= 1:
                return False
            try:
                self.rpc.call('robot.control.heartbeat', {'source':'web','connected':False,'neutral':True})
            except ApiError:
                pass
            self.owner = None
            self.mode = 'robotd'
        self.session, self.session_at, self.neutral = client, now, neutral
        try:
            self.update_control(self.rpc.call('robot.control.heartbeat',
                {'source':'web','connected':True,'neutral':neutral}))
        except ApiError as exc:
            if 'unknown method' not in str(exc):
                raise
            self.control = self.local_control()
        return True

    def request(self, route, body, client, sequence=None):
        if not isinstance(body, dict):
            raise ApiError('需要JSON对象')
        with self.lock:
            if route == 'release':
                if client == self.session:
                    self.stop_vocal()
                    try:
                        self.update_control(self.rpc.call('robot.control.heartbeat',
                            {'source':'web','connected':False,'neutral':True}))
                    except ApiError as exc:
                        if 'unknown method' not in str(exc):
                            raise
                        self.control = self.local_control()
                    self.session, self.owner = None, None
                    self.connection_token = None
                    self.mode = 'robotd'
                return {'ok':True}
            if route == 'control':
                preference = body.get('preference')
                if set(body) != {'preference'} or preference not in ('web','auto'):
                    raise ApiError('未知控制入口')
                if not self.presence(client, self.neutral, claim=preference=='web'):
                    raise ApiError('另一控制页面在线',409)
                if preference == 'auto':
                    self.stop_vocal()
                self.preference = preference
                try:
                    result = self.update_control(self.rpc.call('robot.control.select', {'preference':preference}))
                    self.last_error = ''
                    return result
                except ApiError as exc:
                    if 'unknown method' not in str(exc):
                        raise
                    self.owner = client if preference == 'web' else None
                    self.control = self.local_control()
                    self.last_error = ''
                    return self.control
            if route == 'mode' and body == {'mode':'off'}:
                if self.timely and sequence is not None and client == self.session:
                    last_client, last_sequence = self.command_order
                    self.command_order = (client, max(sequence, last_sequence if client == last_client else 0))
                self.stop_vocal()
                result = self.rpc.call('robot.relax')
                self.owner, self.mode = None, 'off'
                return {'operation':'off','result':result}
            if route == 'command':
                if set(body) not in ({'twist','head','mouth'}, {'twist','head','mouth','vocal'}):
                    raise ApiError('指令字段不正确')
                twist = vector(body['twist'], [.4,.3,1])
                if twist[1] != 0:
                    raise ApiError('网页只支持前后行走和左右转向')
                vocal = vector([body.get('vocal',0)], [1])[0]
                if vocal < 0:
                    raise ApiError('鸣叫强度范围为0～1')
                head = vector(body['head'], [1]*4)
                mouth = vector([body['mouth']], [30])[0]
                if mouth < 0:
                    raise ApiError('嘴部角度范围为0～30')
                neutral = all(abs(x)<1e-6 for x in twist+head+[mouth,vocal])
                if sequence is not None:
                    previous_client, previous_sequence = self.command_order
                    if client == previous_client and sequence <= previous_sequence:
                        return {'ok':True,'forwarded':False}
                if not self.presence(client,neutral):
                    return {'ok':True,'forwarded':False}
                if sequence is not None:
                    self.command_order = (client, sequence)
                if self.control.get('owner') != 'web' or not self.control.get('ready') or self.owner != client:
                    return {'ok':True,'forwarded':False}
                if (self.timely and self.mode == 'policy' and not neutral
                        and self.clock() - self.heartbeat > .20):
                    raise ApiError('连接恢复，请先松开摇杆并将头部回中', 409)
                self.rpc.call('robot.xgo.command', {'twist':twist,'head':head,'mouth':mouth/30})
                if vocal > 0 or self.vocal > 0:
                    self.rpc.call("robot.sound", {"tag":"wheee", "hold":vocal>0, "volume":round(vocal*vocal*100)})
                self.vocal = vocal
                self.command, self.head, self.mouth = twist,head,mouth
                self.heartbeat = self.clock()
                self.last_error = ''
                return {'ok':True,'forwarded':True}
            if route not in ('mode','pick','skill'):
                raise ApiError('接口不存在',404)
            if self.session != client:
                raise ApiError('请先在此页面接管控制',409)
            try:
                self.update_control(self.rpc.call('robot.control.status'))
            except ApiError as exc:
                if 'unknown method' not in str(exc):
                    raise
                self.control = self.local_control()
            if self.control.get('owner') != 'web' or not self.control.get('ready'):
                raise ApiError('当前由手柄控制，或正在等待摇杆归零',409)
            if self.timely:
                if sequence is not None:
                    last_client, last_sequence = self.command_order
                    if client == last_client and sequence <= last_sequence:
                        raise ApiError('已忽略过期指令', 409)
                view = self.snapshot.view()
                age = view.get('state_age_s')
                if age is None or not 0 <= age < .35 or view.get('connection_error'):
                    raise ApiError('正在等待当前关节、IMU、网页指令和模型就绪', 409)
                if not view.get('health', {}).get('imu', {}).get('ready'):
                    raise ApiError('姿态传感器（IMU）未就绪，本次请求未执行', 409)
                if route == 'mode' and body.get('mode') == 'policy' and not view.get('models', {}).get('walk'):
                    raise ApiError('正在等待当前关节、IMU、网页指令和模型就绪', 409)
                if sequence is not None:
                    self.command_order = (client, sequence)
            if route == 'mode':
                mode = body.get('mode')
                if set(body) != {'mode'} or mode not in ('hold','policy'):
                    raise ApiError('未知模式')
                self.rpc.call('robot.xgo.command', {'twist':[0.0]*3,'head':[0.0]*4,'mouth':0.0})
                if mode == 'hold':
                    self.rpc.call('robot.enable', {'on':False,'toggle':False})
                    result = self.rpc.call('robot.init')
                else:
                    result = self.rpc.call('robot.enable', {'on':True,'toggle':False})
                self.owner, self.heartbeat, self.mode = client,self.clock(),mode
                self.last_request = {'operation':mode,'result':result}
                self.last_error = ''
                return self.last_request
            if route == 'skill':
                allowed = {'sit_toggle':'posture', 'ground_pick':'ground_pick'}
                skill = body.get('skill')
                if set(body) != {'skill'} or not isinstance(skill, str) or skill not in allowed:
                    raise ApiError('未知动作')
                if not self.snapshot.view()['models'].get(allowed[skill]):
                    raise ApiError('当前未加载这个动作的模型', 409)
                result = self.rpc.call('robot.do', {'skill':skill})
                self.last_request = {'operation':skill, 'result':result}
                return self.last_request
            if body:
                raise ApiError('捡物不接受额外参数')
            result = self.rpc.call('robot.do', {'skill':'ground_pick'})
            return {'operation':'pick','result':result,'model':self.snapshot.view()['models'].get('ground_pick')}

    def expire(self):
        with self.lock:
            if self.session and self.clock()-self.session_at > 1:
                self.stop_vocal()
                self.session, self.owner = None,None
                self.connection_token = None
                self.mode = 'robotd'
                try:
                    self.update_control(self.rpc.call('robot.control.heartbeat',
                        {'source':'web','connected':False,'neutral':True}))
                except ApiError as exc:
                    if 'unknown method' not in str(exc):
                        self.last_error = str(exc)

    def status(self, client):
        control = self.control
        sampled, error = self.control_error
        if sampled is not control:
            error = ''
        view = self.snapshot.view()
        state, health, models = view['state'], view['health'], view['models']
        gravity = state.get('safety', {}).get('gravity')
        policy = state.get('policy')
        angle = None
        if gravity and math.sqrt(sum(v*v for v in gravity)) > 0:
            angle = math.degrees(math.acos(max(-1, min(1,
                -gravity[2] / math.sqrt(sum(v*v for v in gravity))))))
        return {**view, 'control': control, 'this_page': client==self.session, 'mode': self.mode, 'enabled': state.get('enabled'),
                'feedback_hz': view['received_hz'], 'inference_hz': None,
                'loop_hz': state.get('loop', {}).get('hz'), 'servo_ids': None,
                'imu_ok': health.get('imu', {}).get('ready'),
                'feedback_age_ms': view['state_age_s'] * 1000 if view['state_age_s'] is not None else None,
                'last_error': view['connection_error'] or error or self.last_error,
                'command': self.command, 'head': self.head, 'mouth': self.mouth,
                'motors': IDS, 'angles': [math.degrees(x) for x in state.get('joints', [])],
                'targets': [math.degrees(x) for x in state.get('targets', [])],
                'gyro': state.get('safety', {}).get('base_ang_vel'), 'gravity': gravity,
                'acc': None, 'recovery': {'active': policy in ('xgo_getup', 'xgo_default_pose'), 'phase': policy, 'angle_deg': angle},
                'pick': {'active': policy == 'xgo_pick'}, 'roulade': {'active': policy == 'xgo_roulade'},
                'active_model': models.get('posture') if policy in ('xgo_sit', 'xgo_rise') else
                                models.get('roulade') if policy == 'xgo_roulade' else
                                models.get('jump') if policy == 'xgo_jump' else
                                models.get('ground_pick') if policy == 'xgo_pick' else
                                models.get('sitstand') if policy in ('xgo_getup','xgo_default_pose') else
                                models.get('walk') if policy == 'xgo_walk' else
                                models.get('stand') if policy == 'stand' else None,
                'last_request': self.last_request, 'web_active': self.owner is not None,
                'backend': 'xgoduck control flow in robotd; QDuck RK3576 1910 hardware', 'torque': None,
                'calibration': self.calibration.cached or {},
                'connection_error': view['connection_error'] or error}


def background(gateway, path, stop, *, systemd=True):
    snap = gateway.snapshot
    health_rpc = Rpc(path)

    def subscribe():
        while not stop.is_set():
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                    sock.settimeout(3)
                    sock.connect(path)
                    sock.sendall((dumps(dict(jsonrpc='2.0', id=1, method='robot.subscribe',
                                             params={'hz': 10})) + '\n').encode())
                    with sock.makefile('rb') as reader:
                        while not stop.is_set():
                            line = reader.readline(1024 * 1024)
                            if not line or not line.endswith(b'\n'):
                                raise OSError('robotd状态流中断')
                            msg = json.loads(line)
                            if msg.get('method') == 'robot.state':
                                snap.update(msg['params'])
                            elif msg.get('id') == 1:
                                if 'error' in msg:
                                    raise OSError(str(msg['error']))
                                with snap.lock:
                                    snap.models = msg.get('result', {})
            except (OSError, ValueError, KeyError) as exc:
                with snap.lock:
                    snap.error = str(exc)
                stop.wait(1)

    def poll_control():
        rpc = Rpc(path)
        try:
            while not stop.is_set():
                gateway.poll_control(rpc)
                stop.wait(.25)
        finally:
            rpc.close()

    threading.Thread(target=subscribe, name='robot-state', daemon=True).start()
    threading.Thread(target=poll_control, name='control-status', daemon=True).start()
    next_poll = 0.0
    while not stop.wait(.1):
        gateway.expire()
        if time.monotonic() >= next_poll:
            next_poll = time.monotonic() + 2
            if systemd:
                gateway.calibration.view()
            try:
                health = health_rpc.call('robot.health')
                with snap.lock:
                    snap.health = health
                if not systemd:
                    continue
                log = subprocess.run(['journalctl', '-u', 'robotd', '-n', '20', '--no-pager', '-o', 'short-iso'],
                                     capture_output=True, text=True, timeout=2)
                with snap.lock:
                    snap.log = log.stdout[-10000:] if log.returncode == 0 else log.stderr[-1000:]
            except (ApiError, OSError, subprocess.TimeoutExpired) as exc:
                with snap.lock:
                    snap.error = str(exc)


def make_handler(gateway, intercom=None, https_port=0, https_host=None, conversation=None):
    camera_lock = threading.Lock()
    audio_lock = threading.Lock()
    timely = getattr(gateway, 'timely', False)
    ai_get = frozenset(('/api/live', '/api/persona', '/api/emotion', '/api/ai/diagnostics'))
    ai_post = frozenset(('/api/live', '/api/persona', '/api/persona/reset', '/api/emotion', '/api/camera/preview'))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            # Frequent status requests are not user actions; omit body/headers from logs.
            path = urlsplit(self.path).path
            if self.command == 'POST' and path not in ai_post and not path.startswith('/api/intercom/'):
                print(f'{self.address_string()} {path} {args[1] if len(args)>1 else ""}', flush=True)

        def handle_one_request(self):
            # Keep the existing HTTP behavior for routes that do not opt into reuse.
            self.protocol_version = 'HTTP/1.0'
            super().handle_one_request()

        def reply(self, value, status=200, mime='application/json; charset=utf-8'):
            data = value if isinstance(value, bytes) else dumps(value).encode()
            route = (self.command, urlsplit(self.path).path)
            connection = self.headers.get('Connection', '').lower().split(',')
            if (status == 200 and self.request_version == 'HTTP/1.1'
                    and route in {('GET', '/api/status'), ('POST', '/api/command')}
                    and not self.headers.get('Transfer-Encoding')
                    and not any(token.strip() == 'close' for token in connection)):
                self.protocol_version = 'HTTP/1.1'
                self.close_connection = False
                self.connection.settimeout(3)
            self.send_response(status)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            try:
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, ssl.SSLEOFError):
                # The client left while receiving the reply; any control request already ran.
                self.close_connection = True

        def do_GET(self):
            route = urlsplit(self.path).path
            if route in ai_get:
                return self.conversation_request(route)
            if route == '/api/intercom':
                return self.reply({'enabled': intercom is not None,
                                   'httpsPort': https_port, 'httpsHost': https_host})
            if route == '/api/network-addresses':
                return self.reply(network_addresses())
            if route == '/navigation-client.js':
                return self.reply(navigation_client(), mime='text/javascript; charset=utf-8')
            if route == '/api/connection':
                try:
                    return self.control_connection()
                except (ValueError, ApiError) as exc:
                    return self.reply({'detail':str(exc)}, status=getattr(exc,'status',400))
            if route == '/api/battery-led':
                try:
                    state = json.loads(LED_STATUS.read_text()).get('state')
                except (OSError, ValueError, AttributeError):
                    state = None
                return self.reply({
                    **load_led_settings(),
                    'available': LED_SERVICE.is_file() and Path('/dev/spidev1.1').exists(),
                    'state': state,
                })
            if route == '/api/camera/stream':
                return self.camera_stream()
            if route == '/api/status':
                return self.reply(gateway.status(self.headers.get('X-Control-Id', '')))
            if route == '/api/status-stream':
                return self.status_stream()
            file = {'/': ('index.html', 'text/html; charset=utf-8'),
                    '/battery-led.js': ('battery-led.js', 'text/javascript; charset=utf-8'),
                    '/camera.js': ('camera.js', 'text/javascript; charset=utf-8'),
                    '/ai.js': ('ai.js', 'text/javascript; charset=utf-8'),
                    '/intercom.js': ('intercom.js', 'text/javascript; charset=utf-8'),
                    '/intercom-worklet.js': ('intercom-worklet.js', 'text/javascript; charset=utf-8'),
                    '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
                    '/i18n.js': ('i18n.js', 'text/javascript; charset=utf-8'),
                    '/style.css': ('style.css', 'text/css; charset=utf-8')}.get(route)
            if file:
                data=(ASSETS / file[0]).read_bytes()
                if file[0]=='index.html':
                    data=data.replace(b'__SETUP_PORT__',str(int(os.environ.get('EASYDUCK_SETUP_PORT','80'))).encode())
                    data=data.replace(b'__M2_TIMING__', b'1' if timely else b'0')
                    data=data.replace(b'__AI_HTTPS_PORT__', str(https_port if conversation else 0).encode())
                    if conversation and isinstance(self.connection, ssl.SSLSocket):
                        data=data.replace(b'src="camera.js', b'src="/ai-preview.js')
                        data=data.replace(b'__AI_EDITOR__',
                            b'<script src="/emotion-editor.js" data-emotion="1" data-emotion-toggle="1"></script>')
                    else:
                        data=data.replace(b'__AI_EDITOR__', b'')
                return self.reply(data, mime=file[1])
            if route in ('/ai-preview.js', '/emotion-editor.js') and conversation and isinstance(self.connection, ssl.SSLSocket):
                path = ('k230d_preview.js' if route == '/ai-preview.js' else 'emotion/editor.js')
                return self.reply((_network_root / 'deploy' / path).read_bytes(),
                                  mime='text/javascript; charset=utf-8')
            self.reply({'detail': '不存在'}, 404)

        def conversation_request(self, route, write=False):
            body = None
            if write:
                length = self.headers.get_all('Content-Length', [])
                if (len(length) != 1 or not length[0].isascii() or not length[0].isdecimal()
                        or len(length[0]) > 5 or not 0 < int(length[0]) <= 4096
                        or 'Transfer-Encoding' in self.headers
                        or self.headers.get_content_type() != 'application/json'):
                    return self.reply({'error': 'invalid'}, 400)
                size = int(length[0])
                self.connection.settimeout(3)
                # Consume the bounded TLS body before refusing a request, so
                # closing the socket does not discard the error response.
                try:
                    body = self.rfile.read(size)
                except OSError:
                    return self.reply({'error': 'invalid'}, 400)
                if len(body) != size:
                    return self.reply({'error': 'invalid'}, 400)
            if not conversation:
                return self.reply({'error': 'install'}, 503)
            if not isinstance(self.connection, ssl.SSLSocket):
                return self.reply({'error': 'https'}, 403)
            cookie = self.headers.get('Cookie', '')
            try:
                origin = urlsplit(self.headers.get('Origin', ''))
            except ValueError:
                return self.reply({'error': 'origin'}, 403)
            if (self.headers.get('Sec-Fetch-Site', 'same-origin') != 'same-origin'
                    or (write and (origin.scheme != 'https' or origin.netloc != self.headers.get('Host')
                                    or self.headers.get('X-EasyDuck-AI') != '1'))):
                return self.reply({'error': 'origin'}, 403)
            if not conversation.accounts.valid(cookie, fresh=write):
                return self.reply({'error': 'login'}, 401)
            try:
                if not write:
                    if route == '/api/live':
                        if self.headers.get('X-Reply-Timing') == '1':
                            return self.reply({'turns': conversation.live.recent_timings()})
                        return self.reply(conversation.live.snapshot())
                    if route == '/api/persona':
                        return self.reply(conversation.live.persona_snapshot())
                    if route == '/api/emotion':
                        return self.reply(conversation.emotion_status())
                    return self.reply(conversation.diagnostics())
                value = json.loads(body)
                if not isinstance(value, dict):
                    return self.reply({'error': 'invalid'}, 400)
                if route == '/api/camera/preview':
                    if value or 'Upgrade' in self.headers:
                        return self.reply({'error': 'invalid'}, 400)
                    return conversation.preview(self)
                if route == '/api/persona':
                    return self.reply(conversation.live.save_persona(value))
                if route == '/api/emotion':
                    return self.reply(conversation.set_emotion(value))
                if route == '/api/persona/reset':
                    if value:
                        return self.reply({'error': 'invalid'}, 400)
                    return self.reply(conversation.live.reset_persona())
                client = self.headers.get('X-Control-Id', '')
                if not client.isascii() or len(client) > 80:
                    return self.reply({'error': 'invalid'}, 400)
                with audio_lock:
                    if value.get('mode') in ('audio', 'video') and intercom and intercom.token:
                        return self.reply({'error': 'busy'}, 409)
                    result = conversation.request(value, client, cookie)
                return self.reply(result, 202)
            except (ValueError, UnicodeError, TypeError, RecursionError):
                return self.reply({'error': 'invalid'}, 400)
            except OSError:
                return self.reply({'error': 'storage'}, 503)
            except Exception as exc:
                # Keep cloud response text, credentials and transcripts out of HTTP and logs.
                from deploy.moss_live import LiveError
                if isinstance(exc, LiveError):
                    return self.reply({'error': str(exc)}, 409)
                return self.reply({'error': 'protocol'}, 503)

        def camera_stream(self):
            if self.headers.get('Sec-Fetch-Site') in ('cross-site', 'same-site'):
                return self.reply({'detail': 'Open the camera from the control page'}, 403)
            cookie = self.headers.get('Cookie', '')
            if timely:
                if not isinstance(self.connection, ssl.SSLSocket):
                    return self.reply({'detail': '请打开 HTTPS 控制页并登录后开启摄像头',
                                       'httpsPort': https_port}, 403)
                if not conversation:
                    return self.reply({'detail': 'Camera unavailable'}, 503)
                if not conversation.accounts.valid(cookie):
                    return self.reply({'detail': '请先登录连接设置'}, 401)
            if not camera_lock.acquire(blocking=False):
                return self.reply({'detail': 'Camera is in use'}, 503)
            started = False
            try:
                source = conversation.local_preview if conversation else capture_frames
                with source() as frames:
                    frame = next(frames)
                    self.connection.settimeout(2)
                    self.send_response(200)
                    self.send_header('Content-Type', 'multipart/x-mixed-replace; boundary=frame')
                    self.send_header('Cache-Control', 'no-store')
                    self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
                    self.end_headers()
                    started = True
                    check_session = time.monotonic() + 1
                    while True:
                        if timely and time.monotonic() >= check_session:
                            if not conversation.accounts.valid(cookie):
                                return
                            check_session = time.monotonic() + 1
                        self.wfile.write(
                            f'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame)}\r\n\r\n'.encode()
                            + frame + b'\r\n'
                        )
                        frame = next(frames)
            except (OSError, StopIteration):
                if not started:
                    try:
                        self.reply({'detail': 'USB camera unavailable'}, 503)
                    except OSError:
                        pass
            finally:
                camera_lock.release()

        def status_stream(self):
            client = parse_qs(urlsplit(self.path).query).get('client', [''])[0]
            if not client or len(client) > 80:
                return self.reply({'detail': '控制页面标识无效，请刷新页面'}, 400)
            self.close_connection = True
            self.connection.settimeout(3)
            try:
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Connection', 'close')
                self.end_headers()
                while True:
                    payload = dumps(gateway.status(client))
                    self.wfile.write(f'data: {payload}\n\n'.encode('utf-8'))
                    time.sleep(.25)
            except (OSError, ApiError):
                pass

        def control_connection(self):
            """A native ping/pong lease; no JavaScript timer or motion messages required."""
            origin=urlsplit(self.headers.get('Origin',''))
            if origin.scheme not in ('http','https') or origin.netloc != self.headers.get('Host'):
                raise ApiError('连接来源不匹配',403)
            if (self.headers.get('Upgrade','').lower() != 'websocket'
                    or 'upgrade' not in [v.strip() for v in self.headers.get('Connection','').lower().split(',')]
                    or self.headers.get('Sec-WebSocket-Version') != '13'):
                raise ApiError('需要WebSocket连接')
            key=self.headers.get('Sec-WebSocket-Key','')
            if len(base64.b64decode(key,validate=True)) != 16:
                raise ApiError('WebSocket连接标识无效')
            client=parse_qs(urlsplit(self.path).query).get('client',[''])[0]
            token=object()
            if not gateway.open_connection(client,token):
                raise ApiError('另一控制页面在线',409)
            self.protocol_version='HTTP/1.1'
            self.close_connection=True
            try:
                self.send_response(101)
                self.send_header('Upgrade','websocket')
                self.send_header('Connection','Upgrade')
                accept=base64.b64encode(hashlib.sha1(
                    (key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
                self.send_header('Sec-WebSocket-Accept',accept)
                self.end_headers()
                self.connection.settimeout(.8)
                while True:
                    challenge=os.urandom(8)
                    self.connection.sendall(bytes([0x89,len(challenge)])+challenge)
                    while True:
                        header=self.rfile.read(2)
                        if len(header)!=2:
                            return
                        first,second=header
                        size=second&127
                        if first&0xf0 != 0x80 or not second&128 or size>125:
                            return
                        mask=self.rfile.read(4);data=self.rfile.read(size)
                        if len(mask)!=4 or len(data)!=size:
                            return
                        data=bytes(v^mask[i%4] for i,v in enumerate(data))
                        opcode=first&15
                        if opcode==8:
                            self.connection.sendall(bytes([0x88,len(data)])+data)
                            return
                        if opcode==9:
                            self.connection.sendall(bytes([0x8a,len(data)])+data)
                            continue
                        if opcode!=10 or data!=challenge:
                            return
                        break
                    if not gateway.connection_alive(client,token):
                        return
                    time.sleep(.2)
            except (OSError, ApiError):
                pass
            finally:
                gateway.close_connection(client,token)

        def write_battery_led(self):
            if self.headers.get_content_type() != 'application/json':
                return self.reply({'detail': 'Expected JSON'}, 415)
            try:
                origin = urlsplit(self.headers.get('Origin', ''))
                if (origin.scheme not in ('http', 'https') or origin.netloc != self.headers.get('Host')
                        or self.headers.get('Sec-Fetch-Site') in ('cross-site', 'same-site')):
                    return self.reply({'detail': 'Same-origin request required'}, 403)
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 1024:
                    return self.reply({'detail': 'Invalid request size'}, 400)
                body = json.loads(self.rfile.read(size))
                if (not isinstance(body, dict)
                        or set(body) not in ({'enabled', 'brightness'}, {'enabled', 'brightness', 'speed'})
                        or type(body['enabled']) is not bool or type(body['brightness']) is not int
                        or not 1 <= body['brightness'] <= 100
                        or ('speed' in body and (type(body['speed']) is not int or not 1 <= body['speed'] <= 5))):
                    return self.reply({'detail': 'Invalid LED settings'}, 400)
                if 'speed' not in body:
                    body['speed'] = load_led_settings()['speed']
                if not LED_SERVICE.is_file() or not Path('/dev/spidev1.1').exists():
                    return self.reply({'detail': 'Battery indicator unavailable'}, 503)
                save_led_settings(body)
            except ValueError:
                return self.reply({'detail': 'Invalid LED settings'}, 400)
            except OSError:
                return self.reply({'detail': 'Could not save LED settings'}, 500)
            return self.reply(body)

        def intercom_request(self, route):
            parts = urlsplit(self.headers.get('Origin', ''))
            if (not intercom or not isinstance(self.connection, ssl.SSLSocket)
                    or parts.scheme != 'https' or parts.netloc != self.headers.get('Host')
                    or self.headers.get('Sec-Fetch-Site') in ('cross-site', 'same-site')):
                self.close_connection = True
                return self.reply({'detail': 'intercom_https_required'}, 403)
            try:
                size = int(self.headers.get('Content-Length', '0'))
                is_login = route == '/api/intercom/open'
                mode = route.rsplit('/', 1)[-1]
                if is_login:
                    valid = self.headers.get_content_type() == 'application/json' and 0 < size <= 4096
                else:
                    valid = (mode in ('listen', 'talk', 'close')
                             and self.headers.get_content_type() == 'application/octet-stream'
                             and (size == 0 or (mode == 'talk' and 0 < size <= PACKET and size % 2 == 0)))
                if not valid:
                    self.close_connection = True
                    return self.reply({'detail': 'intercom_invalid'}, 400)
                data = self.rfile.read(size)
                if len(data) != size:
                    raise ValueError('incomplete audio body')
                if self.request_version == 'HTTP/1.1' and self.headers.get('Connection', '').lower() != 'close':
                    self.protocol_version = 'HTTP/1.1'
                    self.close_connection = False
                if is_login:
                    body = json.loads(data)
                    if not isinstance(body, dict):
                        raise ValueError('invalid login body')
                    with audio_lock:
                        if conversation and conversation.live.snapshot()['state'] not in ('off', 'error'):
                            return self.reply({'detail': 'intercom_busy'}, 409)
                        token = intercom.open(body.get('username'), body.get('password'))
                    return self.reply({'token': token})
                output = intercom.exchange(self.headers.get('X-Intercom-Token', ''), mode, data)
                return self.reply(output, mime='application/octet-stream')
            except IntercomError as exc:
                return self.reply({'detail': str(exc)}, exc.status)
            except (ValueError, UnicodeError):
                self.close_connection = True
                return self.reply({'detail': 'intercom_invalid'}, 400)

        def do_POST(self):
            route = urlsplit(self.path).path
            if route in ai_post:
                return self.conversation_request(route, write=True)
            if route.startswith('/api/intercom/'):
                return self.intercom_request(route)
            if urlsplit(self.path).path == '/api/battery-led':
                return self.write_battery_led()
            try:
                origin = self.headers.get('Origin')
                if origin and (urlsplit(origin).netloc != self.headers.get('Host') or
                               urlsplit(origin).scheme not in ('http', 'https')):
                    raise ApiError('只接受当前网页来源的控制请求', 403)
                if self.headers.get_content_type() != 'application/json':
                    raise ApiError('需要application/json', 415)
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 4096:
                    raise ApiError('请求体长度不正确', 413)
                client = self.headers.get('X-Control-Id','')
                path = urlsplit(self.path).path
                if path not in ('/api/mode', '/api/command', '/api/pick', '/api/skill', '/api/control', '/api/release'):
                    raise ApiError('接口不存在', 404)
                body = json.loads(self.rfile.read(size))
                sequence = None
                ordered = path == '/api/command' or (timely and path in ('/api/mode', '/api/skill', '/api/pick'))
                if ordered and (value := self.headers.get('X-Control-Sequence')) is not None:
                    if not value.isascii() or not value.isdecimal() or len(value) > 16 or int(value) == 0:
                        raise ApiError('指令序号无效')
                    sequence = int(value)
                result = gateway.request(path[5:], body, client, sequence)
                self.reply(result)
            except (ValueError, ApiError) as exc:
                with gateway.lock:
                    gateway.last_error = str(exc)
                self.reply({'detail': str(exc)}, getattr(exc, 'status', 400))
            except Exception as exc:
                with gateway.lock:
                    gateway.last_error = str(exc)
                self.reply({'detail': '网页接口异常，请查看服务日志'}, 500)
                print(f'HTTP error: {exc}', flush=True)

    return Handler


class HttpsServer(ThreadingHTTPServer):
    def __init__(self, address, handler, context):
        self.context = context
        super().__init__(address, handler)

    def finish_request(self, request, address):
        request.settimeout(5)
        try:
            with self.context.wrap_socket(request, server_side=True) as encrypted:
                super().finish_request(encrypted, address)
        except (OSError, ssl.SSLError):
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='0.0.0.0')
    parser.add_argument('--port', type=int, default=9527)
    parser.add_argument('--socket', default='/run/robotd.sock')
    args = parser.parse_args()
    stop = threading.Event()
    m2 = os.environ.get('EASYDUCK_MEDIA_PLATFORM') == 'm2'
    gateway = Gateway(Rpc(args.socket), Snapshot(), timely=m2)
    intercom = https = conversation = None
    https_port = 0
    handler = None
    certificate = os.environ.get('EASYDUCK_INTERCOM_CERT')
    key = os.environ.get('EASYDUCK_INTERCOM_KEY')
    https_host = os.environ.get('EASYDUCK_INTERCOM_HOST')
    if certificate and key and https_host:
        try:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(certificate, key)
            https_port = int(os.environ.get('EASYDUCK_INTERCOM_PORT', '9443'))
            intercom = Intercom(Auth(os.environ.get('EASYDUCK_SETUP_USER', default_user())))
            if m2:
                try:
                    from deploy.m2_ai import Conversation
                    conversation = Conversation(gateway)
                except (ImportError, OSError, ValueError):
                    print('M2 conversation unavailable; check media installation and state directory', flush=True)
            handler = make_handler(gateway, intercom, https_port, https_host, conversation)
            https = HttpsServer((args.host, https_port), handler, context)
            https.app = conversation
            threading.Thread(target=https.serve_forever, daemon=True).start()
        except (OSError, ValueError) as exc:
            print(f'Intercom HTTPS unavailable: {exc}', flush=True)
            if intercom:
                intercom.shutdown()
            if conversation:
                conversation.close()
                conversation = None
            intercom = handler = None
            https_port = 0
    server = ThreadingHTTPServer((args.host, args.port), handler or make_handler(gateway))
    server.daemon_threads = True
    threading.Thread(target=background, args=(gateway, args.socket, stop), daemon=True).start()

    def shutdown(*_):
        stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    print(f'XGO web -> existing robotd, http://{args.host}:{args.port}; startup sends no motion', flush=True)
    try:
        server.serve_forever(poll_interval=.2)
    finally:
        stop.set()
        if https:
            https.shutdown()
            https.server_close()
        if intercom:
            intercom.shutdown()
        if conversation:
            conversation.close()
        with gateway.lock:
            if gateway.session is not None:
                try:
                    gateway.request('release', {}, gateway.session)
                except ApiError:
                    pass  # robotd independently expires the web heartbeat.
        server.server_close()
        gateway.rpc.close()


if __name__ == '__main__':
    main()
