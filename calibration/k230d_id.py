"""K230D ID setup. Borrow the monitor's exclusive port only during ID commands."""
import ctypes
import os
from pathlib import Path
import select
import time

from hardware import Bus, ServoTimeout, packet, payload
from servo_setup import valid_id


class _ReplyError(IOError):
    """A response was present, but this address cannot be trusted."""


def _native():
    send = ctypes.CDLL(str(Path(__file__).with_name('libk230d_id.so'))).k230d_id
    send.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_int,
                     ctypes.c_char_p, ctypes.c_size_t)
    send.restype = ctypes.c_int
    return send


def _receive(fd, request, size):
    """Only a completely silent read can count towards an absent ID."""
    sid = request[2]
    deadline = time.monotonic() + .003
    reply = bytearray()
    while len(reply) < size + 6:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
            break
        chunk = os.read(fd, 64)
        if not chunk:
            raise IOError('UART1 已关闭')
        reply.extend(chunk)
    if not reply:
        # HD1910 may omit the write ACK. Every write has an independent readback.
        if request[4] in (3, 10):
            return None
        raise ServoTimeout(f'舵机 ID {sid} 无回应')
    # A changed ID may acknowledge with the new or previous address.
    ids = (sid, request[6]) if request[4] == 3 and request[5] == 5 else (sid,)
    if len(reply) == size + 5 and reply[0] == 255 and reply[1] in ids:
        # A late RX transition can clip one sync byte. Do not infer any data.
        reply[:0] = b'\xff'
    if len(reply) != size + 6 or reply[2] not in ids:
        raise _ReplyError(f'ID {sid} 回复不完整或冲突，请检查接线及是否有重复 ID')
    expected = request if reply[2] == sid else request[:2] + bytes([reply[2]]) + request[3:]
    try:
        value = payload(expected, bytes(reply), size)
    except IOError as exc:
        raise _ReplyError(str(exc)) from exc
    if value is None:
        raise _ReplyError(f'ID {sid} 回复无效')
    return value


class IdBus(Bus):
    """Separate capability from Feedback. Opening the tab sends no commands."""
    id_write_attempts = 1

    def __init__(self, feedback):
        self.feedback = feedback
        self._send = None
        self.original_speeds = {}
        self.turn_offsets = {}
        self.raw_positions = {}
        self.speed_restore_path = None

    def _exchange(self, request, size):
        import termios
        port = self.feedback.port
        if not port:
            raise IOError('串口未就绪，请稍后重新扫描')
        fd, line = port
        kernel = type(line) is not int
        control = line.fd if kernel else line
        if fd < 0 or control < 0:
            raise IOError('串口已关闭，请重新扫描')
        if self._send is None:
            self._send = _native()
        termios.tcflush(fd, termios.TCIFLUSH)
        rc = self._send(fd, control, int(kernel), request, len(request))
        if rc:
            # A transmit timeout must never be mistaken for an unused address.
            raise OSError(-rc, os.strerror(-rc))
        return _receive(fd, request, size)

    def read_raw(self, sid, addr, size):
        request = packet(valid_id(sid), 2, [addr, size])
        try:
            return self._exchange(request, size)
        except ServoTimeout:
            return self._exchange(request, size)

    def scan_probe(self, sid):
        # A damaged frame at one address must not hide later responders or
        # make the damaged address available. UART/system errors still abort.
        try:
            value = self.read_raw(sid, 5, 1)
        except ServoTimeout:
            return False
        except _ReplyError:
            return None
        return True if value == bytes([sid]) else None

    def write_raw(self, sid, addr, data):
        valid_id(sid)
        if addr == 5:
            if len(data) != 1 or valid_id(data[0]) == sid:
                raise ValueError('无效的目标 ID')
            # Refresh the source and destination immediately before the only
            # nonvolatile write. Never turn an I/O or framing error into consent.
            if (self.read_raw(sid, 5, 1) != bytes([sid]) or
                    self.read_raw(sid, 40, 1) != b'\0' or
                    self.read_raw(sid, 55, 1) != b'\0'):
                raise IOError('舵机状态已改变，未写入 ID')
            try:
                self.read_raw(data[0], 5, 1)
            except ServoTimeout:
                pass
            else:
                raise ValueError('目标 ID 已被占用，未写入')
        self._exchange(packet(sid, 3, [addr, *data]), 0)

    def clear_turns(self, sid):
        self._exchange(packet(valid_id(sid), 10, []), 0)
        time.sleep(.003)
