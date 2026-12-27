"""Own only the K230 camera's helper process. No boot, module or display operations."""
import hashlib
import os
from pathlib import Path
import stat
import subprocess
import threading
import time

SERVER = '/usr/bin/isp_media_server'
SENSOR = '/usr/lib/libvvcam.so'
SERVER_HASH = 'af06f4eafe835752eff85183a9cd27033370821297a96c7807fa735ac1137f12'
SENSOR_HASH = '770afdcb00f13923f48641b042f5d44ca484697879c366c5be1019338540eb2b'
DRIVER = 'ISP_MEDIA_SENSOR_DRIVER'


def verify():
    for name, expected in ((SERVER, SERVER_HASH), (SENSOR, SENSOR_HASH)):
        path = Path(name)
        if path.resolve(strict=True) != path or not path.is_file():
            raise OSError('unexpected ISP binary')
        with path.open('rb') as f:
            if hashlib.file_digest(f, 'sha256').hexdigest() != expected:
                raise OSError('unexpected ISP version')


def identify(pid):
    root = Path('/proc',str(pid))
    if (os.readlink(root/'exe') != SERVER or (root/'cmdline').read_bytes() != os.fsencode(SERVER)+b'\0'
            or os.fsencode(DRIVER+'='+SENSOR) not in (root/'environ').read_bytes().split(b'\0')):
        raise OSError('unexpected ISP process')


def current():
    found = []
    for entry in Path('/proc').glob('[0-9]*/exe'):
        try:
            if os.readlink(entry) == SERVER:
                found.append(int(entry.parent.name))
        except (FileNotFoundError,ProcessLookupError):
            continue
    if len(found) > 1:
        raise OSError('multiple ISP processes')
    if found:
        identify(found[0])
        return found[0]
    return None


def launch(restore=False):
    verify()
    if current() is not None:
        raise OSError('camera already owned')
    env = os.environ.copy()
    env[DRIVER] = SENSOR
    log = None
    try:
        if restore:
            log = os.open('/tmp/isp.err.log',os.O_WRONLY|os.O_CREAT|os.O_APPEND|os.O_NOFOLLOW|os.O_NONBLOCK,0o600)
            meta = os.fstat(log)
            if not stat.S_ISREG(meta.st_mode) or meta.st_uid or meta.st_nlink != 1:
                raise OSError('unexpected ISP log')
        return subprocess.Popen([SERVER],cwd='/',env=env,stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL,stderr=log if restore else subprocess.DEVNULL,
                                close_fds=True,start_new_session=True)
    finally:
        if log is not None:
            os.close(log)


def ready(proc):
    deadline = time.monotonic()+2
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise OSError('ISP exited')
        if is_ready(proc.pid):
            identify(proc.pid)
            return
        time.sleep(.025)
    raise OSError('ISP not ready')


def is_ready(pid):
    names = set()
    for path in Path('/proc',str(pid),'fd').iterdir():
        try:
            names.add(os.readlink(path))
        except FileNotFoundError:
            pass
    return {'/dev/media0','/dev/video1'} <= names


class ISP:
    """Calls serialized by SharedCamera.gate. Never adopt another process."""
    def __init__(self):
        self.proc = None
        self._lock = threading.Lock()
        self._watch = None
        self._adjusted = set()

    def _observe(self, proc):
        # The vendor creates seven RR/99 workers in stages. Its own setup
        # must succeed first. Never alter the scheduler of the caller.
        if not hasattr(os, 'sched_setscheduler'):
            return
        with self._lock:
            if self._watch is not None or self.proc is not proc:
                return
            cancel = threading.Event()
            self._watch = cancel
            try:
                threading.Thread(target=self._balance, args=(proc,cancel),
                                 name='isp-policy', daemon=True).start()
            except RuntimeError:
                self._watch = None

    def _balance(self, proc, cancel):
        try:
            deadline = time.monotonic()+1
            tasks = Path('/proc',str(proc.pid),'task')
            while not cancel.is_set() and time.monotonic() < deadline:
                if self.proc is not proc or proc.poll() is not None:
                    return
                identify(proc.pid)
                tids = {int(n) for n in os.listdir(tasks) if n.isdecimal() and int(n)>0}
                for tid in tids:
                    if cancel.is_set() or time.monotonic() >= deadline:
                        return
                    try:
                        if (os.sched_getscheduler(tid) != os.SCHED_RR
                                or os.sched_getparam(tid).sched_priority != 99):
                            continue
                        with self._lock:
                            if self._watch is not cancel or self.proc is not proc or proc.poll() is not None:
                                return
                            identify(proc.pid)
                            # Membership through the child's own task directory
                            # plus Tgid, checked again just before the syscall.
                            status = (tasks/str(tid)/'status').read_bytes()
                            if b'Tgid:\t'+str(proc.pid).encode() not in status.splitlines():
                                continue
                            if (os.sched_getscheduler(tid) == os.SCHED_RR
                                    and os.sched_getparam(tid).sched_priority == 99):
                                os.sched_setscheduler(tid,os.SCHED_OTHER,os.sched_param(0))
                                self._adjusted.add(tid)
                    except (FileNotFoundError,ProcessLookupError):
                        continue
                with self._lock:
                    if self._watch is not cancel:
                        return
                    self._adjusted.intersection_update(tids)
                    if len(self._adjusted) >= 7:
                        return
                cancel.wait(.03)
        except (OSError,AttributeError,ValueError):
            # A failed scheduling hint must not stop video or audio.
            return
        finally:
            with self._lock:
                if self._watch is cancel:
                    self._watch = None

    def _cancel(self):
        with self._lock:
            if self._watch is not None:
                self._watch.set()
                self._watch = None
            self._adjusted.clear()

    def start(self):
        if self.proc is not None and self.proc.poll() is None:
            identify(self.proc.pid)
            self._observe(self.proc)
            return
        self._cancel()
        self.proc = launch()
        try:
            self._observe(self.proc)
            ready(self.proc)
        except BaseException:
            self.close()
            raise

    def close(self):
        self._cancel()
        proc = self.proc
        if proc is None:
            return
        if proc.poll() is None:
            try:
                identify(proc.pid)
                # Popen retains its child until reaped. Never signal by name.
                proc.terminate()
                proc.wait(timeout=1.2)
            except (ProcessLookupError,FileNotFoundError):
                pass
            except subprocess.TimeoutExpired:
                # Never block a call on a stuck ISP, or start a replacement
                # until the original process has actually exited.
                return
        if proc.poll() is not None:
            self.proc = None
