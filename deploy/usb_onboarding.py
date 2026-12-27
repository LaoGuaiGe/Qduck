"""A temporary, directly attached USB configuration network."""
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
import subprocess
import threading
import time

IP = '192.168.7.1'
ADDRESS = IP + '/30'
UDC = Path('/sys/class/udc/91500000.usb/state')
GADGET = Path('/sys/kernel/config/usb_gadget/g1')
FFS = Path('/dev/usb-ffs')
DEVICE = 'usb0'
DEVICE_PATH = Path('/sys/class/net') / DEVICE
RUNTIME = Path('/run/easyduck-usb')
DHCP = """interface usb0
start 192.168.7.2
end 192.168.7.2
max_leases 1
option subnet 255.255.255.252
option lease 120
lease_file /run/easyduck-usb/udhcpd.leases
pidfile /run/easyduck-usb/udhcpd.pid
"""


def record(event):
    try:
        RUNTIME.mkdir(mode=0o700, exist_ok=True)
        path = RUNTIME / 'lifecycle.log'
        lines = path.read_text('ascii').splitlines()[-63:] if path.exists() else []
        lines.append(f'{time.monotonic():.3f} {event}')
        tmp = path.with_suffix('.tmp')
        tmp.write_text('\n'.join(lines) + '\n', encoding='ascii')
        tmp.replace(path)
    except OSError:
        pass


def linked():
    try:
        state = UDC.read_text().strip()
        return DEVICE_PATH.exists() and state == 'configured'
    except OSError:
        return False


def ip(*arguments, check=True):
    subprocess.run(['ip', *arguments], timeout=3, check=check,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def has_address():
    result = subprocess.run(['ip', '-4', 'addr', 'show', 'dev', DEVICE], timeout=3,
                            check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    return any(line.split()[:2] == [b'inet', ADDRESS.encode()] for line in result.stdout.splitlines())


def stop_process(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)


class Redirect(BaseHTTPRequestHandler):
    timeout = 2

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(302)
        self.send_header('Location', 'https://' + IP + '/')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', '0')
        self.send_header('Connection', 'close')
        self.end_headers()

    do_HEAD = do_GET


def redirect_server():
    server = ThreadingHTTPServer((IP, 80), Redirect, bind_and_activate=False)
    try:
        server.socket.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, DEVICE.encode() + b'\0')
        server.server_bind()
        server.server_activate()
        return server
    except OSError:
        server.server_close()
        raise


def serve_session(app, done, factory):
    with ExitStack() as close:
        ip('link', 'set', DEVICE, 'up')
        # A previous worker may have been killed without removing its address.
        if not has_address():
            ip('address', 'add', ADDRESS, 'dev', DEVICE)
        close.callback(ip, 'address', 'del', ADDRESS, 'dev', DEVICE)
        servers = []
        for address in ((IP, 443), (IP, 9527), (IP, 8766)):
            server = close.enter_context(factory(address))
            server.socket.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, DEVICE.encode() + b'\0')
            server.app = app
            server.secure = True
            server.usb_link = True
            server.usb_setup = address[1] == 443
            servers.append(server)
        try:
            servers.append(close.enter_context(redirect_server()))
        except OSError as exc:
            record('USB redirect unavailable ' + str(exc.errno))
        workers = []
        for server in servers:
            worker = threading.Thread(target=server.serve_forever, args=(.10,), daemon=True)
            worker.start()
            close.callback(server.shutdown)
            workers.append(worker)
        RUNTIME.mkdir(mode=0o700, exist_ok=True)
        config = RUNTIME / 'udhcpd.conf'
        leases = RUNTIME / 'udhcpd.leases'
        leases.touch(mode=0o600, exist_ok=True)
        config.write_text(DHCP, encoding='ascii')
        process = subprocess.Popen(['/usr/sbin/udhcpd', '-f', str(config)],
                                   stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        close.callback(stop_process, process)
        record('connected')
        while not done.is_set() and linked():
            if process.poll() is not None:
                raise OSError('USB DHCP server stopped')
            if not all(worker.is_alive() for worker in workers):
                raise OSError('USB HTTPS listener stopped')
            done.wait(.2)
        if not done.is_set():
            try:
                if UDC.read_text().strip() == 'suspended':
                    record('suspended')
            except OSError:
                pass


def unbound():
    try:
        return not (GADGET / 'UDC').read_text().strip()
    except OSError:
        return False


def can_rebind(done):
    config = GADGET / 'configs/c.1'
    if not all((config / name).is_symlink() and (config / name).exists()
               for name in ('ffs.adb', 'ffs.mtp', 'rndis.usb0')):
        return False
    # S41 kills the daemons before removing its links. Leave that transition alone.
    for proc in Path('/proc').glob('[0-9]*/cmdline'):
        try:
            args = proc.read_bytes().split(b'\0')
        except OSError:
            continue
        if b'stop' in args and any(arg.split(b'/')[-1] == b'S41adb_mtp' for arg in args):
            return False
    return not done.is_set() and not linked() and unbound()


def recover_gadget(done):
    endpoints = ((FFS / 'mtp/ep3', '/usr/sbin/umtprd', '/'),
                 (FFS / 'adb/ep2', '/usr/bin/adbd', '/root'))
    if not can_rebind(done):
        return
    silent = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                  stderr=subprocess.DEVNULL, timeout=2)
    for ep, binary, cwd in endpoints:
        if ep.exists() or not (ep.parent / 'ep0').exists():
            continue
        name = Path(binary).name
        if subprocess.run(['/bin/pidof', name], **silent).returncode != 1:
            continue
        if not can_rebind(done) or ep.exists():
            return
        subprocess.run(['/sbin/start-stop-daemon', '-S', '-b', '-x', binary],
                       check=True, cwd=cwd, **silent)
        record('restarted ' + name)
    if done.wait(1) or not can_rebind(done):
        return
    if not all(ep.exists() for ep, _, _ in endpoints):
        record('waiting for endpoints')
        return
    if not done.is_set() and unbound():
        (GADGET / 'UDC').write_text('91500000.usb\n', encoding='ascii')
        record('rebound UDC')


def watch(app, done, factory):
    try:
        if DEVICE_PATH.exists() and not linked() and has_address():
            ip('address', 'del', ADDRESS, 'dev', DEVICE)
            record('removed stale address')
    except (OSError, subprocess.SubprocessError) as exc:
        record('error ' + type(exc).__name__)
    attempts = 0
    retry = None
    while not done.is_set():
        if linked():
            attempts = 0
            retry = None
            try:
                serve_session(app, done, factory)
                record('closed')
            except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
                record('error ' + type(exc).__name__)
                # USB enumeration/disconnect can race with address assignment.
                done.wait(1)
        else:
            # Allow S41 to finish. Bound gadgets normally stay bound without a cable.
            # Limit recovery to three attempts per outage even if FunctionFS crashes.
            if not unbound():
                retry = None
            elif retry is None:
                retry = time.monotonic() + 2
            elif attempts < 3 and time.monotonic() >= retry:
                attempts += 1
                try:
                    recover_gadget(done)
                except (OSError, subprocess.SubprocessError) as exc:
                    record('rebind error ' + type(exc).__name__)
                retry = time.monotonic() + 3 * attempts
            done.wait(.2)
