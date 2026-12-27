"""Publish the EasyDuck IPv4 address on wlan0 for phones using multicast DNS."""
import secrets
import socket
import struct
import threading
import time


HOST = 'easyduck.local'
NAME = b'\x08easyduck\x05local\0'
GROUP = ('224.0.0.251', 5353)
HEADER = struct.Struct('!6H')
QUESTION = struct.Struct('!HH')
RECORD = struct.Struct('!HHIH')


def read_name(packet, pos):
    # Bounds also apply to compressed labels in multi-question packets.
    name = bytearray()
    end = None
    for _ in range(32):
        size = packet[pos]
        if size >= 192:
            offset = ((size & 63) << 8) | packet[pos+1]
            if not 12 <= offset < pos:
                raise ValueError('invalid DNS pointer')
            end = end or pos+2
            pos = offset
            continue
        if size > 63 or len(name)+size >= 255:
            raise ValueError('invalid DNS label')
        name.extend(packet[pos:pos+size+1])
        pos += size+1
        if not size:
            return bytes(name), end or pos
    raise ValueError('too many DNS labels')


def inspect_packet(packet, ip, probing):
    ident, flags, nq, na, ns, nx = HEADER.unpack_from(packet)
    if flags & 0x780f or nq+na+ns+nx > 64:
        return None
    pos = HEADER.size
    question = None
    for _ in range(nq):
        name, pos = read_name(packet, pos)
        kind, cls = QUESTION.unpack_from(packet, pos)
        pos += QUESTION.size
        if name.lower() == NAME and kind in (1,255) and cls & 0x7fff in (1,255):
            question = (ident, name+QUESTION.pack(kind, cls), bool(cls & 0x8000))
    for i in range(na+ns+nx):
        name, pos = read_name(packet, pos)
        kind, cls, ttl, size = RECORD.unpack_from(packet, pos)
        pos += RECORD.size
        data = packet[pos:pos+size]
        if len(data) != size:
            return None
        pos += size
        if name.lower() != NAME or kind != 1 or size != 4 or not ttl:
            continue
        if flags & 0x8000:
            if data != ip:
                return 'conflict'
        elif i < na and data == ip and ttl >= 60:
            question = None
        elif probing and na <= i < na+ns and data > ip:
            return 'conflict'
    return None if flags & 0x8000 else question


def reply(ip, ident=0, question=b'', ttl=120):
    cls = 1 if question else 0x8001
    return (HEADER.pack(ident, 0x8400, int(bool(question)), 1, 0, 0) + question
            + NAME + RECORD.pack(1, cls, ttl, 4) + ip)


class Publisher:
    def __init__(self, host):
        self.ip = socket.inet_aton(host)
        self.done = threading.Event()
        self.name = ''
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def close(self):
        self.done.set()
        self.thread.join(1)

    def run(self):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b'wlan0\0')
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, self.ip)
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_TTL, 255)
                sock.bind(('', GROUP[1]))
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                                socket.inet_aton(GROUP[0])+self.ip)
                self.serve(sock)
        except (AttributeError, OSError):
            # The numeric HTTPS entry remains available without multicast.
            pass
        finally:
            self.name = ''

    def serve(self, sock):
        probe = (HEADER.pack(0,0,1,0,1,0) + NAME + QUESTION.pack(255,0x8001)
                 + NAME + RECORD.pack(1,1,120,4) + self.ip)
        stage = 0
        due = time.monotonic() + secrets.randbelow(250)/1000
        last = 0
        while not self.done.is_set():
            now = time.monotonic()
            if stage < 5 and now >= due:
                if stage < 3:
                    sock.sendto(probe, GROUP)
                    due = now+.25
                else:
                    sock.sendto(reply(self.ip), GROUP)
                    self.name = HOST
                    due = now+1
                stage += 1
            sock.settimeout(max(.01, min(.5, due-now)) if stage < 5 else .5)
            try:
                packet, peer = sock.recvfrom(2048)
                if not peer[1] or socket.inet_aton(peer[0]) == self.ip:
                    continue
                result = inspect_packet(packet, self.ip, not self.name)
            except (socket.timeout, ValueError, IndexError, struct.error):
                continue
            if result == 'conflict' and peer[1] == GROUP[1]:
                return
            if not self.name or not result or time.monotonic()-last < .05:
                continue
            ident, question, unicast = result
            if peer[1] != GROUP[1]:
                sock.sendto(reply(self.ip, ident, question, 10), peer)
            else:
                sock.sendto(reply(self.ip), peer if unicast else GROUP)
            last = time.monotonic()
        if self.name:
            sock.sendto(reply(self.ip, ttl=0), GROUP)
