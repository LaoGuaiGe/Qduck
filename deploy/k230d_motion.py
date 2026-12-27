"""Run the same robotd and web gateway as TaishanPi, on explicit takeover only."""
from collections import deque
import math
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time

from web import server as remote
from deploy.k230d_trace import trace
from deploy.k230d_motion_feedback import GestureReceipt, _RollReference, _SwayReference, _quiet_center
from deploy.k230d_guard import Gateway, Snapshot, guard, reason, age

ROOT = Path(__file__).resolve().parents[1]

# The phone and the local robotd connection have independent deadlines.
STOP_AFTER = .20
PARK_AFTER = 5.0
PARK_WATCHDOG = 6.5  # robotd has its own six-second limit and reports at 10 Hz


class Drive:
    def __init__(self, client, audio=None):
        self.audio = audio
        self.client = client
        self.sid = time.monotonic_ns() // 1000
        self.pid = None
        self.last_watch = 0
        self.forwarded = None
        self.gateway = None
        self.stopping = threading.Event()
        self.last = time.monotonic()
        self.last_pong = 0.0
        self.last_local = 0.0
        self.require_center = False
        self.parking_since = None
        self.started = False
        self.sequence = 0
        self.active = False
        self.lock = threading.RLock()
        self.speech_changed = threading.Event()
        self.latest_speech = None
        self.last_trace_ms = 0
        self.head_lock = threading.Lock()
        self.head_job = None
        self.head_watch = None
        self.head_cancellations = deque(maxlen=4)
        self.roll_ref = _RollReference()
        self.sway_ref = _SwayReference()
        self.roll_call = None

    def speech(self, mouth, listening=False, sway_deg=None):
        # Never block duplex audio on a control RPC. The watchdog forwards
        # only the newest sample, on the existing web owner's connection.
        if self.started and not self.stopping.is_set() and self.gateway.mode == 'policy':
            sample = dict(at_ms=time.monotonic_ns() // 1_000_000,
                          mouth=mouth, listening=listening)
            if sway_deg is not None and not listening:
                sample['sway_deg'] = sway_deg
            self.latest_speech = sample
            self.speech_changed.set()

    def forward_speech(self):
        self.speech_changed.clear()
        sample = self.latest_speech
        if (sample is None or self.stopping.is_set() or self.parking_since is not None
                or self.gateway.mode != 'policy'
                or time.monotonic_ns() // 1_000_000 - sample['at_ms'] >= 80):
            return
        try:
            self.gateway.rpc.call('robot.xgo.speech', sample)
            self.sway_ref.forwarded(sample, self.roll_ref.still)
            self.roll_ref.forwarded(sample)
            if sample['at_ms'] - self.last_trace_ms >= 80:
                self.last_trace_ms = sample['at_ms']
                trace.emit('forwarded', **sample)
        except remote.ApiError as exc:
            self.sway_ref.reset()
            trace.emit('forward_failed', at_ms=sample['at_ms'], code=exc.status)
            if exc.status >= 500:
                raise

    def head_gesture(self, id_, pose=None):
        with self.head_lock:
            if pose is None:
                if self.head_job and self.head_job['id'] == id_:
                    self.head_job['future'].cancel()
                    self.head_job = None
                self.head_cancellations.append(id_)
                trace.emit('gesture_cancel', gid=id_)
                self.speech_changed.set()
                return None
            if (not self.started or self.stopping.is_set() or not self.active
                    or self.gateway.mode != 'policy' or self.require_center
                    or self.parking_since is not None or self.head_job is not None):
                return None
            future = GestureReceipt(pose)
            future.gid = id_
            self.head_job = dict(id=id_, pose=pose, at_ms=id_ // 1_000_000, future=future, sent=False)
            self.speech_changed.set()
            return future

    def forward_head(self):
        with self.head_lock:
            cancelled = tuple(self.head_cancellations)
            self.head_cancellations.clear()
            job = self.head_job
        rpc = self.gateway.rpc
        call = getattr(trace, 'sid', None)
        changed = call != self.roll_call
        manual = any(getattr(self.gateway, 'command', ())) or any(getattr(self.gateway, 'head', ()))
        if manual:
            self.sway_ref.reset()
        if (cancelled or changed or self.require_center
                or self.parking_since is not None or not self.active or self.gateway.mode != 'policy'):
            self.roll_ref.reset()
            self.sway_ref.reset()
            self.roll_call = call
        for id_ in cancelled:
            try:
                rpc.call('robot.xgo.gesture', dict(action='cancel', id=id_))
            except remote.ApiError:
                pass  # Power/manual control still outrank this channel.
        watched_view = None
        if self.head_watch:
            receipt = self.head_watch
            if (not self.active or self.require_center or self.parking_since is not None
                    or self.gateway.mode != 'policy' or self.stopping.is_set()
                    or (receipt.pose in _SwayReference.AXES and (cancelled or changed or manual))):
                receipt.outcome = 'interrupted'
            else:
                watched_view = self.gateway.snapshot.view()
                receipt.observe(watched_view)
            if receipt.outcome or time.monotonic() >= self.watch_until or cancelled:
                trace.emit('gesture_result', gid=receipt.gid, pose=receipt.pose,
                           status=receipt.outcome or ('interrupted' if cancelled else 'unknown'),
                           phase=receipt.phase, home=receipt.home,
                           first=receipt.first, last=receipt.last)
                self.head_watch = None
        if job is None:
            # Piggyback on existing watchdog ticks and the in-memory web
            # snapshot only during voice calls. Never wait or issue a command.
            if (self.head_watch is None and call and self.active and self.gateway.mode == 'policy'
                    and not self.require_center and self.parking_since is None):
                now = time.monotonic_ns() // 1_000_000
                if now >= self.roll_ref.next_ms:
                    try:
                        self.roll_ref.observe(watched_view or self.gateway.snapshot.view(), now)
                    except Exception:
                        self.roll_ref.reset()
                    self.roll_ref.next_ms = now + 100
            return
        age_ms = time.monotonic_ns() // 1_000_000 - job['at_ms']
        # The start request stays fresh for the original window. Polling an
        # already admitted request does not create or renew a motion.
        fresh = 0 <= age_ms < (260 if job['sent'] else 160)
        receipt = job['future']
        receipt.start_detail = 'start_ack_timeout' if job['sent'] else 'start_not_sent'
        ready = (fresh and not job['future'].cancelled() and not self.stopping.is_set()
                 and self.active and self.gateway.mode == 'policy' and not self.require_center
                 and self.parking_since is None and time.monotonic() - self.last < STOP_AFTER)
        result = False
        if ready:
            try:
                if not job['sent']:
                    view = self.gateway.snapshot.view()
                    receipt.observe(view)
                    if receipt.pose in ('tilt_left', 'tilt_right') and receipt.outcome is None:
                        try:
                            receipt.roll_home = self.roll_ref.observe(view, job['at_ms'])
                        except Exception:
                            receipt.roll_home = None
                    elif receipt.pose in _SwayReference.AXES and receipt.outcome is None and not manual:
                        try:
                            self.sway_ref.bind(receipt, job['at_ms'])
                        except Exception:
                            receipt.sway_home = None
                    self.roll_ref.reset()
                    self.sway_ref.reset()
                    rpc.call('robot.xgo.gesture', dict(action='start', id=job['id'],
                                                       at_ms=job['at_ms'], pose=job['pose']))
                    job['sent'] = True
                    receipt.start_detail = 'request_admitted'
                    trace.emit('gesture_admitted', gid=job['id'], pose=job['pose'],
                               roll_home=receipt.roll_home, sway_home=receipt.sway_home)
                    return
                result = rpc.call('robot.xgo.gesture', dict(action='poll', id=job['id'])).get('started') is True
                if not result:
                    return
                receipt.start_detail = 'policy_started'
            except remote.ApiError as exc:
                receipt.start_detail = 'rpc_unavailable' if exc.status >= 500 else 'rpc_rejected'
        elif fresh:
            receipt.start_detail = 'control_gate_closed'
        if job['sent'] and not result:
            view = self.gateway.snapshot.view()
            state = view.get('state') or {}
            safety = state.get('safety') or {}
            movement = state.get('move') or {}
            gravity = safety.get('gravity') or []
            gyro = safety.get('gyro') or []
            angles = state.get('joints') or []
            receipt.start_state = {
                'policy': state.get('policy'), 'enabled': state.get('enabled'),
                'fallen': safety.get('fallen'), 'limp': safety.get('limp'),
                'head_idle': state.get('head') == [0, 0, 0, 0],
                'body_idle': movement.get('requested') == movement.get('applied') == [0, 0, 0],
                'gravity_z': round(gravity[2], 3) if len(gravity) == 3 else None,
                'gyro_peak': round(max(map(abs, gyro)), 3) if len(gyro) == 3 else None,
                'neck_axes': [round(angle, 3) for angle in angles[5:9]],
                'state_age_ms': round(1000 * view['state_age_s']) if view.get('state_age_s') is not None else None,
                'missed': (state.get('loop') or {}).get('missed'),
            }
            try:
                rpc.call('robot.xgo.gesture', dict(action='cancel', id=job['id']))
            except remote.ApiError:
                pass
        with self.head_lock:
            if self.head_job is job:
                self.head_job = None
                if not job['future'].done():
                    if result:
                        self.head_watch = job['future']
                        self.watch_until = time.monotonic() + 3.5
                    job['future'].set_result(result)
                    trace.emit('gesture_policy', gid=job['id'], pose=job['pose'],
                               started=result, detail=receipt.start_detail, state=receipt.start_state)

    def event(self,event,**fields):
        if not guard.running:
            return
        try:
            now = time.monotonic()
            app = guard.app
            camera = getattr(app,'camera',None)
            live = getattr(app,'live',None)
            guard.emit(self.sid,event,command_ms=age(now,self.last),pong_ms=age(now,self.last_pong),
                       local_ms=age(now,self.last_local),supervise_ms=age(now,self.last_watch),
                       sampler_ms=round(now*1000)-getattr(guard,'tick_ms',0),
                       active=self.active, preview=getattr(camera,'viewer',None) is not None,
                       ai_camera=getattr(camera,'reader',None) is not None,
                       ai=getattr(live,'status',{}).get('state') in ('audio','video'),
                       **fields)
        except Exception:
            guard.errors += 1

    def stop(self):
        self.stopping.set()
        self.speech_changed.set()
        if self.audio:
            self.audio.call(0)

    def lease_failure(self,g,phase):
        # Already inside the existing gateway lock. No additional work on
        # the normal heartbeat path. Never include either owner's identity.
        self.event('lease_failure',phase=phase,ours=g.session==self.client,
                   owner_ours=g.owner==self.client,web=g.control.get('owner')=='web',
                   ready=bool(g.control.get('ready')),connected=bool(g.control.get('web_connected')),
                   socket=g.connection_token is not None,
                   session_ms=age(time.monotonic(),g.session_at))

    def check_gap(self, now):
        # Check on receipt too. A late packet must not beat the watchdog tick.
        # Only accepted phone commands and authenticated pongs prove connectivity.
        if self.active:
            if now - self.last >= STOP_AFTER:
                if not self.require_center:
                    self.event('command_gap')
                self.require_center = True
            if self.parking_since is None and now - max(self.last, self.last_pong) >= PARK_AFTER:
                self.parking_since = now
                self.event('park_start')
        return self.parking_since is not None

    def supervise_link(self):
        with self.lock:
            if self.stopping.is_set():
                return
            now = time.monotonic()
            if self.last_watch and now-self.last_watch >= .15:
                self.event('watch_late')
            self.last_watch = now
            if not self.active:
                if now - max(self.last, self.last_pong) > 1:
                    raise OSError('控制页已断开，请重新接管')
                return
            parking = self.check_gap(now)
            if now - self.last < STOP_AFTER:
                return
            if parking:
                view = self.gateway.snapshot.view()
                policy = view['state'].get('policy')
                if policy == 'xgo_off':
                    raise OSError('控制页长时间断开，已退出控制，请重新接管')
                # A low-battery sit may have preempted the web sit. It owns
                # its own deadline. Do not interrupt it on a stale phone timer.
                battery_sitting = (policy == 'low_battery_sitting'
                                   and view['state_age_s'] is not None and view['state_age_s'] < .35)
                if not battery_sitting and now - self.parking_since >= PARK_WATCHDOG:
                    raise OSError('断联坐下超时，请核对断力状态')
            if now - self.last_local < .08:
                return
            # Keep only this board adapter's existing lease. Do not claim a new
            # owner, renew phone timestamps, change mode, enable or init motors.
            g = self.gateway
            with g.lock:
                if g.session != self.client or g.owner != self.client:
                    self.lease_failure(g,'before_presence')
                    raise OSError('网页控制权已失效，请重新接管')
                if (not g.presence(self.client, True) or g.owner != self.client
                        or g.control.get('owner') != 'web' or not g.control.get('ready')):
                    self.lease_failure(g,'after_presence')
                    raise OSError('网页控制权已失效，请重新接管')
                if self.stopping.is_set():
                    return
                if self.audio and self.last_local < self.last:
                    self.audio.call(0)
                command = dict(twist=[0.0]*3, head=[0.0]*4 if parking else g.head, mouth=0.0)
                if parking:
                    command['park'] = True
                g.rpc.call('robot.xgo.command', command)
                g.command, g.head, g.mouth = command['twist'], command['head'], 0.0
                self.last_local = now

    def serve_connection(self, handler):
        # Use the same native ping/pong handler as TaishanPi. The web server
        # already checked the origin host and the remote login cookie.
        try:
            return remote.make_handler(self).control_connection(handler)
        except (ValueError, remote.ApiError) as exc:
            return handler.reply({'detail':str(exc)}, getattr(exc, 'status', 400))

    def open_connection(self, client, token):
        with self.lock:
            if client != self.client or not self.started or self.stopping.is_set():
                return False
            if self.check_gap(time.monotonic()):
                return False
            return self.gateway.open_connection(client, token)

    def connection_alive(self, client, token):
        with self.lock:
            if client != self.client or not self.started or self.stopping.is_set():
                return False
            if self.check_gap(time.monotonic()) or not self.gateway.connection_alive(client, token):
                return False
            # Only the connection lease is renewed. Mode changes still require
            # a fresh command from the page. Gateway zeros any stale velocity.
            if self.last_pong and time.monotonic()-self.last_pong >= 1:
                self.event('pong_resumed')
            self.last_pong = time.monotonic()
            return True

    def close_connection(self, client, token):
        with self.lock, self.gateway.lock:
            # HTTP commands may still be arriving during a socket reconnect.
            # Explicit release and the watchdog remain responsible for teardown.
            if client == self.client and self.gateway.connection_token is token:
                self.gateway.connection_token = None
                self.event('socket_closed')

    def request(self, route, body, client, seq):
        with self.lock:
            if route == 'mode' and body == {'mode':'off'}:
                self.stop()
                return {'ok':True}
            if client != self.client or self.stopping.is_set():
                raise ValueError('由另一页面控制或正在退出')
            if route == 'release':
                self.event('manual_release')
                self.stop()
                return {'ok':True}
            if route not in ('command', 'mode', 'skill') or not self.started:
                raise ValueError('请等待网页接管完成')
            if type(seq) is not int or seq <= self.sequence:
                raise ValueError('已忽略过期指令')
            self.sequence = seq
            if self.check_gap(time.monotonic()):
                raise ValueError('断联后正在坐下断力，请稍后重新接管')
            if self.require_center and (route != 'command' or body.get('twist') != [0,0,0]):
                raise ValueError('连接恢复，请先松开行走和转向摇杆')
            if route == 'command':
                # Keep ALSA off the servo loop. Mouth commands still go through robotd.
                vocal = body.pop('vocal', 0)
                if type(vocal) not in (int, float) or not 0 <= vocal <= 1:
                    raise ValueError('鸣叫强度范围为0～1')
            else:
                view = self.gateway.snapshot.view()
                if (view['connection_error'] or view['state_age_s'] is None
                        or view['state_age_s'] > .35 or not view['health'].get('imu',{}).get('ready')
                        or not view['models'].get('walk') or time.monotonic()-self.last > .4):
                    raise ValueError('正在等待当前关节、IMU、网页指令和模型就绪')
                if route == 'mode' and body.get('mode') in ('hold','policy'):
                    self.active = True
            try:
                result = self.gateway.request(route,body,client,seq)
            except remote.ApiError as exc:
                if exc.status >= 500:
                    self.event('rpc_stop',status=exc.status)
                    self.stop()
                raise ValueError(str(exc)) from exc
            # Before the first mode request robotd only sees a neutral heartbeat.
            # The gateway intentionally does not forward velocities until then.
            if route == 'command':
                forwarded = bool(result.get('forwarded'))
                if self.forwarded != forwarded:
                    self.forwarded = forwarded
                    self.event('forwarding',ok=forwarded)
            if route == 'command' and (not self.active or result.get('forwarded')):
                if self.require_center:
                    self.event('command_resumed')
                self.last = time.monotonic()
                self.require_center = False
                if self.audio:
                    self.audio.call(vocal)
            return result

    def status(self, client):
        with self.lock:
            if not self.started or self.stopping.is_set():
                return None
            view = self.gateway.status(client)
            view.update(backend='K230D', calibration={'state':'applied'}, monitor=False)
            if not view['angles']:
                view['angles'] = view['targets'] = None
            return view

    def run(self, config, shutdown):
        # Private, volatile config. The installed board profile stays disarmed.
        with tempfile.TemporaryDirectory(prefix='easyduck-',dir='/run') as tmp:
            path = str(Path(tmp)/'robotd.sock')
            params = Path(tmp)/'motion.toml'
            src = config.read_text()
            if src.count('[policy]') != 1 or 'enabled = false' not in src.split('[audio]')[0]:
                raise ValueError('板级配置未处于待机模式')
            params.write_text(src.replace('enabled = false','enabled = true',1)
                              .replace('/opt/robot/daemon/policies/',str(ROOT/'models')+'/'))
            cmd = [str(ROOT/'bin/robotd'),'--socket',path,'--params',str(params)]
            env = dict(os.environ,ROBOTD_CONTROL_PROFILE='xgoduck',RUST_LOG='warn')
            channel = guard.tap(self.sid)
            try:
                proc = subprocess.Popen(cmd,env=env,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                                        stderr=channel)
            except BaseException:
                guard.detach(self.sid)
                raise
            finally:
                if channel is not None:
                    channel.close()
            self.pid = getattr(proc,'pid',None)
            self.event('process_start',pid=self.pid,diagnostics=channel is not None,
                       wall_ms=time.time_ns()//1000000)
            rpc = remote.Rpc(path)
            gateway = Gateway(rpc,Snapshot(self.sid),pad_check=lambda:False)
            stop = threading.Event()
            try:
                deadline = time.monotonic()+6
                while not Path(path).is_socket():
                    if shutdown.is_set() or self.stopping.wait(.03):
                        return
                    if proc.poll() is not None or time.monotonic() > deadline:
                        raise OSError('运动程序启动失败')
                threading.Thread(target=remote.background,args=(gateway,path,stop),
                                 kwargs={'systemd':False},daemon=True).start()
                gateway.request('control',{'preference':'web'},self.client)
                with self.lock:
                    self.gateway = gateway
                    self.last = time.monotonic()
                    self.started = True
                    self.event('started')
                while not shutdown.is_set() and not self.stopping.is_set():
                    if proc.poll() is not None:
                        raise OSError('运动程序退出，请检查力矩状态')
                    self.supervise_link()
                    if self.speech_changed.wait(.02 if self.head_job else .05):
                        self.forward_speech()
                    self.forward_head()
            except remote.ApiError as exc:
                self.event('watchdog',why='rpc_error',status=exc.status)
                raise OSError(str(exc)) from exc
            except Exception as exc:
                self.event('watchdog',why=reason(exc))
                raise
            finally:
                self.event('drive_end',shutdown=shutdown.is_set(),stopping=self.stopping.is_set())
                self.stop()
                stop.set()
                with self.lock:
                    self.started = False
                    try:
                        if self.active:
                            self.event('relax_request')
                            rpc.call('robot.relax')
                            self.event('relax_ack')
                    except remote.ApiError as exc:
                        self.event('relax_error',status=exc.status)
                    rpc.close()
                # SIGTERM asks robotd to finish this tick and confirm torque off.
                # Never let the studio reopen the bus while robotd is still alive.
                if proc.poll() is None:
                    proc.terminate()
                rc = proc.wait()
                guard.detach(self.sid)
                self.event('process_exit',rc=rc)
