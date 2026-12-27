"""K230D Buildroot WLAN control and system-account access for EasyDuck."""
import codecs
from deploy.local_auth import Auth
from deploy.k230d_mdns import Publisher
from contextlib import ExitStack
import fcntl
import hashlib
from http.cookies import SimpleCookie
import ipaddress
import os
from pathlib import Path
import secrets
import signal
import socket
import ssl
import struct
import subprocess
import tempfile
import threading
import time


def address():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            data = fcntl.ioctl(sock, 0x8915, struct.pack('256s', b'wlan0'))
        ip = ipaddress.IPv4Address(data[20:24])
        if ip.is_loopback or ip.is_unspecified:
            return ''
        return str(ip)
    except OSError:
        return ''


def wpa(command):
    # No user input, passphrase or PSK is passed through command arguments.
    result = subprocess.run(['/usr/sbin/wpa_cli','-p','/run/wpa_supplicant','-i','wlan0',command],
                            capture_output=True, timeout=6, check=True)
    return result.stdout.decode('utf8','replace').strip()


def decode_ssid(text):
    try:
        return codecs.escape_decode(text.encode())[0].decode()
    except (ValueError, UnicodeError):
        return ''


def networks(text):
    seen = {}
    for line in text.splitlines()[1:]:
        cols = line.split('\t',4)
        if len(cols) != 5:
            continue
        name = decode_ssid(cols[4])
        if not name or any(ord(c)<32 for c in name):
            continue
        try:
            strength = min(100,max(0,2*(100+int(cols[2]))))
        except ValueError:
            continue
        security = 'WPA2' if 'WPA2-PSK' in cols[3] else 'WPA' if 'PSK' in cols[3] else '其他' if any(
            t in cols[3] for t in ('WPA','SAE','WEP','OWE')) else '开放'
        if name not in seen or seen[name]['signal']<strength:
            seen[name] = dict(ssid=name,signal=strength,security=security)
    return sorted(seen.values(), key=lambda row:-row['signal'])[:60]


def profile(ssid, password):
    if not isinstance(ssid,str) or not 1<=len(ssid.encode())<=32 or any(ord(c)<32 for c in ssid):
        raise ValueError('请填写有效的 Wi-Fi 名称')
    if not isinstance(password,str) or (password and not 8<=len(password.encode())<=63):
        raise ValueError('Wi-Fi 密码应为 8 至 63 字节，开放网络留空')
    data = 'ctrl_interface=/run/wpa_supplicant\nupdate_config=0\nnetwork={\n'
    data += '    ssid='+ssid.encode().hex()+'\n    scan_ssid=1\n'
    if password:
        key = hashlib.pbkdf2_hmac('sha1',password.encode(),ssid.encode(),4096,32)
        data += '    key_mgmt=WPA-PSK\n    psk='+key.hex()+'\n'
    else:
        data += '    key_mgmt=NONE\n'
    return (data+'}\n').encode()


def replace(path,data):
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as out:
        tmp = Path(out.name)
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    try:
        os.replace(tmp,path)
    finally:
        tmp.unlink(missing_ok=True)


def dhcp(sig):
    pid = int(Path('/run/udhcpc.wlan0.pid').read_text())
    args = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
    if pid<=1 or args[0].split(b'/')[-1]!=b'udhcpc' or b'wlan0' not in args:
        raise RuntimeError('Unexpected DHCP client')
    os.kill(pid,sig)


def carrier():
    try:
        return Path('/sys/class/net/wlan0/carrier').read_text().strip() == '1'
    except OSError:
        return False


def station():
    # The listener polls once per second, including while robotd is driving.
    # Ask the existing supplicant directly instead of forking a CLI each time.
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as control:
        control.bind(b'\0ed-' + secrets.token_hex(12).encode())
        control.settimeout(.5)
        control.connect('/run/wpa_supplicant/wlan0')
        control.send(b'STATUS')
        text = control.recv(4096).decode('utf8', 'replace')
    return dict(line.split('=', 1) for line in text.splitlines() if '=' in line)


def association(info=None):
    if not carrier():
        return None
    if info is None:
        info = station()
    if info.get('wpa_state') != 'COMPLETED' or not info.get('bssid'):
        return None
    try:
        generation = Path('/sys/class/net/wlan0/carrier_changes').read_text().strip()
    except OSError:
        generation = None
    # A roam between two APs with the same SSID need not drop carrier.
    return info['bssid'], generation


def local_candidate(attempt):
    mac = bytes.fromhex(Path('/sys/class/net/wlan0/address').read_text().strip().replace(':', ''))
    if len(mac) != 6:
        raise ValueError('Invalid WLAN address')
    if not attempt and 0 < mac[-2] < 255:
        return f'169.254.{mac[-2]}.{mac[-1]}'
    digest = hashlib.sha256(mac + str(attempt).encode()).digest()
    return f'169.254.{1 + digest[0] % 254}.{digest[1]}'


def run_ip(action, ip):
    subprocess.run(['/sbin/ip', 'addr', action, ip + '/16', 'dev', 'wlan0'],
                   check=True, capture_output=True, timeout=3)


class AutoAddress:
    """Keep udhcpc running. Only supply a local address while waiting for a lease."""
    def __init__(self):
        self.reset()

    def reset(self):
        self.next_probe = None
        self.attempt = 0
        self.local = ''

    def detach(self):
        if self.local and address() == self.local:
            run_ip('del', self.local)
        self.reset()

    def update(self):
        if not carrier():
            self.detach()
            return ''
        ip = address()
        if ip:
            if ip != self.local:
                self.reset()
                if ip.startswith('169.254.') and ip == local_candidate(0):
                    self.local = ip
            return ip
        if self.local:
            self.reset()
        now = time.monotonic()
        if self.next_probe is None:
            self.next_probe = now + 10
        if now < self.next_probe:
            return ''
        self.next_probe = now + 30
        ap = association()
        if not ap:
            return ''
        candidate = local_candidate(self.attempt)
        probe = subprocess.run(['/usr/sbin/arping', '-q', '-D', '-I', 'wlan0',
                                '-c', '3', '-w', '4', candidate], timeout=6, capture_output=True)
        if probe.returncode:
            self.attempt += 1
            if self.attempt < 3:
                self.next_probe = time.monotonic() + 1
            return ''
        # DHCP may have completed or the station may have roamed during ARP probes.
        if not carrier() or association() != ap or address():
            return ''
        run_ip('add', candidate)
        self.local = candidate
        if address() != candidate:
            run_ip('del', candidate)
            self.reset()
            return address()
        return candidate


class Wifi:
    def __init__(self,state):
        self.path = state/'wlan0.conf'
        self.busy = threading.Lock()
        self.auto = AutoAddress()
        self.link = None
        self.refresh = False
        self.publisher = None
        self.jobs = {}
        self.rows = []

    def invalidate(self):
        self.link = None
        self.refresh = True
        self.auto.detach()

    def update_address(self, info=None):
        link = association(info)
        if link is None:
            if self.link is not None or address():
                self.invalidate()
            return ''
        if self.link is not None and self.link != link:
            self.invalidate()
        if self.refresh:
            # udhcpc stays alive across reassociations. Its old address can
            # survive indefinitely. Wait for deconfig, not just a fixed delay.
            dhcp(signal.SIGUSR2)
            for _ in range(20):
                time.sleep(.1)
                if not address():
                    break
            else:
                raise RuntimeError('DHCP did not clear the previous address')
            if association() != link:
                return ''
            dhcp(signal.SIGUSR1)
            self.refresh = False
        # On a web-only restart adopt the existing lease without dropping it.
        self.link = link
        ip = self.auto.update()
        return ip if ip and association() == link else ''

    def maintain(self):
        if not self.busy.acquire(False):
            # Scans may keep an existing link. Never expose an unverified
            # address while a USB network selection is in progress.
            return self.status()['ip']
        try:
            return self.update_address()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            return ''
        finally:
            self.busy.release()

    def status(self):
        data = dict(device='wlan0',ssid='',ip='',connected=False,networks=self.rows)
        try:
            info = station()
            if info.get('wpa_state')=='COMPLETED':
                link = association(info)
                ip = address() if link and link == self.link else ''
                publisher = self.publisher
                data.update(ip=ip,ssid=decode_ssid(info.get('ssid','')),connected=bool(ip),
                            hostname=publisher.name if publisher and ip else '')
        except (OSError,subprocess.SubprocessError):
            data['error']='无线控制接口未就绪'
        return data

    def connect(self, name, password):
        new = profile(name,password)
        old = self.path.read_bytes()
        if self.status()['connected'] and old==new:
            return
        # Test a transient network on the control socket; only persist after association and addressing.
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as control:
            control.bind(b'\0ed-'+secrets.token_hex(12).encode())
            control.connect('/run/wpa_supplicant/wlan0')
            control.settimeout(6)

            def send(cmd):
                control.send(cmd.encode())
                return control.recv(4096).decode().strip()

            idx=send('ADD_NETWORK')
            if not idx.isdecimal():
                raise RuntimeError('failed to prepare network')
            try:
                for line in new.decode().splitlines():
                    if line.startswith('    '):
                        key,val=line.strip().split('=',1)
                        if send(f'SET_NETWORK {idx} {key} {val}')!='OK':
                            raise RuntimeError('invalid network setting')
                self.invalidate()
                if send(f'SELECT_NETWORK {idx}')!='OK':
                    raise RuntimeError('association failed')
                for _ in range(35):
                    time.sleep(1)
                    info=dict(l.split('=',1) for l in send('STATUS').splitlines() if '=' in l)
                    if info.get('id')==idx and info.get('wpa_state')=='COMPLETED' and self.update_address(info):
                        replace(self.path,new)
                        return
                raise ValueError('无法连接或获取地址，请核对密码。已恢复原配置。')
            except Exception:
                self.invalidate()
                wpa('reconfigure')
                # The listener restarts DHCP once the restored AP is associated.
                raise

    def start(self,action,data):
        if not self.busy.acquire(False):
            raise ValueError('正在处理其他联网操作')
        job=secrets.token_hex(10)
        if len(self.jobs)>=12:
            self.jobs.pop(next(iter(self.jobs)))
        self.jobs[job]={'done':False}

        def work():
            try:
                if action=='scan':
                    if wpa('scan') not in ('OK','FAIL-BUSY'):
                        raise RuntimeError('scan failed')
                    time.sleep(4)
                    self.rows=networks(wpa('scan_results'))
                else:
                    self.connect(data.get('ssid'),data.get('password',''))
                result=dict(ok=True,wifi=self.status(),message='已刷新附近网络' if action=='scan' else 'Wi-Fi 已连接，重启后自动连接')
            except ValueError as exc:
                result=dict(ok=False,message=str(exc))
            except Exception:
                result=dict(ok=False,message='联网操作未完成，请检查无线接口和 DHCP 状态')
            finally:
                self.busy.release()
            self.jobs[job]={'done':True,'result':result}
        threading.Thread(target=work,daemon=False).start()
        return {'ok':True,'job':job}


COOKIE='__Host-easyduck'


def configured():
    with open('/etc/shadow') as db:
        for line in db:
            if line.startswith('root:'):
                value=line.split(':')[1]
                return bool(value) and not value.startswith(('!','*'))
    return False


class Accounts:
    def __init__(self,state):
        self.auth=Auth('root')
        self.sessions={}
        self.lock=threading.Lock()
        self.hits={}
        bundle=state/'https.pem'
        self.ssl=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ssl.minimum_version=ssl.TLSVersion.TLSv1_2
        self.ssl.load_cert_chain(bundle)
        cert=bundle.read_text().split('-----END CERTIFICATE-----')[0]+'-----END CERTIFICATE-----'
        self.fingerprint=hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert)).hexdigest()

    def password(self,data):
        value=data.get('password')
        if (not isinstance(value,str) or len(value.encode())>96 or
                not value.isprintable() or not value.strip() or value!=data.get('repeat')):
            raise ValueError('两次密码必须一致，请输入非空的可打印字符，最多 96 字节')
        with self.lock:
            if configured() and not self.verify(data.get('current')):
                raise ValueError('当前密码错误')
            result=subprocess.run(['/usr/bin/passwd','-a','sha512','root'],
                                  input=((value+'\n')*2).encode(),stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL,timeout=7)
            if result.returncode or not self.verify(value):
                raise ValueError('密码未通过系统验证，请使用 USB 检查设置')
            self.sessions.clear()
            self.hits.clear()
        return {'ok':True,'message':'已设置 root 登录密码，手机网页和 SSH 均已启用'}

    def verify(self,value):
        return (isinstance(value,str) and '\0' not in value and len(value.encode())<=128 and
                self.auth.verify('root',value))

    def login(self,ip,data):
        now=time.monotonic()
        with self.lock:
            self.hits={k:v for k,v in self.hits.items() if v and v[-1]>now-300}
            hits=[t for t in self.hits.get(ip,[]) if t>now-300]
            if len(hits)>=5 or len(self.hits)>128:
                return None
            if not configured() or data.get('username')!='root' or not self.verify(data.get('password')):
                self.hits[ip]=hits+[now]
                return None
            self.hits.pop(ip,None)
            self.sessions={k:v for k,v in self.sessions.items() if v[0]>now}
            if len(self.sessions)>=32:
                self.sessions.pop(next(iter(self.sessions)))
            token=secrets.token_urlsafe(32)
            self.sessions[token]=(now+28800,os.stat('/etc/shadow').st_mtime_ns)
            return token

    def valid(self,cookie,logout=False):
        try:
            token=SimpleCookie(cookie)[COOKIE].value
        except Exception:
            return False
        with self.lock:
            end,version=self.sessions.get(token,(0,0))
            if logout:
                self.sessions.pop(token,None)
            return end>time.monotonic() and version==os.stat('/etc/shadow').st_mtime_ns


def wireless(app, done, factory):
    # Bind the acquired IPv4 address, never a wildcard or the USB listener.
    current=None
    with ExitStack() as active:
        while not done.is_set():
            ip=app.wifi.maintain()
            host=ip if configured() else ''
            link = app.wifi.link if host else None
            if (host, link) != current:
                if app.audio:
                    app.audio.network('', None)
                app.wifi.publisher=None
                active.close()
                current=None
                if host:
                    try:
                        for port in (443,9527,8766):
                            server=active.enter_context(factory((host,port)))
                            server.app=app
                            server.secure=True
                            threading.Thread(target=server.serve_forever,args=(.15,),daemon=True).start()
                            active.callback(server.shutdown)
                        app.wifi.publisher=Publisher(host)
                        active.callback(app.wifi.publisher.close)
                        current=(host, link)
                    except OSError:
                        active.close()
                else:
                    current=('', None)
            if app.audio:
                app.audio.network(*(current or ('', None)))
            done.wait(1)
