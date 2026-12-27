#!/usr/bin/python3
"""K230D EasyDuck USB setup and authenticated HTTPS. Motion requires explicit, exclusive ownership."""
import argparse
import copy
import errno
from contextlib import ExitStack
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import signal
import sys
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'calibration'), str(ROOT)]
import k230d
import k230d_gpio as gpio
from calibration import server as studio
from imu import BacklogError
from deploy import k230d_network as net, usb_onboarding
from deploy.factory_tls import ensure_certificate
from deploy.k230d_mdns import HOST as WIFI_NAME
from deploy.k230d_motion import Drive
from deploy.k230d_trace import trace
from deploy.k230d_guard import guard, choice, reason
from deploy import k230d_audio as sound
from deploy.k230d_live import Live, LiveError, helper, VIDEO
from deploy import k230d_camera, k230d_isp
from deploy.k230d_demand import private, release_pages

PLANNER_URL = os.environ.get('EASYDUCK_EMOTION_URL', '').strip().rstrip('/') or None
PORTS = {'setup': 80, 'control': 9527, 'calibration': 8766}
STATIC = {80: ROOT / 'deploy/setup/static', 9527: ROOT / 'web/assets',
          8766: ROOT / 'calibration/static'}
LOCAL = ('127.0.0.1', 'localhost')
ALLOWED = frozenset(('preview', 'discard', 'save', 'save_one',
                     'capture_home_one', 'capture_home_all', 'confirm_saved_home', 'pose', 'bias', 'solve'))
MOTION = frozenset(('on_all','off_all','home','home_one','step','stop_motion',
                    'torque','reset_turns'))
ID_COMMANDS = frozenset(('id_enter','id_exit','id_scan','id_stop','id_select',
                         'id_hold','id_relax','id_change'))


class Feedback(studio.Bus):
    """Studio bus over UART1. Polls never acquire the write capability."""
    def __init__(self):
        self.port = self.batch = self.control = self.speed_restore_path = None
        self.original_speeds = {}
        self.turn_offsets = {}
        self.raw_positions = {}
        self.query = k230d.native_query()
        self.group_reads = 0
        self.missing = 0
        self.tx_timeouts = 0

    def transaction(self, sid, op, params, size):
        if not self.port or sid not in studio.IDS:
            raise OSError('串口或关节未就绪')
        if self.control is None:
            self.control = k230d.native_query(calibration=True)
        req = k230d.packet(sid, op, params)
        return k230d.exchange(*self.port, self.control, req, size)

    def write_raw(self, sid, addr, data):
        # Some HD1910 configurations don't acknowledge writes. The studio
        # always verifies each field with a separate read. Never resend a write.
        self.transaction(sid, 3, [addr, *data], 0)

    def clear_turns(self, sid):
        self.transaction(sid, 10, [], 0)

    def set_center(self, sid, before):
        raise ValueError('不支持永久改写舵机中位')

    def group_query(self, *args):
        rc = self.query(*args)
        if rc == -errno.ETIMEDOUT:
            self.tx_timeouts += 1
        return rc

    def collect(self):
        batch = {}
        for addr, size in ((56, 15), (40, 1)):
            try:
                batch[addr], missing = k230d.read_group(*self.port, self.group_query, addr, size)
                self.group_reads += 1
                self.missing += missing
            except OSError as exc:
                batch[addr] = {sid: exc.with_traceback(None) for sid in studio.IDS}
        self.batch = batch

    def read_raw(self, sid, addr, size):
        if self.port is None:
            raise OSError('串口未就绪')
        if self.batch is not None and addr in self.batch:
            value = self.batch[addr][sid]
            if isinstance(value, OSError):
                raise OSError(str(value))
            return value[:size]
        def once():
            if addr in (40, 56):
                count = 15 if (addr, size) == (56, 2) else size
                return k230d.read_servo(*self.port, self.query, sid, addr, count)[:size]
            return self.transaction(sid, 2, [addr, size], size)
        try:
            return once()
        except TimeoutError:
            return once()


class IDSetup(studio.ServoSetup):
    """Keep the safety ledger resident, not the optional ID bus implementation."""
    def __init__(self, feedback, journal):
        self.feedback = feedback
        self.loader = threading.Lock()
        super().__init__(None, journal)

    @property
    def bus(self):
        with self.loader:
            if self._bus is None:
                module = private(ROOT/'calibration/k230d_id.py')
                self._bus = module.IdBus(self.feedback)
            return self._bus

    @bus.setter
    def bus(self, bus):
        self._bus = bus


class Monitor(studio.App):
    def __init__(self, config, state):
        board = k230d.check_board(config)
        if not board['bus'].get('k230d_half_duplex') or board['policy']['enabled']:
            raise ValueError('Expected K230D profile with motion disabled')
        self.init_state(SimpleNamespace(
            mock=False, config=config, profile=str(state / 'visual_calibration.json'),
            baseline=ROOT / 'config/board/zero_pos.json', robotd='/opt/robot/daemon/bin/robotd'))
        self.audio = None
        self.wifi = net.Wifi(state)
        self.accounts = net.Accounts(state)
        self.bus = Feedback()
        self.id_setup = IDSetup(self.bus, state / 'servo-id-changes.jsonl')
        self._editor = None
        self._editor_until = 0
        self._trim_pending = False
        self.id_client = None
        self.id_deadline = 0
        self.id_hold_request = None
        self.id_session = None
        self.motion = studio.MotionCoordinator(self.bus)
        self.active_until = 0
        self.drive = self.owner = None
        self.held = set()
        self.expires = 0
        self.wake = threading.Event()
        self.notice = ''
        self.alarms = {}
        self.alarm_count = 0
        self.invalid_rows = 0
        self.thread = threading.Thread(target=self.monitor, name='feedback')

    def _busy(self):
        return bool(self.drive or self.held or self.owner or self.id_setup.active or
                    self.motion.job or self.id_pending() or self.bus.original_speeds)

    def trim_idle(self):
        # The voice thread can ask the existing monitor to collect later.
        with self.lock:
            if self._busy():
                self._trim_pending = True
                self.wake.set()
                return False
            return True

    def _retire(self, force=False):
        # Called with the monitor lock. Keep drafts, IMU poses, revisions,
        # pending ID recovery and watchdog state independent of code lifetime.
        if not (self._editor or self.id_setup._bus is not None):
            return
        if not force and time.monotonic() < self._editor_until:
            return
        if self.id_session or self._busy():
            return
        self._editor = None
        self.id_setup._bus = None
        self._trim_pending = True

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread.is_alive():
            self.thread.join()

    def file_profile(self, profile):
        # Old exports may contain machine-specific travel data. Never copy it
        # into a new draft, API response or saved K230D calibration.
        return {key:value for key,value in profile.items()
                if key not in ('lim','limits_pending')}

    def studio_profile(self, profile):
        # The shared editor uses encoder endpoints for its single-turn math.
        # These are internal to that calculation, not user calibration values.
        return dict(self.file_profile(profile),lim={str(i):[0,4095] for i in studio.IDS})

    def home_review_ids(self):
        mark = self.saved.get('reference_pose')
        if not isinstance(mark,dict) or mark.get('model_sha256') != studio.MODEL_SHA or 'angles' in mark:
            return []
        ids = mark.get('pending_ids')
        if not isinstance(ids,list) or any(type(i) is not int or i not in studio.IDS for i in ids):
            return []
        return sorted(set(ids))

    def prepare_reference(self, saved, draft=None):
        # Keep an explicit review step across saves and restarts. Omitting
        # angles keeps both the controller and the studio locked until confirmed.
        pending = self.home_review_ids()
        if draft is None:
            if pending:
                # Imports must never clear an outstanding local review.
                saved['reference_pose'] = copy.deepcopy(self.saved['reference_pose'])
            elif 'reference_pose' not in saved:
                # An old backup can inherit only the exact local joint mapping.
                if (Path(self.args.profile).is_file() and studio.reference_aligned(self.saved)
                        and 'pending_ids' not in self.saved['reference_pose']
                        and all(saved[k] == self.saved[k] for k in ('zero', 'sign'))):
                    saved['reference_pose'] = copy.deepcopy(self.saved['reference_pose'])
                return
        if not pending and not studio.reference_aligned(self.saved):
            return super().prepare_reference(saved,draft)
        if draft is None and saved.get('reference_pose') != self.saved.get('reference_pose'):
            return  # An imported profile carries its own reference.
        edits = [i for i in studio.IDS if any(saved[k][str(i)] != self.saved[k][str(i)]
                                             for k in ('zero','sign'))]
        if edits:
            mark = dict(model_sha256=studio.MODEL_SHA, pending_ids=sorted(set(pending+edits)))
            saved['reference_pose'] = mark
            if draft is not None:
                draft['reference_pose'] = copy.deepcopy(mark)

    def confirm_saved_home(self, data):
        if data.get('confirmed') is not True or data.get('revision') != self.revision:
            raise ValueError('请刷新后重新确认已保存的 HOME')
        if self.profile != self.saved or self.motion.job or self.held:
            raise ValueError('请先停止运动、松开力矩并保存或撤销草稿')
        if not self.home_review_ids() or not Path(self.args.profile).is_file():
            raise ValueError('没有待确认的微调，请先记录整机参考站姿')
        self.require_feedback(studio.IDS, released=True)
        # Explicitly acknowledge the saved values. Never sample live positions here.
        saved = dict(self.saved,reference_pose=dict(model_sha256=studio.MODEL_SHA,angles=list(studio.HOME)))
        studio.validate_profile(saved)
        studio.atomic_save(self.args.profile,self.file_profile(saved))
        self.saved = saved
        self.profile = copy.deepcopy(saved)
        self.revision += 1
        return {'message':'已确认保存的 15 个 HOME，未改动关节和 IMU 数值'}

    def require_feedback(self, ids, *, released=False):
        now = time.monotonic()
        for sid in ids:
            row = self.rows.get(sid, {})
            if (row.get('count') is None or row.get('error') or now-row['at'] > .25
                    or type(row.get('torque')) is not bool):
                raise ValueError(f'ID {sid} 反馈未就绪')
            if released and row['torque']:
                raise ValueError('请先在标定页全部松力矩')
            if row['voltage'] < 6.2:
                raise ValueError(f'ID {sid} 电压过低')

    def control_blocker(self):
        if self.id_setup.active or self.id_pending():
            return '请在舵机 ID 分配页确认松力并退出'
        if self.profile != self.saved:
            return '请先保存或撤销标定草稿'
        pending = self.home_review_ids()
        if pending:
            return '关节 '+'、'.join(map(str,pending))+' 已微调。请到标定页 → 整机检查，确认已保存的 HOME'
        if not Path(self.args.profile).is_file() or not studio.reference_aligned(self.saved):
            return '整机 HOME 尚未确认，请导入含参考站姿的完整备份或重新记录整机参考站姿'
        if not self.saved.get('imu',{}).get('mount_valid') or not studio.imu_calibration(
                self.saved,self.imu_config['model']).get('mount_valid'):
            return '请完成并保存 IMU 安装方向标定'
        if self.held or self.motion.job or self.bus.original_speeds:
            return '请先松开标定页力矩并确认速度已恢复'
        if not self.imu or time.monotonic()-self.imu['at'] > studio.MAX_AGE:
            return '等待 IMU 反馈'
        try:
            self.require_feedback(studio.IDS, released=True)
        except ValueError as exc:
            return str(exc)
        return ''

    def call_motion(self):
        # Use the gateway's cached state only. No bus, gateway RPC or motor lock.
        drive = self.drive
        if not drive or not drive.started or drive.stopping.is_set():
            return 'inactive', None, None
        view = drive.gateway.snapshot.view()
        if view['state_age_s'] is None or view['state_age_s'] > .35 or view['connection_error']:
            return 'stale', None, None
        state = view['state']
        mode, loop = state.get('policy'), state.get('loop', {})
        move, safety = state.get('move', {}), state.get('safety', {})
        gravity = safety.get('gravity') or []
        if (mode == 'xgo_walk' and state.get('enabled')
                and len(gravity) == 3 and gravity[2] < -.99
                and move.get('requested') == move.get('applied') == [0, 0, 0]
                and state.get('head') == [0, 0, 0, 0] and not move.get('limited_by')
                and not safety.get('fallen') and not safety.get('limp')):
            mode = 'xgo_walk_idle'
        return mode, loop.get('hz'), loop.get('missed')

    def speech(self, mouth, listening=False, sway_deg=None):
        drive = self.drive
        if drive is not None:
            drive.speech(mouth, listening=listening, sway_deg=sway_deg)

    def head_gesture(self, id_, pose=None):
        drive = self.drive
        return drive.head_gesture(id_, pose) if drive is not None else None

    def control(self, route, data, client, seq):
        if route not in ('control','mode','release','skill'):
            return self._control(route,data,client,seq)
        mode = choice(data.get('mode'), ('off','hold','policy')) if isinstance(data,dict) else 'unknown'
        started = time.monotonic()
        drive = self.drive
        guard.emit(getattr(drive,'sid',0),'request',route=route,mode=mode)
        try:
            result = self._control(route,data,client,seq)
        except Exception as exc:
            guard.emit(getattr(drive,'sid',0),'rejected',route=route,mode=mode,
                       why=reason(exc),elapsed_ms=round((time.monotonic()-started)*1000))
            raise
        guard.emit(getattr(drive or self.drive,'sid',0),'accepted',route=route,mode=mode,
                   elapsed_ms=round((time.monotonic()-started)*1000))
        return result

    def _control(self, route, data, client, seq):
        with self.lock:
            if self.id_setup.active or self.id_pending():
                raise ValueError('请在舵机 ID 分配页确认松力并退出')
            if route == 'mode' and data == {'mode':'off'}:
                if self.drive:
                    self.drive.event('manual_off')
                    self.drive.stop()
                    return {'ok':True}
                if self.bus.port:
                    return self.release()
                raise ValueError('等待总线就绪，请核对断力状态')
            if not client or len(client)>80:
                raise ValueError('请刷新控制页')
            if self.drive:
                return self.drive.request(route, data, client, seq)
            if route == 'release':
                return {'ok':True}
            if route != 'control' or data != {'preference':'web'}:
                raise ValueError('请先点用网页控制')
            error = self.control_blocker()
            if error:
                raise ValueError(error)
            self._retire(force=True)
            self.drive = Drive(client, self.audio)
            self.wake.set()
            return {'ok':True}

    def release(self):
        self.owner = None
        self.held.clear()
        try:
            return super().command({'op':'off_all'})
        except Exception as exc:
            self.notice = '断力回读失败，请核对供电和舵机状态。'+str(exc)
            raise
        finally:
            self.restore()

    def restore(self, ids=None):
        failures = self.bus.restore_speeds(ids)
        if failures:
            self.notice = '未确认恢复原速度 '+str(failures)

    def watchdog(self):
        # The browser owns commands. The board supervises every powered joint
        # even when a modal dialog, tab switch or cable loss stops polling.
        if not self.held:
            return
        try:
            self.require_feedback(self.held)
            if any(not self.rows[s]['torque'] for s in self.held):
                raise ValueError('关节力矩状态改变')
            if self.owner and time.monotonic() > self.expires:
                self.owner = None
                if self.motion.job:
                    result = self.motion.cancel('标定页暂停响应，动作已停止并保持当前位置')
                    if result.get('error'):
                        raise OSError(result['message'])
                return
            if self.motion.job:
                self.motion.tick(self.rows)
                if self.motion.status.get('error'):
                    raise ValueError(self.motion.status['message'])
        except Exception as exc:
            # off_all replaces the motion status with a generic cancellation.
            # Keep the actual cause visible after the release check.
            try:
                self.release()
                self.notice = str(exc)+'，已回读确认断力'
            finally:
                self.motion.status.update(active=False, message=self.notice, error=True)

    def calibrate(self, data, client, editor=None):
        op = data['op']
        if not client or len(client)>80 or not self.bus.port:
            raise ValueError('请刷新标定页，等待关节反馈')
        if op == 'off_all':
            return self.release()
        if op == 'stop_motion':
            return super().command(data)
        if self.owner and self.owner != client:
            raise ValueError('已有另一标定页面在操作')
        sid = data.get('id')
        if op not in ('on_all','home') and (type(sid) is not int or sid not in studio.IDS):
            raise ValueError('无效舵机 ID')
        ids = studio.IDS if op in ('on_all','home') else [sid]
        if op == 'torque' and data.get('on') is False:
            if self.motion.job:
                return self.release()
            result = super().command(data)
            self.held.discard(sid)
            if not self.held:
                self.owner = None
            self.restore([sid])
            return result
        self.require_feedback(ids)
        if op in ('home','home_one'):
            if not Path(self.args.profile).is_file():
                raise ValueError('请先保存 HOME')
            if op == 'home' and not studio.reference_aligned(self.saved):
                raise ValueError('请先记录全部 HOME')
        if op == 'reset_turns':
            return super().command(data, editor=editor)
        if self.motion.job:
            raise ValueError('请先停止当前运动')
        if op == 'step' and abs(data['degrees']) > 2:
            raise ValueError('标定微调每步最多 2°')
        try:
            result = super().command(data)
        except OSError:
            self.release()
            raise
        self.owner = client
        self.held.update(ids)
        self.expires = time.monotonic()+1.2
        self.active_until = self.expires+1
        return result

    def id_pending(self):
        setup = self.id_setup
        return setup.held_ids.union(getattr(setup._bus, 'original_speeds', {}))

    def id_heartbeat(self):
        self.id_deadline = time.monotonic() + (1.2 if self.id_pending() else 3)
        self.active_until = self.id_deadline + 1
        self.wake.set()

    def end_ids(self, *, interrupted=False):
        # No release on entry, normal exit, or reconnection. Only an interrupted
        # hold initiated by this page may need a single supervised release.
        setup = self.id_setup
        setup.scanning = False
        if interrupted:
            self.notice = 'ID 分配连接已中断，请重新进入并扫描'
            for sid in self.id_pending().intersection({self.id_hold_request}):
                try:
                    setup.relax(sid)
                except Exception as exc:
                    self.notice = f'ID {sid} 断力或速度恢复未确认，请回到 ID 分配页手动松力。{exc}'
        setup.active = False
        setup.found.clear()
        if hasattr(setup, 'scan_uncertain'):
            setup.scan_uncertain.clear()
        setup.selected = setup.error = None
        setup.next_feedback = setup.next_id = 0
        self.id_client = None
        self.id_deadline = 0
        self.id_hold_request = None
        self.id_session = None
        self.rows.clear()
        self.servo_retry_at.clear()
        self.bus.turn_offsets.clear()
        self.bus.raw_positions.clear()

    def id_tick(self):
        setup = self.id_setup
        if time.monotonic() > self.id_deadline:
            self.end_ids(interrupted=True)
            return
        # Bound the time spent holding the bus lock, including for empty IDs.
        # Between slices a stop command or the owner's heartbeat always gets in.
        until = time.monotonic() + .016
        for _ in range(8):
            setup.tick()
            if not setup.scanning or time.monotonic() >= until:
                break

    def id_command(self, data, client):
        op = data['op']
        setup = self.id_setup
        if (not isinstance(client, str) or not client.strip() or len(client) > 80
                or not client.isascii() or not client.isprintable()):
            raise ValueError('请刷新标定页后再操作')
        if self.drive or self.held or self.owner or self.motion.job or self.bus.original_speeds:
            raise ValueError('请先停止控制、松开标定力矩并确认速度已恢复')
        if setup.active:
            if client != self.id_client:
                raise ValueError('另一标定页正在分配 ID，请在原页面继续')
            if time.monotonic() > self.id_deadline:
                raise ValueError('ID 分配已超时，请重新进入并扫描')
        elif op != 'id_enter':
            raise ValueError('请先进入 ID 分配模式')
        if op == 'id_enter':
            if setup.active:
                return {'message':'当前页面已进入 ID 分配模式'}
            result = super().command(data)
            self.id_client = client
            self.id_session = object()
            self.rows.clear()
            self.servo_retry_at.clear()
            self.id_heartbeat()
            pending = self.id_pending()
            if pending:
                # Never resume a hold or a write on reconnect.
                sid = min(pending)
                setup.found = [sid]
                setup.selected = dict(id=sid, torque=None, position_raw=None,
                                      error='先前未确认松力，请手动松力并重新扫描')
                setup.error = setup.selected['error']
                return {'message':setup.error}
            return result
        if self.id_pending() and op not in ('id_relax','off_all','id_stop'):
            raise ValueError('请先松开已选舵机并确认速度已恢复')
        if op == 'id_exit':
            setup.require_idle()
            if setup.selected and setup.selected['torque'] is True:
                raise ValueError('请先松开所选舵机力矩')
            self.end_ids()
            return {'message':'已退出 ID 分配，恢复关节反馈'}
        if op not in ('id_scan','id_stop') and not self.bus.port:
            raise ValueError('等待舵机串口就绪，请检查供电和连接')
        if op in ('id_change','id_hold','id_relax'):
            selected = setup.selected
            if not selected or selected['id'] != data.get('id'):
                raise ValueError('请先选中要操作的舵机')
            if op != 'id_relax' and (selected['torque'] is not False or setup.error):
                raise ValueError('未确认所选舵机断力，请重新扫描或松力')
        if op == 'id_change':
            new = data.get('new_id')
            if type(new) is not int or new not in studio.IDS:
                raise ValueError('请选择有效的目标关节')
            if new != data.get('id') and new in setup.found:
                raise ValueError('扫描发现目标 ID 已被占用，未写入')
            if new in getattr(setup, 'scan_uncertain', ()):
                raise ValueError('扫描时目标 ID 的回复异常，请检查连接并重新扫描，未写入')
            # ServoSetup also re-reads the source, target, torque and lock under
            # this same bus lock, verifies the result and records both IDs.
        if op == 'id_hold':
            self.id_hold_request = data['id']
        result = super().command(data)
        if op in ('id_relax','off_all'):
            self.id_hold_request = None
        self.id_heartbeat()
        return result

    def command(self, data, client=None):
        if not isinstance(data, dict) or not isinstance(data.get('op'), str):
            raise ValueError('无效操作')
        op = data['op']
        # All disk reads and compilation happen before acquiring the monitor
        # lock. Recheck control ownership below before executing anything.
        editor = None
        if op == 'id_enter' or op == 'reset_turns' or (op in ALLOWED and op != 'confirm_saved_home'):
            if self.drive:
                raise ValueError('请先在控制页断力，释放总线')
            if op == 'id_enter':
                id_bus = self.id_setup.bus
            else:
                editor = self._editor
                if editor is None:
                    module = private(ROOT/'calibration/k230d_editor.py')
                    editor = module.command
                    del module.command  # the single function owns its globals, not vice versa
        with self.lock:
            if op == 'id_enter' or editor is not None:
                if self.drive:
                    raise ValueError('请先在控制页断力，释放总线')
                if editor is not None:
                    self._editor = editor
                elif self.id_setup._bus is None:
                    self.id_setup.bus = id_bus
                self._editor_until = time.monotonic()+4
                self.wake.set()
            if op in ID_COMMANDS or (self.id_setup.active and op == 'off_all'):
                return self.id_command(data, client)
            if self.id_setup.active or self.id_pending():
                raise ValueError('请先在舵机 ID 分配页松力并退出')
            if op in MOTION and not client:
                raise ValueError('请刷新标定页面')
            if op not in MOTION | ALLOWED | {'imu_detect'}:
                raise ValueError('不支持这项舵机操作')
            if self.drive:
                if op == 'off_all':
                    self.drive.event('calibration_off')
                    self.drive.stop()
                    return {'message':'已请求停止控制，等待断力反馈'}
                raise ValueError('请先在控制页断力，释放总线')
            if self.owner and client != self.owner and op not in ('off_all','stop_motion'):
                raise ValueError('请在正在操作的标定页面继续')
            if op in MOTION:
                return self.calibrate(data, client, editor)
            if op == 'confirm_saved_home':
                return self.confirm_saved_home(data)
            if op == 'imu_detect':
                if not self.imu or time.monotonic()-self.imu['at'] > studio.MAX_AGE:
                    raise ValueError('未收到新鲜的 IMU 样本')
                return {'message':'已确认 LSM6DSV16X · I²C0 · 0x6B · SFLP'}
            if op == 'preview' and not isinstance(data.get('profile'), dict):
                raise ValueError('标定格式无效')
            result = super().command(data, editor=editor)
            if op == 'save_one':
                result = {'message':f"ID{data['id']} 的 HOME 和方向已保存，其他关节和 IMU 草稿未变"}
            if op == 'save':
                result = {'message':'已保存到 K230D 本机，未启动运动服务'}
            if op in ('save','save_one') and self.home_review_ids():
                result['message'] += '。请到整机检查确认已保存的 HOME'
            elif op == 'save' and not studio.reference_aligned(self.saved):
                result['message'] += '。整机 HOME 尚未确认，请导入含参考站姿的完整备份或重新记录整机参考站姿'
                result['warning'] = True
            return result

    def state(self, client=None):
        with self.lock:
            owned = self.id_setup.active and bool(client) and client == self.id_client
            if owned and time.monotonic() <= self.id_deadline:
                self.id_heartbeat()
            if client and self.owner == client and time.monotonic() <= self.expires:
                self.expires = time.monotonic()+1.2
            self.active_until = time.monotonic()+3
            self.wake.set()
            data = super().state()
            data['id_setup'].update(owned=owned, busy=self.id_setup.active and not owned)
            data['profile'] = self.file_profile(data['profile'])
            data['profile_saved'] = Path(self.args.profile).is_file()
            notice = self.notice
            if self.held and not self.owner:
                notice = '标定页曾暂停响应，关节仍在保持。请承托机身后手动松力。'
            data.update(usb_monitor=True, notice='请先在控制页断力' if self.drive else notice,
                        controlled=bool(self.drive), claimed=bool(self.held or self.id_pending()),
                        home_ready=Path(self.args.profile).is_file() and studio.reference_aligned(self.saved),
                        home_review_ids=self.home_review_ids(),
                        group_reads=self.bus.group_reads, missing=self.bus.missing,
                        tx_timeouts=self.bus.tx_timeouts,
                        alarm_count=self.alarm_count, invalid_rows=self.invalid_rows)
            return data

    def sample(self, driver):
        try:
            sample = driver.read()
        except BacklogError as exc:
            # The LSM reader already drained a batch. Reject stale orientation
            # without closing UART1 or resetting the entire feedback session.
            self.latest.clear()
            self.history.clear()
            self.imu = None
            self.imu_status.update(connected=False, error=str(exc), ages_ms={})
            return
        for key, (vec, stamp) in sample.items():
            if not all(map(math.isfinite, vec)):
                raise OSError('IMU 数值无效')
            self.latest[key] = (list(vec), stamp)
        now = time.monotonic()
        self.imu_status.update(connected=True, error=None, capabilities=driver.capabilities,
                               ages_ms={k:round((now-v[1])*1000) for k,v in self.latest.items()})
        if not all(k in self.latest and now-self.latest[k][1] <= studio.MAX_AGE
                   for k in ('quat','gyro','accel')):
            self.imu = None
            return
        q, w, a = (self.latest[k] for k in ('quat','gyro','accel'))
        self.imu = dict(quat=q[0], gyro=w[0], acc=a[0], at=min(q[1],w[1]),
                        quat_at=q[1], gyro_at=w[1])
        if not self.history or self.history[-1]['at'] < self.imu['at']:
            self.history.append(self.imu)
            self.history = self.history[-100:]

    def read_row(self, sid):
        previous = self.rows.get(sid)
        super().read_row(sid)
        error = self.rows[sid].get('error')
        if error is not None:
            self.invalid_rows += 1
        if error and '报警码' in error:
            # A complete alarm packet proves the servo is present. Discard its
            # sample and check again on the next tick, never retry it as lost.
            self.alarms[sid] = error
            self.alarm_count += 1
            self.servo_retry_at.pop(sid, None)
        elif error is not None:
            # Even exceptions without a message invalidate the feedback.
            if not error:
                self.rows[sid]['error'] = '未收到有效反馈'
            # Allow one normal poll after a previously healthy joint drops out.
            # Only back off when absent or when a second poll also fails.
            if previous and previous.get('count') is not None:
                self.servo_retry_at.pop(sid, None)
            else:
                self.servo_retry_at[sid] = time.monotonic() + 1
        elif sid in self.alarms:
            last = self.alarms.pop(sid)
            if not self.alarms:
                self.notice = f'上次{last}，已重新读到正常反馈。累计报警 {self.alarm_count} 次'
        if self.alarms:
            self.notice = '、'.join(self.alarms.values()) + '，等待有效反馈'

    def monitoring(self):
        return self.id_setup.active or bool(self.held) or time.monotonic() < self.active_until

    def session(self, id_session=None):
        # Retain exclusive UART ownership until supervised holds are released.
        with ExitStack() as stack:
            self.latest = {}
            self.bus.port = stack.enter_context(k230d.servo_port('/dev/ttyS1'))
            # A single new servo can be provisioned before the IMU is installed.
            # Never start or poll the IMU while the UART is reserved for IDs.
            driver = None
            if id_session is None:
                try:
                    driver = stack.enter_context(k230d.imu_session(self.args.config, resume_robotd=True))
                except (OSError, RuntimeError) as exc:
                    self.imu_status.update(connected=False, error=str(exc))
            stack.callback(self.session_end, id_session)
            previous = time.monotonic()
            while not self.stop.is_set() and not self.drive and self.monitoring():
                start = time.monotonic()
                with self.lock:
                    if self.id_session is not id_session:
                        self.wake.set()
                        return
                    if id_session is not None:
                        self.id_tick()
                        delay = .001 if self.id_setup.scanning else .015
                    else:
                        # A group snapshot is valid for this poll only. Capture/save
                        # commands outside this lock always make their own fresh reads.
                        ids = self.poll_ids(start)
                        try:
                            if len(ids) == len(studio.IDS):
                                self.bus.collect()
                            for sid in ids:
                                self.read_row(sid)
                        finally:
                            self.bus.batch = None
                        if driver:
                            self.sample(driver)
                        self.watchdog()
                        self._retire()
                        self.hz = 1/max(start-previous, .06)
                        previous = start
                        delay = max(.001, .06-(time.monotonic()-start))
                self.stop.wait(delay)

    def session_end(self, id_session=None):
        with self.lock:
            try:
                if self.id_setup.active and (self.id_session is id_session or self.stop.is_set()):
                    self.end_ids(interrupted=True)
                if self.held:
                    self.release()
            finally:
                self.bus.port = None

    def monitor(self):
        while not self.stop.is_set():
            with self.lock:
                self._retire()
                trim = self._trim_pending and not self._busy()
                if trim:
                    self._trim_pending = False
                timeout = None
                if self._editor or self.id_setup._bus is not None:
                    remaining = self._editor_until - time.monotonic()
                    if remaining > 0:
                        timeout = remaining
            if trim:
                try:
                    release_pages()
                except Exception:
                    pass  # Never interrupt the safety monitor for heap cleanup.
            self.wake.wait(timeout)
            self.wake.clear()
            if self.stop.is_set():
                return
            if self.drive:
                try:
                    if self.audio:
                        self.audio.control(True)
                    self.drive.run(self.args.config,self.stop)
                except Exception as exc:
                    self.notice = '运动程序已停止，'+str(exc)
                    guard.emit(self.drive.sid,'drive_error',why=reason(exc))
                finally:
                    if self.audio:
                        self.audio.control(False)
                    with self.lock:
                        self.drive = None
                        self.active_until = time.monotonic()+3
                        self.wake.set()
                continue
            if not self.monitoring():
                continue
            id_session = self.id_session
            try:
                self.session(id_session)
            except Exception as exc:
                with self.lock:
                    if self.id_setup.active and self.id_session is id_session:
                        self.end_ids(interrupted=True)
                    self.notice = str(exc)
                self.wake.wait(1)
            finally:
                with self.lock:
                    self.bus.port = None
                    self.imu = None
                    self.rows.clear()
                    self.servo_retry_at.clear()
                    self.imu_status.update(connected=False, ages_ms={})
                    self.history.clear()
                    self.hz = 0

    def telemetry(self, client=None):
        with self.lock:
            if self.drive:
                active = self.drive.status(client)
                if active is not None:
                    return active
                blocker = '正在切换控制，请稍候'
            else:
                blocker = self.control_blocker()
            data = self.state()
        rows, imu = data['rows'], data['imu'] or {}
        online = [r for r in rows if r.get('count') is not None]
        return dict(backend='K230D', monitor=True, mode='off', enabled=False, blocker=blocker,
                    loop_hz=None, feedback_hz=data['hz'], imu_ok=bool(imu),
                    feedback_age_ms=max((r['age_ms'] for r in online), default=None),
                    health={'battery':{'volts':min((r['voltage'] for r in online), default=None)}},
                    control={'ready':False}, state={}, servo_ids=[r['id'] for r in online],
                    gyro=imu.get('body_gyro', imu.get('gyro')), gravity=imu.get('gravity'),
                    motors=studio.IDS, targets=[None]*len(rows), last_error=data['notice'],
                    angles=[math.degrees(r['angle']) if r['angle'] is not None else None for r in rows],
                    recent_log=data['notice'] or blocker or '准备就绪，请点用网页控制',
                    calibration={'file':self.args.profile,'state':'unknown' if blocker else 'applied'}, rows=rows)

    def board(self):
        try:
            temp = round(gpio.temperature(int((gpio.ZONE/'temp').read_text())), 1)
        except (ValueError, OSError):
            temp = None
        return dict(hostname='EasyDuck · K230D', k230d=True, temperature=temp,
                    wifi=self.wifi.status(), bluetooth={},
                    password_set=net.configured(), fingerprint=self.accounts.fingerprint,
                    imu=self.imu_config['model'], config=str(self.args.config),
                    saved=Path(self.args.profile).is_file(), notice=self.notice)


class WebServer(ThreadingHTTPServer):
    secure = False
    usb_setup = False
    usb_link = False

    def finish_request(self, request, client_address):
        request.settimeout(10)
        try:
            if self.secure:
                with self.app.accounts.ssl.wrap_socket(request,server_side=True) as secure:
                    return super().finish_request(secure,client_address)
            return super().finish_request(request,client_address)
        except (ConnectionError,TimeoutError,net.ssl.SSLError):
            pass


class Handler(SimpleHTTPRequestHandler):
    # A small JSON body follows the headers in a separate TLS record.
    # Do not wait for the peer's delayed ACK before sending it.
    disable_nagle_algorithm = True

    def __init__(self, request, address, server):
        self.secure = server.secure
        self.usb_setup = server.usb_setup
        self.port = 80 if server.server_port==443 else server.server_port
        super().__init__(request, address, server, directory=str(STATIC[self.port]))

    def log_message(self, *_):
        pass

    def handle_one_request(self):
        # Only fully consumed requests opt into a persistent connection.
        self.protocol_version = 'HTTP/1.0'
        super().handle_one_request()

    def reusable(self):
        if self.request_version != 'HTTP/1.1':
            return False
        if 'Transfer-Encoding' in self.headers or 'Upgrade' in self.headers:
            return False
        if any(token.strip().lower() == 'close' for line in self.headers.get_all('Connection', [])
               for token in line.split(',')):
            return False
        lengths = self.headers.get_all('Content-Length', [])
        # Reuse only bodyless calibration polls. Leave command framing unchanged.
        if self.port == 8766 and self.command == 'GET' and self.path == '/api/state':
            return (not lengths or lengths == ['0']) and 'Expect' not in self.headers
        if self.command == 'GET' and self.path == '/api/live':
            return self.port in (80, 9527) and (not lengths or lengths == ['0'])
        if self.port != 9527:
            return False
        # Auxiliary polling shares the browser's control connection pool.
        if self.command == 'GET' and urlsplit(self.path).path in (
                '/api/status', '/api/battery-led', '/api/intercom', '/api/network-addresses'):
            return not lengths or lengths == ['0']
        # Only reuse a POST connection after consuming its entire body.
        return (self.command == 'POST' and self.path in ('/api/command', *sound.BINARY)
                and len(lengths) == 1 and lengths[0].isascii() and lengths[0].isdigit())

    def end_headers(self):
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
        super().end_headers()

    def reply(self, data, code=200, mime='application/json; charset=utf-8'):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        if code == 200 and self.reusable():
            self.protocol_version = 'HTTP/1.1'
            self.close_connection = False
            self.connection.settimeout(3)
        self.send_response(code)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def local(self, write=False):
        host = self.headers.get('Host', '')
        valid = {f'{h}:{self.port}' for h in LOCAL}
        if self.port == 80:
            valid.update(LOCAL)
        if getattr(self,'secure',False):
            ip, port = self.server.server_address
            valid = {f'{name}:{port}' for name in (ip, WIFI_NAME)}
            if port == 443:
                valid.update((ip, WIFI_NAME))
        if self.server.usb_link:
            valid = {f'{usb_onboarding.IP}:{self.server.server_port}'}
            if self.usb_setup:
                valid.add(usb_onboarding.IP)
        if host not in valid:
            return False
        if write:
            binary = self.port == 9527 and self.path in sound.BINARY
            mime = 'application/octet-stream' if binary else 'application/json'
            return (self.headers.get('Origin') == ('https://' if getattr(self,'secure',False) else 'http://')+host
                    and self.headers.get_content_type() == mime
                    and not self.headers.get('Transfer-Encoding'))
        return self.headers.get('Sec-Fetch-Site') != 'cross-site' or self.headers.get('Sec-Fetch-Mode') == 'navigate'

    def redirect(self, target):
        host = self.headers['Host'].split(':')[0]
        self.send_response(302)
        self.send_header('Location','https://'+host+'/login?target='+target)
        self.send_header('Content-Length','0')
        self.end_headers()

    def do_HEAD(self):
        self.send_error(405)

    def do_GET(self):
        if not self.local():
            return self.reply({'error':'请求来源不匹配'},403)
        url = urlsplit(self.path)
        path, app = url.path, self.server.app
        usb_authenticated = self.usb_setup and app.accounts.valid(self.headers.get('Cookie',''))
        if self.secure:
            if self.port==80 and path=='/login':
                page=(STATIC[80]/'login.html').read_text(encoding='utf-8').replace('__USER__','root')
                page=page.replace('配置 Wi-Fi 与 PS5 蓝牙手柄','请用 USB 页设置的 root 密码登录').replace('value="root"','value="root" readonly')
                return self.reply(page.encode(),mime='text/html; charset=utf-8')
            public = self.port==80 and path in ('/static/setup.js','/static/i18n.js','/static/setup.css')
            if self.usb_setup:
                public = public or path in ('/', '/index.html', '/api/status', '/api/network-addresses',
                                            '/navigation-client.js', '/k230d.js', '/navigate') or path.startswith('/api/jobs/')
            if not public and not app.accounts.valid(self.headers.get('Cookie','')):
                if path.startswith('/api/'):
                    return self.reply({'message':'请先登录','detail':'请先登录','error':'请先登录'},401)
                return self.redirect({80:'setup',9527:'control',8766:'calibration'}[self.port])
        if path == '/api/network-addresses':
            host = self.headers['Host'].split(':')[0]
            return self.reply({'wifi_host':net.address() if self.secure and not self.server.usb_link and host != WIFI_NAME else ''})
        if self.port in (80, 9527) and path in ('/api/persona', '/api/emotion'):
            # Secure listeners already checked the session. Never expose profiles on loopback HTTP.
            if not self.secure:
                return self.reply({'error':'login'}, 401)
            if path == '/api/persona':
                try:
                    return self.reply(app.live.persona_snapshot())
                except (LiveError, OSError, ValueError):
                    return self.reply({'error':'storage'}, 503)
            if not PLANNER_URL:
                return self.reply({'ok':False, 'error':'disabled'})
            try:
                import urllib.request
                with urllib.request.urlopen(PLANNER_URL + '/v1/state?user_id=default', timeout=1) as response:
                    state = json.loads(response.read(65536).decode('utf-8'))
            except (OSError, ValueError, RecursionError):
                return self.reply({'ok':False, 'error':'unavailable'})
            return self.reply(state)
        if self.port in (80, 9527) and path == '/api/live':
            if self.headers.get('X-Reply-Timing') == '1':
                return self.reply({'turns': app.live.recent_timings()})
            return self.reply(app.live.snapshot())
        if self.port == 80:
            if path == '/api/status':
                data=app.board()
                if self.usb_setup:
                    data['usb_authenticated']=usb_authenticated
                if not self.usb_setup or usb_authenticated:
                    data['live']=app.live.snapshot()
                data['usb_only']=self.usb_setup or not self.secure
                if self.secure and not self.usb_setup:
                    data['wifi']['networks']=[]
                return self.reply({'ok':True, 'data':data})
            if path.startswith('/api/jobs/') and (self.usb_setup or not self.secure):
                job=app.wifi.jobs.get(path.split('/')[-1])
                return self.reply(job or {'message':'任务不存在'},200 if job else 404)
            if path == '/api/board.toml':
                return self.reply(app.args.config.read_bytes(), mime='text/plain; charset=utf-8')
            if path in ('/navigate','/login'):
                query = parse_qs(url.query)
                target = query.get('target',['setup'])[0]
                ids = target == 'servo_setup'
                if ids:
                    target = 'calibration'
                if target not in PORTS:
                    return self.send_error(404)
                lang = query.get('lang',[''])[0]
                host = self.headers['Host'].split(':')[0]
                port = (443 if self.secure else 80) if target=='setup' else PORTS[target]
                scheme = 'https' if self.secure else 'http'
                dest = f'{scheme}://{host}:{port}/'
                self.send_response(302)
                self.send_header('Location',dest+('?lang='+lang if lang in ('en','zh-CN') else '')
                                 + ('#servo-id' if ids else ''))
                self.send_header('Content-Length','0')
                self.end_headers()
                return
        elif self.port == 9527:
            if path == '/api/connection':
                drive = app.drive
                if drive is None:
                    return self.reply({'detail':'请先接管控制'},409)
                return drive.serve_connection(self)
            if path == '/api/status':
                return self.reply(app.telemetry(self.headers.get('X-Control-Id')))
            if path == '/api/intercom':
                return self.reply({'enabled': app.audio is not None, 'stream': False,
                                   'sessionAuth': True, 'httpsHost': usb_onboarding.IP if self.server.usb_link else WIFI_NAME, 'httpsPort': 9527})
            if path == '/api/battery-led':
                return self.reply({'enabled':False,'available':False})
        elif path == '/api/state':
            return self.reply(app.state(self.headers.get('X-Control-Id')))
        if path == '/camera.js':
            if self.port != 9527 or not self.secure:
                return self.send_error(404)
            return self.reply((ROOT/'deploy/k230d_preview.js').read_bytes(), mime='text/javascript; charset=utf-8')
        if self.secure and self.port in (80, 9527) and path == '/emotion-editor.js':
            return self.reply((ROOT/'deploy/emotion/editor.js').read_bytes(), mime='text/javascript; charset=utf-8')
        if path in ('/navigation-client.js','/k230d.js'):
            return self.reply((ROOT/'deploy'/path[1:]).read_bytes(), mime='text/javascript; charset=utf-8')
        if path in ('/','/index.html'):
            page = (STATIC[self.port]/'index.html').read_text(encoding='utf-8')
            page = page.replace('__SETUP_PORT__','443' if self.secure else '80').replace('__CSRF__','')
            page = page.replace('<head>', '<head><meta name="k230d-usb" content="1"><script defer src="/k230d.js"></script>',1)
            if self.secure and self.port in (80, 9527) and (not self.usb_setup or usb_authenticated):
                flag = ' data-emotion="1"' if PLANNER_URL else ''
                editor = f'<script defer src="/emotion-editor.js"{flag}></script>'
                page = page.replace('</head>', editor + '</head>', 1)
            if self.usb_setup:
                page = page.replace('<head>', '<head><meta name="k230d-usb-onboarding" content="1">', 1)
            return self.reply(page.encode(),mime='text/html; charset=utf-8')
        if self.port == 80:
            if not path.startswith('/static/'):
                return self.send_error(404)
            path = path[len('/static'):]
        if (not path.startswith('/') or any(s in ('','.','..') for s in path[1:].split('/'))
                or not path.endswith(('.css','.js','.json','.stl')) or '%' in path or '\\' in path):
            return self.send_error(404)
        self.path = path
        super().do_GET()

    def cookie(self,token):
        self.send_response(200)
        age=28800 if token else 0
        self.send_header('Set-Cookie',f'{net.COOKIE}={token}; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age={age}')
        body = b'{"ok":true}'
        self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        lengths = self.headers.get_all('Content-Length', [])
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit():
            raise ValueError('请求大小无效')
        n = int(lengths[0])
        if not 0 < n < 4096:
            raise ValueError('请求大小无效')
        raw = self.rfile.read(n)
        if len(raw) != n:
            raise ValueError('请求体不完整')
        data=json.loads(raw)
        if not isinstance(data,dict):
            raise ValueError('请求格式无效')
        return data

    def intercom(self):
        audio = self.server.app.audio
        if audio is None:
            return self.reply({'detail':'intercom_audio_failed'},503)
        try:
            if self.path == '/api/intercom/open':
                if self.body():
                    raise ValueError('unexpected fields')
                return self.reply({'token':audio.open()})
            mode = self.path.rsplit('/',1)[1]
            lengths = self.headers.get_all('Content-Length', [])
            if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit():
                raise ValueError('invalid size')
            size = int(lengths[0])
            if size and (mode != 'talk' or size > sound.PACKET or size % 2):
                raise ValueError('invalid frame')
            data = self.rfile.read(size)
            if len(data) != size:
                raise ValueError('short frame')
            result = audio.exchange(self.headers.get('X-Intercom-Token',''), mode, data)
            return self.reply(result, mime='application/octet-stream')
        except sound.IntercomError as exc:
            return self.reply({'detail':str(exc)},exc.status)
        except ValueError:
            return self.reply({'detail':'intercom_invalid'},400)

    def do_POST(self):
        if not self.local(write=True):
            return self.reply({'error':'请求来源不匹配'},403)
        accounts=self.server.app.accounts
        if self.secure and self.port==80 and self.path=='/api/login':
            try:
                token=accounts.login(self.client_address[0],self.body())
            except (ValueError,OSError,TypeError):
                token=None
            if not token:
                return self.reply({'ok':False,'message':'账号或密码错误，连续失败请稍后再试'},401)
            return self.cookie(token)
        setup_write = self.usb_setup and self.path in ('/api/account','/api/wifi/scan','/api/wifi/connect')
        if self.secure and not setup_write and not accounts.valid(self.headers.get('Cookie','')):
            return self.reply({'message':'请先登录','error':'请先登录','detail':'请先登录'},401)
        if self.path == '/api/camera/preview':
            if (not self.secure or self.port != 9527
                    or self.headers.get('Sec-Fetch-Site', 'same-origin') != 'same-origin'
                    or any(len(self.headers.get_all(name, [])) != 1 for name in ('Host','Origin','Content-Type'))
                    or 'Transfer-Encoding' in self.headers or 'Upgrade' in self.headers):
                return self.reply({'error':'origin'}, 403)
            try:
                if self.body() != {}:
                    raise ValueError()
            except (TypeError, ValueError, RecursionError, OSError):
                return self.reply({'error':'invalid'}, 400)
            return k230d_camera.serve(self)
        if self.secure and self.port==80 and self.path=='/api/logout':
            if self.headers.get('Content-Length','0') != '0':
                try:
                    self.body()
                except (ValueError, OSError):
                    return self.reply({'message':'无效的退出请求'},400)
            accounts.valid(self.headers.get('Cookie',''),logout=True)
            return self.cookie('')
        if self.port in (80, 9527) and self.path in ('/api/persona', '/api/persona/reset'):
            if not self.secure:
                return self.reply({'error':'login'}, 401)
            try:
                profile = self.body()
                if self.path == '/api/persona/reset':
                    if profile:
                        raise ValueError('Unexpected reset fields')
                    return self.reply(self.server.app.live.reset_persona())
                return self.reply(self.server.app.live.save_persona(profile))
            except (ValueError, TypeError, RecursionError):
                return self.reply({'error':'invalid'}, 400)
            except (LiveError, OSError):
                return self.reply({'error':'storage'}, 503)
        if self.port in (80, 9527) and self.path == '/api/live':
            try:
                return self.reply(self.server.app.live.request(self.body()), 202)
            except LiveError as exc:
                return self.reply({'error':exc.args[0]}, 409)
            except (ValueError, TypeError, RecursionError):
                return self.reply({'error':'invalid'}, 400)
        if self.port==80 and (self.usb_setup or not self.secure):
            try:
                if self.path=='/api/account':
                    return self.reply(accounts.password(self.body()))
                if self.path in ('/api/wifi/scan','/api/wifi/connect'):
                    if self.path.endswith('/connect') and not net.configured():
                        return self.reply({'message':'请先在 USB 页设置 root 密码'},409)
                    return self.reply(self.server.app.wifi.start(self.path.split('/')[-1],self.body()),202)
            except ValueError as exc:
                return self.reply({'message':str(exc)},400)
            except Exception:
                return self.reply({'message':'操作未完成，请检查设备状态'},503)
        client = self.headers.get('X-Control-Id')
        if self.port == 9527 and self.path in ('/api/intercom/open', *sound.BINARY):
            return self.intercom()
        if self.port == 9527 and self.path.startswith('/api/'):
            try:
                seq = int(self.headers.get('X-Control-Sequence','0'))
                result = self.server.app.control(self.path[5:],self.body(),client,seq)
            except (ValueError, TypeError, KeyError, OSError, OverflowError) as exc:
                return self.reply({'detail':str(exc)},409)
            return self.reply(result)
        if self.port != 8766 or self.path != '/api/command':
            return self.reply({'detail':'只读模式','message':'只读模式'},403)
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size < 32768:
                raise ValueError('请求大小无效')
            self.reply(self.server.app.command(json.loads(self.rfile.read(size)),client))
        except (ValueError, TypeError, AttributeError, KeyError, OSError, OverflowError) as exc:
            self.reply({'error':str(exc)},400)


# A simultaneous camera + 6 MiB pressure trial failed at 19760 KiB.
# Gate only a new MVX allocation under control, after releasing local ISP buffers.
VIDEO_MIN_KIB = 22 * 1024


def check_video_memory(app, report):
    if app.drive is None:
        return
    try:
        with open('/proc/meminfo', 'rb') as mem:
            available = next(int(row.split()[1]) for row in mem if row.startswith(b'MemAvailable:'))
    except (OSError, ValueError, IndexError, StopIteration):
        available = 0
    report['video_available_kib'] = available
    if available < VIDEO_MIN_KIB:
        report['memory_guard'] = True
        raise OSError('low video memory')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--state', type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    ensure_certificate(args.state/'https.pem')
    # Return unused parser/compiler pages before any control or media threads run.
    # The factory image runs Python from source and has no swap.
    import ctypes
    import gc
    gc.collect()
    try:
        trim = ctypes.CDLL(None).malloc_trim
        trim.argtypes = [ctypes.c_size_t]
        trim.restype = ctypes.c_int
        trim(0)
    except (AttributeError, OSError):
        pass
    app = Monitor(args.state/'robotd.toml', args.state)
    # During a service upgrade only, carry over the completed IMU samples
    # if they reproduce the saved rotation. Never load old poses on boot.
    snapshot = os.environ.pop('EASYDUCK_RESUME_IMU_SAMPLES', None)
    if snapshot:
        poses = json.loads(Path(snapshot).read_bytes())
        mount, _ = studio.solve_mount(poses)
        cfg = studio.imu_calibration(app.saved,app.imu_config['model'])
        if cfg.get('mount_valid') and mount == cfg['mount']:
            app.samples = poses
    done = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: done.set())
    with ExitStack() as stack:
        servers = [stack.enter_context(WebServer(('127.0.0.1', p),Handler))
                   for p in STATIC if p != 80]
        if sound.available():
            app.audio = sound.Audio()
            stack.callback(app.audio.shutdown)
        app.camera = k230d_camera.SharedCamera(
            lambda stats: helper(VIDEO, stats),
            lambda stats: helper(VIDEO, stats, preview_jpeg=True),
            lambda report: check_video_memory(app, report), isp=k230d_isp.ISP())
        stack.callback(app.camera.shutdown)
        app.live = Live(app.audio, app.speech, args.state / 'conversation.key', app.call_motion,
                        camera_pool=app.camera, trim_idle=app.trim_idle,
                        settings_path=args.state / 'conversation-settings.json',
                        head_gesture=app.head_gesture,
                        persona_path=args.state / 'emotion-persona.json', planner_url=PLANNER_URL)
        guard.start(app)
        stack.callback(guard.close)
        trace.bind(lambda: app.drive)
        stack.callback(app.live.shutdown)
        app.thread.start()
        stack.callback(app.close)
        for server in servers:
            server.app = app
            threading.Thread(target=server.serve_forever, args=(.15,), daemon=True).start()
            stack.callback(server.shutdown)
        listener=threading.Thread(target=net.wireless,args=(app,done,lambda addr: WebServer(addr,Handler)),daemon=True)
        listener.start()
        usb_listener=threading.Thread(target=usb_onboarding.watch,
                                     args=(app,done,lambda addr: WebServer(addr,Handler)),daemon=True)
        usb_listener.start()
        done.wait()
        usb_listener.join(3)
        listener.join(3)


if __name__ == '__main__':
    main()
