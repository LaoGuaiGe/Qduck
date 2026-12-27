"""Bench checks for K230D Lite + EasyDuck, no servo writes or motion."""
import argparse
import contextlib
import ctypes
import errno
import fcntl
import math
import os
from pathlib import Path
import select
import struct
import termios
import time
import tomllib

from calibration_math import IDS
from k230d_gpio import MODEL, TX_ENABLE, mux, output, pads
from hardware import packet, payload
from imu import configuration
from imu.lsm6dsv16x_reader import LsmDriver
from imu.transport import I2c

PROFILE = Path(__file__).resolve().parents[1] / "config/board/k230d.toml"


def check_board(profile=PROFILE):
    if Path("/proc/device-tree/model").read_bytes().rstrip(b"\0") != MODEL:
        raise RuntimeError("Expected K230D CanMV Lushanpi Lite")
    with profile.open("rb") as f:
        cfg = tomllib.load(f)
    if (cfg["bus"]["port"], cfg["imu"]["i2c_dev"]) != ("/dev/ttyS1", "/dev/i2c-0"):
        raise RuntimeError("Unexpected K230D port assignment")
    return cfg


def require_idle(device):
    for path in Path("/proc").glob("[0-9]*/fd/*"):
        try:
            target = os.readlink(path)
        except (FileNotFoundError, ProcessLookupError):
            continue
        if target == device:
            raise RuntimeError(f"{device} is in use")


def _idle_imu_registers(bus, *, resume_robotd):
    regs = (0x12, 0x15, 0x17, 7, 8, 9, 0x0a, 0x10, 0x11)
    saved = {r: bus.reg(r)[0] for r in regs}
    if not any(saved[r] for r in (7, 8, 9, 0x0a, 0x10, 0x11)):
        return saved
    # robotd closes the device with its 240 Hz stream still running.
    if not resume_robotd or tuple(saved.values()) != (0x44, 2, 1, 0, 0, 0, 6, 7, 7):
        raise RuntimeError("IMU already active")
    # Stop both sensors and enter FIFO bypass. Restore idle on exit.
    for reg in (0x10, 0x11, 0x0a):
        bus.set(reg, 0)
        saved[reg] = 0
    if any(bus.reg(reg)[0] for reg in (0x10, 0x11, 0x0a)):
        raise IOError("IMU stream did not stop")
    return saved


@contextlib.contextmanager
def imu_session(profile=PROFILE, *, resume_robotd=False):
    cfg = configuration(profile)
    if (cfg["model"], cfg["i2c_addr"], cfg["fusion"]) != ("lsm6dsv16x", 0x6b, "sflp"):
        raise RuntimeError("Expected expansion board LSM6DSV16X")
    dev = cfg["i2c_dev"]
    if "91405000.i2c" not in Path("/sys/class/i2c-dev/i2c-0/device").resolve().parts:
        raise RuntimeError("Unexpected I2C controller")
    require_idle(dev)
    bus = I2c(dev, cfg["i2c_addr"])
    try:
        if bus.reg(1)[0] != 0 or bus.reg(0x0f)[0] != 0x70:
            raise RuntimeError("Unexpected IMU bank or WHO_AM_I")
        saved = _idle_imu_registers(bus, resume_robotd=resume_robotd)
        try:
            bus.set(1, 0x80)
            aux = {r: bus.reg(r)[0] for r in (0x44, 0x5e, 4)}
        finally:
            bus.set(1, 0)
        try:
            with contextlib.closing(LsmDriver(cfg)) as driver:
                yield driver
        finally:
            bus.set(1, 0)
            for reg in (0x10, 0x11, 0x0a):
                bus.set(reg, 0)
            try:
                bus.set(1, 0x80)
                for reg, val in aux.items():
                    bus.set(reg, val)
                if any(bus.reg(r)[0] != v for r, v in aux.items()):
                    raise IOError("Embedded function restore failed")
            finally:
                bus.set(1, 0)
            for reg, val in saved.items():
                bus.set(reg, val)
            if any(bus.reg(r)[0] != v for r, v in saved.items()):
                raise IOError("IMU restore failed")
            print("IMU registers restored")
    finally:
        bus.close()


def imu_test():
    with imu_session() as driver:
        n = dict(gyro=0, accel=0, quat=0)
        gravity = []
        start = time.monotonic()
        while time.monotonic() - start < 3:
            sample = driver.read()
            for key, (vec, _) in sample.items():
                if not all(map(math.isfinite, vec)):
                    raise IOError("Non-finite IMU value")
                n[key] += 1
                if key == "accel":
                    gravity.append(math.hypot(*vec))
            time.sleep(.004)
        print("LSM6DSV16X WHO_AM_I=0x70 samples", n)
        if not all(n.values()):
            raise IOError("Missing IMU data")
        print("mean acceleration m/s^2", round(sum(gravity) / len(gravity), 3))


def read_request(sid, addr, size):
    if sid not in IDS or (addr, size) not in ((40, 1), (56, 15)):
        raise ValueError("Only known joint torque and feedback reads allowed")
    return packet(sid, 2, [addr, size])


def sync_request(addr, size):
    if (addr, size) not in ((40, 1), (56, 15)):
        raise ValueError("Only known joint torque and feedback reads allowed")
    return packet(254, 0x82, [addr, size, *IDS])


def split_sync(raw, addr, size):
    """Resynchronize at packet boundaries. Only absent packets may be re-read."""
    result = {}
    offset = 0
    while True:
        start = raw.find(b'\xff\xff', offset)
        if start < 0 or start + 4 > len(raw):
            break
        sid = raw[start+2]
        if sid == 255:
            offset = start+1
            continue
        if sid not in IDS or sid in result or raw[start+3] != size+2:
            raise IOError("Unexpected sync reply ID or length")
        offset = start+size+6
        if offset > len(raw):
            break
        try:
            block = payload(read_request(sid, addr, size), bytes(raw[start:offset]), size)
            if block is None:
                raise IOError("Invalid sync response")
            result[sid] = block
        except OSError as exc:
            # Keep validated servo alarms and malformed packets separate from timeouts.
            result[sid] = exc.with_traceback(None)
    return result


def _group_once(fd, line, query, addr, size):
    request = sync_request(addr, size)
    width = size + 6
    total = width * len(IDS)
    last = bytes([255, 255, IDS[-1], size+2])
    termios.tcflush(fd, termios.TCIFLUSH)
    rc = query(fd, line, request, len(request))
    # The native helper returns to RX even if waiting for TEMT timed out.
    # Drain that reply window before any other request. A late alarm is
    # still an alarm, even when we cannot trust the rest of a timed-out poll.
    if rc and rc != -errno.ETIMEDOUT:
        raise OSError(-rc, os.strerror(-rc))
    deadline = time.monotonic() + (.007 if size == 15 else .005)
    raw = bytearray()
    while len(raw) < total:
        left = deadline - time.monotonic()
        if left <= 0 or not select.select([fd], [], [], left)[0]:
            break
        chunk = os.read(fd, total-len(raw))
        if not chunk:
            raise IOError("UART1 closed")
        raw.extend(chunk)
        if len(raw) >= width and raw[-width:4-width] == last:
            break
    result = split_sync(raw, addr, size)
    if rc:
        if not fcntl.ioctl(fd, 0x5459, bytes(4))[0] & 1:
            raise TimeoutError("UART1 still transmitting after sync timeout")
        # Force the existing one-shot group retry. Only a fresh, validated
        # response can supply data. Never retry an alarm or checksum failure.
        return {sid: v for sid, v in result.items() if isinstance(v, OSError)}
    return result


def read_group(fd, line, query, addr, size):
    result = _group_once(fd, line, query, addr, size)
    missing = [sid for sid in IDS if sid not in result]
    first_missing = len(missing)
    # A delayed DE transition can truncate several adjacent replies. One
    # complete replacement snapshot is cheaper than many individual probes.
    # Never discard a device alarm or a checksum failure from either pass.
    if first_missing > 3 and not any(isinstance(v, OSError) for v in result.values()):
        result = _group_once(fd, line, query, addr, size)
        missing = [sid for sid in IDS if sid not in result]
    for sid in missing:
        if len(missing) > 3:
            result[sid] = TimeoutError(f"ID {sid}: incomplete sync feedback")
            continue
        try:
            try:
                result[sid] = read_servo(fd, line, query, sid, addr, size)
            except TimeoutError:
                result[sid] = read_servo(fd, line, query, sid, addr, size)
        except OSError as exc:
            result[sid] = exc.with_traceback(None)
    return result, first_missing



class _KernelLine:
    """Keep the module handle distinct from a GPIO line number."""
    def __init__(self, fd):
        self.fd = fd


@contextlib.contextmanager
def _tx_line():
    module = Path("/sys/module/easyduck_uart1")
    try:
        version = (module / "parameters/calib_v1").read_text().strip()
    except FileNotFoundError:
        if not module.is_dir():
            raise RuntimeError("UART1 driver unavailable")
        with output(TX_ENABLE) as line:
            yield line
        return
    if version != "1":
        raise RuntimeError("Unsupported UART1 calibration interface")
    fd = os.open("/dev/easyduck-uart1", os.O_WRONLY | os.O_CLOEXEC)
    line = _KernelLine(fd)
    try:
        yield line
    finally:
        line.fd = -1
        os.close(fd)


_JOINTS = bytes((20,21,22,23,24,30,31,32,33,34,10,11,12,13,14))


def _allowed(q, n, calibration):
    if (type(q) is not bytes or type(n) is not int or n != len(q) or n not in (6,8,9,23)
            or q[:2] != b"\xff\xff" or q[3] != n-4 or sum(q[2:]) & 255 != 255):
        return False
    sid, op = q[2], q[4]
    if not calibration:
        if n not in (8,23) or (q[5], q[6]) not in ((40,1), (56,15)):
            return False
        if n == 8:
            return sid in _JOINTS and op == 2
        return sid == 254 and op == 0x82 and q[7:-1] == _JOINTS
    if sid not in _JOINTS:
        return False
    if op == 10:
        return n == 6
    if op == 2:
        return n == 8 and (q[5], q[6]) in ((33,1),(9,4),(28,2),(42,2),(44,2),(46,2),(50,2))
    if op != 3:
        return False
    if n == 8:
        return q[5] == 40 and q[6] <= 1
    return n == 9 and ((q[5] == 42 and q[7] < 16) or q[5] in (44,46)
                       or (q[5] == 50 and q[6:8] == bytes((10,20))))


def native_query(*, calibration=False):
    lib = ctypes.CDLL(str(Path(__file__).with_name("k230d_uart.so")))
    query = lib.k230d_calibrate if calibration else lib.k230d_query
    query.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t)
    query.restype = ctypes.c_int

    # Avoid Python's automatic EINTR retry for a possibly transmitted frame.
    write_once = ctypes.CDLL(None, use_errno=True).write
    write_once.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t)
    write_once.restype = ctypes.c_ssize_t

    def transmit(tty, line, request, size):
        if not _allowed(request, size, calibration):
            return -errno.EINVAL
        if type(line) is int:
            return query(tty, line, request, size)
        if type(line) is not _KernelLine or line.fd < 0:
            return -errno.EBADF
        if request[4] == 10:
            return query(tty, line.fd, request, size)
        sent = write_once(line.fd, request, size)
        if sent < 0:
            return -(ctypes.get_errno() or errno.EIO)
        return 0 if sent == size else -errno.EIO

    return transmit


def read_servo(fd, line, query, sid, addr, size):
    return exchange(fd, line, query, read_request(sid, addr, size), size)


def exchange(fd, line, query, request, size):
    sid = request[2]
    termios.tcflush(fd, termios.TCIFLUSH)
    rc = query(fd, line, request, len(request))
    if rc:
        raise OSError(-rc, os.strerror(-rc))
    deadline = time.monotonic() + .002
    reply = bytearray()
    while len(reply) < size+6:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
            if request[4] == 3 and not size:
                # A clipped first sync byte leaves the entire checksummed status.
                # Restore framing only, then validate ID, length, checksum and alarm.
                if len(reply) == 5 and reply[:2] == bytes((255, sid)):
                    reply[:0] = b'\xff'
                    break
                # No ACK, or a normal status missing only its final checksum.
                # Neither confirms success. Each Bus write requires a separate
                # matching register readback. Never retry the write.
                if not reply or reply == packet(sid, 0, [])[:-1]:
                    return None
            raise TimeoutError(f"ID {sid}: received {len(reply)}/{size+6} bytes")
        chunk = os.read(fd, size+6-len(reply))
        if not chunk:
            raise IOError("UART1 closed")
        reply.extend(chunk)
    data = payload(request, bytes(reply), size)
    if data is None:
        raise IOError(f"ID {sid}: unexpected response")
    return data


@contextlib.contextmanager
def servo_port(path):
    if path != "/dev/ttyS1" or Path("/sys/class/tty/ttyS1/device").resolve().name != "91401000.serial":
        raise RuntimeError("Expected UART1")
    require_idle(path)
    with pads() as page:
        if [mux(page, p) >> 11 & 7 for p in (3, 4, TX_ENABLE)] != [3, 3, 0]:
            raise RuntimeError("Check UART1 pin mux")
    with open(path, "r+b", buffering=0, opener=lambda p, f: os.open(p, f | os.O_NOCTTY | os.O_NONBLOCK)) as port:
        fd = port.fileno()
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        original = termios.tcgetattr(fd)
        if struct.unpack("I", fcntl.ioctl(fd, termios.TIOCMGET, bytes(4)))[0] & 0x8000:
            raise RuntimeError("Internal loopback enabled")
        fcntl.ioctl(fd, termios.TIOCEXCL)
        try:
            cfg = termios.tcgetattr(fd)
            cfg[:6] = [0, 0, termios.CS8 | termios.CLOCAL | termios.CREAD, 0,
                       termios.B1000000, termios.B1000000]
            cfg[6][termios.VMIN] = cfg[6][termios.VTIME] = 0
            termios.tcsetattr(fd, termios.TCSANOW, cfg)
            if termios.tcgetattr(fd)[4:6] != cfg[4:6]:
                raise RuntimeError("Cannot set 1 Mbps")
            if not fcntl.ioctl(fd, 0x5459, bytes(4))[0] & 1:
                raise RuntimeError("UART1 not idle")
            with _tx_line() as line:
                yield fd, line
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, original)
            fcntl.ioctl(fd, termios.TIOCNXCL)


def servo_test(port, ids, rounds):
    query = native_query()
    retries = 0
    failed = 0
    period_ns = 20_000_000
    elapsed = []

    def read(sid, addr, size):
        nonlocal retries
        try:
            return read_servo(fd, line, query, sid, addr, size)
        except TimeoutError:
            # One retry for a missing/short reply. Never mask an alarm or bad checksum.
            retries += 1
            return read_servo(fd, line, query, sid, addr, size)

    with servo_port(port) as (fd, line):
        torque = {sid: read(sid, 40, 1)[0] for sid in ids}
        start = time.monotonic_ns()
        last = {}
        for i in range(rounds):
            release = start + i * period_ns
            remaining = release - time.monotonic_ns()
            if remaining > 0:
                time.sleep(remaining / 1e9)
            for sid in ids:
                try:
                    last[sid] = read(sid, 56, 15)
                except TimeoutError:
                    failed += 1
                    last.pop(sid, None)
            elapsed.append(time.monotonic_ns() - release)
    for sid, block in last.items():
        print(f"ID={sid} torque={torque[sid]} raw={int.from_bytes(block[:2], 'little')} "
              f"V={block[6]/10:.1f} temp={block[7]}")
    late = sum(x >= period_ns for x in elapsed)
    print(f"reads={rounds*len(ids)} retries_including_torque={retries} failed={failed} "
          f"cycles={rounds} late={late} max_ms={max(elapsed)/1e6:.3f}")
    if failed or late:
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("check", choices=("imu", "servos"))
    parser.add_argument("--id", type=int, choices=IDS)
    parser.add_argument("--rounds", type=int, default=1, help="Feedback cycles at 50 Hz")
    args = parser.parse_args()
    if not 1 <= args.rounds <= 3000:
        parser.error("--rounds must be between 1 and 3000")
    if args.check != "servos" and (args.id is not None or args.rounds != 1):
        parser.error("--id and --rounds are for servos only")
    config = check_board()
    if args.check == "imu":
        imu_test()
    else:
        servo_test(config["bus"]["port"], IDS if args.id is None else [args.id], args.rounds)
