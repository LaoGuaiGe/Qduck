"""Passive EasyDuck recorder. Never issue commands or query a device."""
from collections import deque
import json
import os
from pathlib import Path
import re
import socket
import threading
import time

RUN = Path('/run/easyduck-guard.jsonl')
HISTORY = Path('/opt/easyduck-k230d/guard-records/last.jsonl')
MAX = 128 * 1024
# Only these explicit tokens from robotd or the UI are ever serialized.
POLICIES = ('xgo_walk','xgo_hold','xgo_off','xgo_getup','xgo_default_pose',
            'xgo_posture','xgo_recovery','low_battery_sitting','low_battery_locked',
            'held','homing','fallen_hold','limp_fall','limp_pose','walk','posture')
REASONS = ('no_pad','pad_connected','web_connected','web_disconnected','web_timeout',
           'web_selected','neutral_required','not_neutral','switching','waiting_neutral',
           'waiting_for_neutral','no_source','disconnected','timeout','none','selected',
           'boot_waiting_for_pad','pad_priority','manual_web','pad_unavailable_web','no_controller')
STAGES = ('feedback','output','gain','transmit')
ANSI = re.compile(rb'\x1b\[[0-9;]*m')
FIELDS = re.compile(rb'\b(feedback_age_ms|command_age_ms|imu_ready|consecutive|id|status|battery_v)=(true|false|[0-9]{1,12}(?:\.[0-9]{1,8})?)\b')
SIGNALS = (
    (b'servo status alarm; feedback withheld','servo_alarm'),
    (b'bus read failed','bus_read_failed'),
    (b'xgoduck disarm:', 'xgo_disarm'),
    (b'low battery: preempting', 'low_battery_sit'),
    (b'low battery: torque off', 'low_battery_off'),
    (b'torque-off unconfirmed','torque_unconfirmed'),
    (b'torque-off not confirmed','torque_unconfirmed'),
    (b'cannot cut torque; the robot is still powered','torque_unconfirmed'),
    (b'cannot enable torque','arm_failed'),
    (b'motor output failed','output_failed'),
    (b'orientation older than','imu_old'),
    (b'IMU feedback unavailable','imu_unavailable'),
    (b'robot.relax: torque off','relax_off'),
    (b'inference failed','inference_failed'),
    (b'panicked at','panic'),
)
CODES = re.compile(r'(?:k230d|m2):(feedback|imu|command|deadline|arm|output|inference|low_battery|manual|park|link_lost)'
                   r'(?::([0-9]{1,12})\b)?(?=[:\s]|$)')
MESSAGES = {
    '控制页已断开，请重新接管':'inactive_timeout',
    '控制页长时间断开，已退出控制，请重新接管':'parked',
    '断联坐下超时，请核对断力状态':'park_timeout',
    '网页控制权已失效，请重新接管':'lease_lost',
    '运动程序启动失败':'start_failed',
    '运动程序退出，请检查力矩状态':'process_exit',
    '由另一页面控制或正在退出':'other_or_stopping',
    '请等待网页接管完成':'not_started',
    '已忽略过期指令':'stale_sequence',
    '断联后正在坐下断力，请稍后重新接管':'parking',
    '连接恢复，请先松开行走和转向摇杆':'center_required',
    '正在等待当前关节、IMU、网页指令和模型就绪':'not_ready',
    '请先点用网页控制':'no_owner',
    '请先在此页面接管控制':'no_owner',
    '当前由手柄控制，或正在等待摇杆归零':'not_ready',
    '请刷新控制页':'invalid_client',
    '请在舵机 ID 分配页确认松力并退出':'id_pending',
}


def choice(value, options):
    return value if isinstance(value, str) and value in options else 'unknown'


def number(value):
    return value if type(value) in (int, float, bool) and -1e15 < value < 1e15 else None


def age(now, stamp):
    return round((now-stamp)*1000) if stamp else None


def fault(value):
    if isinstance(value, str):
        m = CODES.match(value)
        if m:
            code, duration = m.groups()
            return dict(code=code, duration_ms=int(duration) if duration and code in ('deadline','command') else None)
    return None


def parse_warning(raw):
    # Never copy raw diagnostics, syscall strings, URLs, credentials or input.
    line = ANSI.sub(b'', raw)
    if b'K230D: manual re-arm required' in line:
        data = fault(line.partition(b'reason=')[2][:96].decode('ascii','ignore')) or {'code':'unknown'}
        return dict(signal='disarm', **data)
    for marker, name in SIGNALS:
        if marker in line:
            fields = {'signal': name}
            for key, value in FIELDS.findall(line):
                fields[key.decode()] = (value == b'true' if value in (b'true',b'false')
                                        else float(value) if b'.' in value else int(value))
            return fields
    return None


def _proc(pid):
    data = Path('/proc',str(pid),'stat').read_bytes().rsplit(b') ',1)
    nums = data[1].split()
    return data[0].partition(b'(')[2], int(nums[11])+int(nums[12])


def _children(drive,app):
    # Not all K230D kernels expose CONFIG_CHECKPOINT_RESTORE (children).
    pids = {drive.pid, getattr(getattr(getattr(getattr(app,'camera',None),
                     'isp',None),'proc',None),'pid',None)}
    for task in os.listdir('/proc/self/task')[:48]:
        try:
            with open('/proc/self/task/'+task+'/children','rb') as f:
                pids.update(int(n) for n in f.read(512).split())
        except OSError:
            continue
    pids.discard(None)
    return pids


def resources(app, drive):
    # Cumulative counters. The host computes deltas against the monotonic clock.
    stats = {}
    with open('/proc/stat','rb') as f:
        cpu = [int(n) for n in f.readline().split()[1:9]]
        stats.update(cpu=sum(cpu), idle=cpu[3], iowait=cpu[4], system=cpu[2],
                     irq=cpu[5]+cpu[6])
    for path, names in (('/proc/meminfo',('MemAvailable','CmaFree','Dirty','Writeback')),
                        ('/proc/vmstat',('pgmajfault','oom_kill','workingset_refault_file',
                                         'pgscan_direct','pswpin','pswpout')),
                        ('/proc/self/status',('voluntary_ctxt_switches','nonvoluntary_ctxt_switches'))):
        with open(path,'rb') as f:
            for row in f:
                k = row.split(None,1)[0].rstrip(b':').decode('ascii','ignore')
                if k in names or k.startswith('allocstall'):
                    stats[k] = int(row.split()[1])
    stats['web_ticks'] = _proc('self')[1]
    for pid in _children(drive,app):
        try:
            name,ticks = _proc(pid)
        except (OSError, ValueError, IndexError):
            continue
        tag = {b'robotd':'robot', b'k230d-live-audi':'audio', b'k230d-live-came':'camera',
               b'isp_media_serve':'isp'}.get(name)
        if tag:
            stats[tag+'_pid'] = pid
            stats[tag+'_ticks'] = ticks
    return stats


class Recorder:
    def __init__(self, path=RUN, archive=HISTORY):
        self.path, self.archive = Path(path), Path(archive) if archive else None
        self.queue = deque(maxlen=256)
        self.channels = {}
        self.running = False
        self.thread = self.app = None
        self.lost = self.errors = 0
        self.samples = 0
        self.recent = deque(maxlen=48)
        self.first = {}
        self.finished = {}

    def start(self, app):
        try:
            self.app = app
            self.running = True
            self.thread = threading.Thread(target=self._run, name='guard-log', daemon=True)
            self.thread.start()
            self.emit(0,'service_start')
        except Exception:
            self.running = False
            self.thread = None

    def emit(self, sid, event, **fields):
        # No application lock, wake-up syscall, formatter or filesystem here.
        if self.running:
            if len(self.queue) == self.queue.maxlen:
                self.lost += 1
            self.queue.append((time.monotonic_ns()//1000000,sid,event,fields))

    def tap(self, sid):
        if not self.running:
            return None
        try:
            # robotd restores SIGPIPE to default. Datagram writes never wait
            # on a reader and a vanished peer cannot signal the child.
            rx,tx = socket.socketpair(socket.AF_UNIX,socket.SOCK_DGRAM)
            rx.setblocking(False)
            tx.setblocking(False)
            tx.setsockopt(socket.SOL_SOCKET,socket.SO_SNDBUF,16384)
            self.channels[sid] = [rx,b'',False]
            return tx
        except Exception:
            self.emit(sid,'tap_unavailable')
            return None

    def detach(self,sid):
        ch = self.channels.get(sid)
        if ch is not None:
            ch[2] = True

    def close(self):
        self.emit(0,'service_stop')
        self.running = False
        if self.thread:
            self.thread.join(1.5)

    def _drain(self):
        for sid,ch in tuple(self.channels.items()):
            rx = ch[0]
            detached = ch[2]
            for _ in range(64):
                try:
                    data = rx.recv(4096)
                except BlockingIOError:
                    if detached:
                        rx.close()
                        self.channels.pop(sid,None)
                    break
                except OSError:
                    rx.close()
                    self.channels.pop(sid,None)
                    break
                lines = (ch[1]+data).split(b'\n')
                ch[1] = lines.pop()[-4096:]
                for line in lines:
                    fields = parse_warning(line)
                    if fields:
                        self._record(time.monotonic_ns()//1000000, sid, 'native', fields)

    def _sample(self,drive,now,lag):
        sid = drive.sid
        record = dict(interval_ms=lag, command_ms=age(now, drive.last),
                      pong_ms=age(now,drive.last_pong),local_ms=age(now,drive.last_local),
                      active=drive.active, started=drive.started, lost=self.lost, errors=self.errors)
        live = getattr(getattr(self.app,'live',None),'status',{})
        camera = getattr(self.app,'camera',None)
        record.update(ai=choice(live.get('state'), ('off','connecting','audio','video','error','reconnecting')),
                      preview=getattr(camera,'viewer',None) is not None,
                      ai_camera=getattr(camera,'reader',None) is not None)
        if drive.gateway:
            g = drive.gateway
            snap = g.snapshot
            state = snap.state
            loop = state.get('loop') or {}
            record.update(state_ms=age(now,snap.received), state_error=bool(snap.error),
                          session_ms=age(now,g.session_at),command_age_ms=age(now,g.heartbeat),
                          owner=bool(g.owner),ready=bool(g.control.get('ready')),
                          policy=choice(state.get('policy'),POLICIES), enabled=bool(state.get('enabled')),
                          hz=number(loop.get('hz')), missed=number(loop.get('missed')),
                          volts=number((snap.health.get('battery') or {}).get('volts')))
            reason = fault(snap.health.get('torque_off_reason'))
            if not reason:
                reasons = (state.get('move') or {}).get('limited_by') or ()
                reason = next((item for value in reasons if (item := fault(value))), None)
            if reason:
                record['torque_off'] = reason
            pose = snap.health.get('k230d_last_pose')
            if isinstance(pose, dict):
                record['stand_pose'] = {
                    'stage': choice(pose.get('stage'), ('output','gain','transmit','error','other')),
                    **{name: number(pose.get(name)) for name in
                       ('at_us','read_us','enter_us','request_us','output_us','elapsed_us',
                        'cpu_us','majflt','nvcsw','nivcsw')},
                }
        try:
            record.update(resources(self.app,drive))
        except Exception:
            record['partial'] = True
        self._record(round(now*1000),sid,'sample',record)
        self.samples += 1

    @staticmethod
    def _write(path,raw,limit,replace=False):
        if path.is_symlink():
            return
        if path.exists() and (replace or path.stat().st_size+len(raw)>limit):
            os.replace(path,str(path)+'.1')
        flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY
        flags |= getattr(os,'O_NOFOLLOW',0) | getattr(os,'O_NONBLOCK',0)
        fd = os.open(path,flags,0o600)
        try:
            if os.write(fd,raw) != len(raw):
                raise OSError('short write')
        finally:
            os.close(fd)

    def _record(self,ms,sid,event,fields):
        if event == 'process_exit':
            fields.update(lost=self.lost, errors=self.errors)
        row = dict(ms=ms,sid=sid,ev=event,**fields)
        raw = (json.dumps(row,separators=(',',':'),allow_nan=False)+'\n').encode('ascii')
        if sid:
            if event in ('process_start','limit','watchdog','lease_loss','lease_failure',
                         'process_exit','native','state_off','command_gap','watch_late'):
                key = (sid, event,fields.get('signal'))
                if key not in self.first and len(self.first)<32:
                    self.first[key] = raw
            self.recent.append((sid,raw))
            if event=='process_exit':
                self.finished[sid] = ms
        try:
            self._write(self.path,raw,MAX)
        except OSError:
            self.errors += 1

    def _archive(self,force=False):
        for sid,stamp in tuple(self.finished.items()):
            if not force and (sid in self.channels or time.monotonic_ns()//1000000-stamp<300):
                continue
            self.finished.pop(sid,None)
            rows = [self.first.pop(k) for k in tuple(self.first) if k[0]==sid]
            rows.extend(r for n,r in self.recent if n==sid and r not in rows)
            rows.sort(key=lambda row:json.loads(row)['ms'])
            if not self.archive or self.app.drive is not None or not rows:
                continue
            # Persist only once, after wait() confirmed exit and only while idle.
            if self.archive.parent.is_symlink():
                continue
            self.archive.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            if self.app.drive is None:
                self._write(self.archive,b''.join(rows)[:65536].rpartition(b'\n')[0]+b'\n',
                            65536,replace=True)

    def _tick(self,final=False):
        self._drain()
        for _ in range(256):
            if not self.queue:
                break
            self._record(*self.queue.popleft())
        now = time.monotonic()
        self.tick_ms = round(now*1000)
        drive = self.app.drive
        if drive and now-self.sample_at>=.5:
            lag = round((now-self.sample_at)*1000) if self.sample_at else None
            self.sample_at = now
            self._sample(drive,now,lag)
        if not drive:
            self.sample_at = 0
        self._archive(final)

    def _run(self):
        try:
            tid = threading.get_native_id()
            if os.getpriority(os.PRIO_PROCESS,tid)<10:
                os.setpriority(os.PRIO_PROCESS,tid,10)
        except (AttributeError,OSError):
            pass
        self.sample_at = 0
        self.tick_ms = 0
        while True:
            final = not self.running
            try:
                self._tick(final)
            except Exception:
                self.errors += 1
            if final:
                break
            time.sleep(.08 if self.app.drive or self.channels else .35)
        for channel in self.channels.values():
            channel[0].close()
        self.channels.clear()
