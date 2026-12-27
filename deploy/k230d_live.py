"""Opt-in K230D calls. Only a key explicitly saved by the operator can persist."""
from collections import deque
from contextlib import contextmanager, nullcontext
import json
import os
import re
from pathlib import Path
import socket
import ssl
import subprocess
import tempfile
import threading
import time

from deploy import moss_live as wire
from deploy.emotion.config import PersonaStore
from deploy.emotion.personality import load_persona, render_persona
from deploy.moss_live import LiveError
from deploy.k230d_trace import trace
from deploy.k230d_demand import private, release_pages

M2_MEDIA = os.environ.get('EASYDUCK_MEDIA_PLATFORM') == 'm2'
BIN = Path(__file__).resolve().parent if M2_MEDIA else Path(__file__).resolve().parents[1] / 'bin'
CA = Path('/etc/ssl/certs/ca-certificates.crt') if M2_MEDIA else BIN / 'moss-ca.pem'
AUDIO = BIN / 'k230d-live-audio'
VIDEO = BIN / 'k230d-live-camera'
AV_REPORT = Path('/run/easyduck-av.json')


DEFAULT_SETTINGS = dict(style='natural', turn='normal')
STYLES = {
    'playful': '用俏皮友好的短句聊天。通常回答一两句话，偶尔用轻松的语气词。',
    'natural': '像日常聊天一样自然回答。用口语，句子长短随话题调整。',
    'direct': '直说重点，尽量一两句讲清楚。少用寒暄和语气词。',
}
TURN_PRESETS = ('eager', 'normal', 'cautious')


# Compile static SHIP7 rules at service startup, before a call can race
# the handshake. Events owns its rule definitions. Seed Python's normal
# regex cache without retaining the private module or creating a session.
try:
    private(Path(__file__).with_name('k230d_events.py'))
except Exception:
    # An incomplete voice installation must not take down the control page.
    # Normal per-call loading reports the failure to the caller.
    pass


_RESULT_QUERY = re.compile(
    r'(?:你)?(?:刚才|刚刚|上次|之前)?(?:你)?(?:有没有|有没)?'
    r'(?:(?:点|摇|歪)(?:了|点|摇|歪)?头|动作(?:完成|成功)|做完)(?:了)?(?:吗|么|没|没有|了吗)')


# Parse the whole final request. A verb with an explicit repeat marker
# can omit its object. A bare repeat has to be resolved by the live call.
_ADDRESS = (
    r'(?:哦|嗯|啊|哎|那好|好)?(?:那(?:么)?|我说的是|我是说)?'
    r'(?:小鸭子?|鸭鸭|easyduck)?(?:请你?|麻烦你?|你能不能|你能|你可以|你)?'
    r'(?:帮我|给我|给他|我让你|我叫你)?(?:现在)?(?:先)?')
_ONCE = r'(?:一次|一遍|一回)'
_AMOUNT = r'(?:个|一?下|次|' + _ONCE + r')'
_ENDING = (r'(?:让我看看|给我看看?|试试|试一下|试一试|看看)?'
           r'(?:可以吗|好不好|好吗|吗|吧|呀|啊|呢|呗|嘛)?')
_REPEAT = re.compile(_ADDRESS + r'再(?:来|做|重复)(?:一遍|一次|一回)' + _ENDING)
_SHAKE_AGAIN = re.compile(_ADDRESS + r'再来?(?:轻轻地?|慢慢地?)?摇' + _ONCE + _ENDING)
_HEAD_REQUEST = re.compile(
    _ADDRESS + r'(?:再来?|来再?)?(?:轻轻地?|轻|慢慢地?)?'
    r'(?:(?P<nod>(?:上下)?点(?:一?点|' + _AMOUNT + r')?(?:你的)?头)|'
    r'(?P<shake>(?:左右|向?左|往左)?摇(?:一?摇|' + _AMOUNT + r'|两下)?(?:你的)?头(?:表示不同意)?)|'
    r'(?P<tilt>(?:把头)?(?:往|向|朝)?(?P<side>[左右])?歪(?:一?歪|' + _AMOUNT + r')?(?:头|脑袋)?)|'
    r'(?:(?:把头)?转头?)?(?:往|向|朝)?(?P<look>[左右])(?:边|面|侧)?看(?:看|一看|一?下)?|'
    r'(?:把头转|转头)(?:往|向|朝)?(?P<turn>[左右])(?:边|面|侧)?|'
    r'看(?:看|一看|一?下)?(?P<target>[左右])(?:边|面|侧)?)'
    r'(?:一?下|' + _ONCE + r')?' + _ENDING
)


# Require a complete, narrow lead-in. Never extract the last verb from
# reported speech, a conditional agreement or an arbitrary correction.
_COMMAND_PREFIX = re.compile(
    r'^(?:(?:现在)?(?:请)?(?:你)?(?:现在)?(?:下发|发送|发出)(?:一个)?(?:命令|指令)(?:让|叫)(?:它|小鸭子?|鸭鸭)'
    r'|(?:哎|唉|咦|诶|啊)?你(?:怎么|为什么|咋)(?:还)?(?:摇|点|歪)(?:不了头?|不动头?)'
    r'(?:了)?(?:啊|呀|呢)?[？?](?=那|你|请))')


_LOCK = re.compile(
    r'(?:别|不要|不用|不准|不许|禁止|停止|不让你)(?:再|先|随便|乱|一直|自己|给我|自动)*'
    r'(?:(?:动|晃|摇晃|摆动)(?:你的)?(?:头|脑袋)|做(?:任何)?(?:头部)?动作|转动头)|'
    r'(?:头部?|脑袋)(?:先|暂时|都|也)?(?:不要|别|不许|不准|保持不)(?:再|乱)?动|'
    r'^(?:请)?(?:你)?(?:先|现在|暂时)?(?:头部?|脑袋)?(?:不可以|不能)(?:再|乱)?动(?:头|脑袋)?(?:啊|哦)?$|'
    r'(?:头部?|脑袋)(?:保持|先)?静止|(?:暂停|关闭|禁止)头部动作|'
    r'^(?:那|好)?(?:请)?(?:你)?(?:现在|暂时|先)?(?:别动|不要动|保持不动|不许动)(?:了|啊|吧)?$')
_UNLOCK = re.compile(
    r'(?:那|好|好了)?(?:现在|接下来)?(?:你|小鸭子?)?(?:现在)?'
    r'(?:(?:可以|允许你)(?:继续|重新|再)?动(?:头|脑袋)?|'
    r'(?:恢复|重新开启)(?:头部动作|动头)|解除(?:禁动|禁止动头))(?:了|啦|吧|啊)?')
_CANCEL = re.compile(
    r'(?:撤销|取消|停下(?:来)?|别做|不要做|别动|不要动)|'
    r'(?:点|摇|歪|看).{0,10}(?:算了|不用了|不要了|别了|等一下)$|'
    r'(?:别|不要|不用|不必|不许|没让你)(?:再|继续|先|给我|一直|上下|左右)*(?:点|摇|歪|晃|转|抬|低)|'
    r'^(?:那|你|先|好了)?(?:算了|停|停止|等等|等一下|不要了|别了|不用了|不要|别)(?:了|吧|啊)?$')
_MENTION = re.compile(
    r'(?:没|没有)(?:听到|看到|见到|看见)?(?:你|它)?(?:点|摇|歪|转)|'
    r'(?:下发|发送|发出)(?:指令|命令)|再(?:来|做|重复|摇)(?:一次|一遍|一回)|'
    r'(?:点|摇|歪|转|抬|低|摆|晃|动|扭|侧).{0,6}(?:头|脑袋)|'
    r'(?:头|脑袋).{0,6}(?:点|摇|歪|转|抬|低|摆|晃|动|扭|侧)|'
    r'(?:左|右)(?:侧|边|面)?看|动作|撤销|取消|别动|不要动|不要做|别做|别再|停下来|'
    r'(?:别|不要|不必|不许|不用|没有让你|没让你).{0,4}(?:点|摇|歪|转|晃|抬|低|动)|'
    r'^(?:哦|嗯|那|你|先)?(?:算了|停|停止|停下|不用了|不要了|别了|不对|不是|等等|等一下|别|不要|不用)(?:吧|呀|啊)?$')
_RULE_ATTEMPT = re.compile(r'约定|规则|游戏|口令|暗号|(?:我说|你说|听到|听见).{1,18}(?:你|就)|你就')


def valid_settings(value):
    return (isinstance(value, dict) and value.keys() == DEFAULT_SETTINGS.keys()
            and all(isinstance(v, str) for v in value.values())
            and value['style'] in STYLES and value['turn'] in TURN_PRESETS)


@contextmanager
def helper(binary, stats=None, *, preview_jpeg=False):
    if preview_jpeg and binary != VIDEO:
        raise ValueError('invalid preview helper')
    argv = [str(binary), '--preview-jpeg'] if preview_jpeg else [str(binary)]
    # The child never gets the key, a network socket or a path supplied by HTTP.
    parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    env = None
    if M2_MEDIA:
        allowed = ('PATH', 'HOME', 'ALSA_CONFIG_PATH', 'EASYDUCK_M2_CAPTURE',
                   'EASYDUCK_M2_PLAYBACK', 'EASYDUCK_M2_CAMERA')
        env = {key: os.environ[key] for key in allowed if key in os.environ}
    with parent:
        with child:
            proc = subprocess.Popen(argv, stdin=child, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, close_fds=True, env=env)
        try:
            parent.setblocking(False)
            yield parent
        finally:
            proc.terminate()
            try:
                proc.wait(.4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(1)
            if stats is not None:
                stats['audio_rc' if binary == AUDIO else 'camera_rc'] = proc.returncode


def _load_dialogue():
    return private(Path(__file__).with_name('k230d_dialogue.py'))


def __getattr__(name):
    # Compatibility for offline tools which construct a standalone session.
    if name in ('Session', 'Player', 'ReplyTiming', 'HeadGuard', 'HeadTools',
                'SessionSettings', 'direct_pose', 'VOICE_RULE', 'energy'):
        return getattr(_load_dialogue(), name)
    raise AttributeError(name)


class Live:
    def __init__(self, devices, speech=None, key_path=None, motion=None, settings_path=None, head_gesture=None,
                 persona_path=None, planner_url=None, camera_pool=None, trim_idle=None):
        self._dialogue = self._loading = None
        self.trim_idle = trim_idle
        self.devices = devices
        self.camera_pool = camera_pool
        self.motion = motion
        self.head_gesture = head_gesture
        self.timings = deque(maxlen=64)
        self.speech = speech
        self.key_path = key_path
        self.settings_path = settings_path
        self.persona_path = persona_path
        self.planner = None
        if planner_url:
            from deploy.emotion.host_client import PlannerClient
            self.planner = PlannerClient(planner_url)
        self.persona_store = PersonaStore(persona_path) if persona_path else None
        self.persona = self.persona_store.load() if self.persona_store else load_persona()
        self.guard = None
        self.settings = dict(DEFAULT_SETTINGS)
        if settings_path:
            try:
                with settings_path.open('rb') as f:
                    saved_settings = json.loads(f.read(1024))
                if isinstance(saved_settings, dict):
                    saved_settings.pop('voice', None)  # Settings saved before voice selection was removed.
                if valid_settings(saved_settings):
                    self.settings = saved_settings
            except (OSError, ValueError):
                pass
        self.saved = bool(key_path and key_path.is_file())
        self.lock = threading.Lock()
        self.worker = None
        self.stop = threading.Event()
        self.interrupt = threading.Event()
        self.status = dict(state='off')

    def publish(self, **fields):
        with self.lock:
            if not self.stop.is_set():
                self.status.update(fields)

    def snapshot(self):
        installed = bool(self.devices and os.access(AUDIO, os.X_OK) and CA.is_file())
        media = {}
        if M2_MEDIA:
            media['audio_available'] = bool(installed and self.devices.available())
            media['video_available'] = bool(os.access(VIDEO, os.X_OK) and self.camera_pool
                                            and self.camera_pool.available())
        with self.lock:
            return dict(self.status, settings=dict(self.settings), key_saved=self.saved, volume=getattr(self.devices, 'live_step', None),
                        available=installed, **media)

    def record_timing(self, info):
        with self.lock:
            self.timings.append(info)

    def recent_timings(self):
        with self.lock:
            return list(self.timings)

    def persona_snapshot(self):
        if not self.persona_store:
            raise LiveError('storage')
        return self.persona_store.snapshot()

    def save_persona(self, value):
        if not self.persona_store:
            raise LiveError('storage')
        snapshot = self.persona_store.save(value)
        with self.lock:
            self.persona = dict(snapshot['profile'])
        return snapshot

    def reset_persona(self):
        if not self.persona_store:
            raise LiveError('storage')
        snapshot = self.persona_store.reset()
        with self.lock:
            self.persona = dict(snapshot['profile'])
        return snapshot

    def _speech(self, mouth, sway_deg=None, listening=False):
        if not listening:
            self.publish(mouth_percent=round(100 * mouth / .6))
        if self.speech:
            self.speech(mouth, listening=listening, sway_deg=sway_deg)

    def _remember(self, key):
        # Write only after the cloud has accepted this key. Never expose its value
        # to a status request, the browser's storage, or any child command line.
        with self.lock:
            if self.stop.is_set():
                return
            try:
                out = tempfile.NamedTemporaryFile(dir=self.key_path.parent, delete=False)
                tmp = Path(out.name)
                try:
                    with out:
                        out.write(key.encode('ascii'))
                        out.flush()
                        os.fsync(out.fileno())
                    os.replace(tmp, self.key_path)
                finally:
                    tmp.unlink(missing_ok=True)
                self.saved = True
            except OSError:
                raise LiveError('storage') from None

    def _save_settings(self, data):
        if not self.settings_path or not isinstance(data, dict) or not data:
            raise LiveError('invalid')
        with self.lock:
            data = {**self.settings, **data}
            if not valid_settings(data):
                raise LiveError('invalid')
            temp = None
            try:
                with tempfile.NamedTemporaryFile(dir=self.settings_path.parent, delete=False) as f:
                    temp = Path(f.name)
                    f.write(json.dumps(data).encode('ascii'))
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(temp, self.settings_path)
            except OSError:
                raise LiveError('storage') from None
            finally:
                if temp is not None:
                    temp.unlink(missing_ok=True)
            self.settings = dict(data)
            if self.worker is None and self.status.get('error') == 'settings':
                self.status = dict(state='off')

    def _key(self, supplied):
        if supplied is not None:
            if wire.valid_key(supplied):
                return supplied
            raise LiveError('invalid')
        if not self.saved:
            raise LiveError('invalid')
        try:
            key = self.key_path.read_text(encoding='ascii')
        except (OSError, UnicodeError):
            raise LiveError('storage') from None
        if not wire.valid_key(key):
            raise LiveError('storage')
        return key

    def request(self, data):
        if not isinstance(data, dict):
            raise LiveError('invalid')
        if set(data) == {'settings'}:
            self._save_settings(data['settings'])
            return self.snapshot()
        if set(data) == {'volume'}:
            if not self.devices:
                raise LiveError('install')
            try:
                self.devices.live_volume(data['volume'])
            except (OSError, subprocess.SubprocessError):
                raise LiveError('volume') from None
            return self.snapshot()
        if data == {'mode': 'off'}:
            self.shutdown(wait=False)
            return self.snapshot()
        if data == {'mode': 'interrupt'}:
            with self.lock:
                if self.worker is not None:
                    self.interrupt.set()
            return self.snapshot()
        if data == {'mode': 'forget'} and self.key_path:
            with self.lock:
                if self.worker is not None:
                    raise LiveError('busy')
                try:
                    self.key_path.unlink(missing_ok=True)
                except OSError:
                    raise LiveError('storage') from None
                self.saved = False
                self.status = dict(state='off')
            return self.snapshot()
        mode, key = data.get('mode'), data.get('key')
        remember = data.get('remember', False)
        if (mode not in ('audio','video') or type(remember) is not bool
                or set(data) - {'mode','key','remember'} or (remember and not self.key_path)
                or ('key' in data and not wire.valid_key(key))):
            raise LiveError('invalid')
        available = self.snapshot()
        if not available['available']:
            raise LiveError('install')
        if M2_MEDIA and not available['audio_available']:
            raise LiveError('audio')
        if M2_MEDIA and mode == 'video' and not available['video_available']:
            raise LiveError('camera')
        with self.lock:
            if self.worker is not None:
                raise LiveError('busy')
            if key is None and remember:
                raise LiveError('invalid')
            key = self._key(key)
            self.stop.clear()
            self.interrupt.clear()
            self.timings.clear()
            self.status = dict(state='connecting', mode=mode, warning='', frames=0)
            self.worker = threading.Thread(target=self._run, args=(key, mode == 'video', remember),
                                           name='moss-live', daemon=True)
            try:
                self.worker.start()
            except RuntimeError:
                self.worker = None
                self.status = dict(state='error', error='busy')
                raise LiveError('busy') from None
        return self.snapshot()

    def _prepare(self):
        try:
            self._dialogue = _load_dialogue()
        except Exception:
            # Do not retain a traceback or session globals after an import error.
            self._dialogue = None

    def _attempt(self, key, video, remember):
        # Keep the socket, TLS context and media queues local to one attempt.
        # A weak link must not retain the previous call during the next handshake.
        ws = wire.connect(key, CA)
        try:
            if self._loading is not None:
                self._loading.join()
                self._loading = None
            if self.stop.is_set():
                ws.sock.close()
                return
            module = self._dialogue
            if module is None:
                raise LiveError('install')
            if self.guard is None:
                self.guard = module.HeadGuard()
            session = module.Session(ws, self.devices, video, self.publish, self._speech,
                                     settings=lambda: self.settings, head_gesture=self.head_gesture,
                                     persona=self.persona, guard=self.guard, planner=self.planner, camera_pool=self.camera_pool)
            session.interrupt = self.interrupt
            if self.motion:
                session.timing = module.ReplyTiming(self.motion, self.record_timing)
        except BaseException:
            ws.sock.close()
            raise
        trace.begin()
        trace.emit('voice_version', version=7)
        try:
            if remember and not self.saved:
                self._remember(key)
            session.run(self.stop)
        finally:
            try:
                session.close()
            finally:
                trace.end()

    def _run(self, key, video, remember):
        error = ''
        try:
            with self.devices.reserve_live():
                if self.stop.is_set():
                    return
                loader = threading.Thread(target=self._prepare, name='voice-load', daemon=True)
                try:
                    loader.start()
                except RuntimeError:
                    self._prepare()
                else:
                    self._loading = loader
                for attempt in range(3):
                    if self.stop.is_set():
                        break
                    try:
                        warm = getattr(self.camera_pool, 'prewarm', None)
                        with (warm() if video and warm and os.access(VIDEO, os.X_OK) else nullcontext()):
                            self._attempt(key, video, remember)
                        break
                    except ssl.SSLCertVerificationError:
                        raise LiveError('tls') from None
                    except OSError:
                        if attempt == 2:
                            raise LiveError('network') from None
                    # Leave the exception scope before sleeping so its traceback
                    # cannot keep the failed attempt alive.
                    self.publish(state='reconnecting', warning='', frames=0, mouth_percent=0,
                                 settings_applied=None, settings_error='')
                    self.stop.wait(2 << attempt)
        except LiveError as exc:
            error = exc.args[0]
        except Exception:
            error = 'protocol'
        finally:
            if self._loading is not None:
                self._loading.join()
                self._loading = None
            self.guard = self._dialogue = None
            try:
                if self.trim_idle is None or self.trim_idle():
                    release_pages()
            except Exception:
                pass  # Optional heap trimming must not prevent session cleanup.
            with self.lock:
                self.status = (dict(state='error', error=error) if error and not self.stop.is_set()
                               else dict(state='off'))
                self.worker = None

    def shutdown(self, wait=True):
        with self.lock:
            self.stop.set()
            thread = self.worker
            self.status = dict(state='stopping' if thread else 'off')
        if wait and thread:
            thread.join(3)
