"""Offline assertions. No real serial device, GPIO, or power commands."""
from contextlib import ExitStack
import errno
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
with patch.object(sys, 'path', [str(ROOT / 'calibration'), str(ROOT), *sys.path]):
    from hardware import ServoTimeout, packet
    from calibration import k230d_id as io
    from servo_setup import ServoSetup


class Wire:
    def __init__(self):
        self.writes, self.requests, self.faults = [], [], {}
        self.reg = {}
        self.ack = None
        self.rc = 0
        for sid in (0, 1, 31, 253):
            self.add(sid)

    def add(self, sid):
        r = self.reg[sid] = bytearray(80)
        r[5], r[33], r[44], r[55], r[57] = sid, 4, 180, 1, 8

    def send(self, fd, line, kernel, q, size):
        self.requests.append((fd, line, kernel, q))
        self.pending = b''
        if self.rc:
            return self.rc
        sid, op, addr = q[2], q[4], q[5]
        r = self.reg.get(sid)
        if op == 2:
            if (sid, addr) in self.faults:
                self.pending = self.faults[sid, addr]
            elif r is not None:
                self.pending = packet(sid, 0, r[addr:addr+q[6]])
        elif op == 3:
            self.writes.append((sid, addr, q[6:-1]))
            r[addr:addr+len(q)-7] = q[6:-1]
            if addr == 5:
                self.reg[r[5]] = self.reg.pop(sid)
            if self.ack:
                self.pending = packet(r[5] if self.ack == 'new' else sid, 0, [])
        else:
            raise AssertionError('Unexpected command')
        return 0

    def read(self, fd, count):
        data, self.pending = self.pending, b''
        return data


class IdTransportTest(unittest.TestCase):
    def setUp(self):
        self.wire = wire = Wire()
        self.port = SimpleNamespace(port=(13, SimpleNamespace(fd=17)))
        self.bus = io.IdBus(self.port)
        self.bus._send = wire.send
        self.setup = ServoSetup(self.bus)
        self.setup.active = True
        stk = ExitStack()
        self.addCleanup(stk.close)
        stk.enter_context(patch.dict(sys.modules, termios=SimpleNamespace(
            tcflush=lambda *_: None, TCIFLUSH=0)))
        stk.enter_context(patch.object(io, 'os', SimpleNamespace(
            read=wire.read, strerror=io.os.strerror)))
        stk.enter_context(patch.object(io, 'select', SimpleNamespace(
            select=lambda *_: (bool(wire.pending), (), ()))))
        stk.enter_context(patch('time.sleep'))

    def scan(self):
        self.setup.scan()
        for _ in range(254):
            if not self.setup.scanning:
                break
            self.setup.tick()

    def test_scan_range_borrowed_port_and_no_writes(self):
        self.scan()
        self.assertEqual(self.setup.found, [0, 1, 31, 253])
        self.assertTrue(self.setup.state()['complete'])
        self.assertEqual(self.wire.writes, [])
        self.assertEqual(len(self.wire.requests), 4 + 250 * 2)
        self.assertEqual(self.wire.requests[0][:3], (13, 17, 1))
        self.port.port = (22, 23)
        self.setup.select(253)
        self.assertEqual(self.wire.requests[-1][:3], (22, 23, 0))
        self.port.port = None
        with self.assertRaises(IOError):
            self.setup.select(253)
        self.assertIsNone(self.setup.selected['torque'])

    def test_partial_bad_alarm_not_empty_scan_continues(self):
        self.wire.faults[3, 5] = b'\0'
        self.wire.faults[10, 5] = packet(10, 0, [10])[:-1] + b'\0'
        self.wire.faults[11, 5] = packet(11, 2, [11])
        self.wire.faults[12, 5] = packet(12, 0, [13])
        self.scan()
        self.assertEqual(self.setup.state()['scan_uncertain'], [3, 10, 11, 12])
        self.assertEqual(self.setup.found, [0, 1, 31, 253])
        self.wire.faults.clear()
        self.setup.select(1)
        with self.assertRaises(ValueError):
            self.setup.change(1, 10, True)
        self.assertEqual(self.wire.writes, [])
        self.scan()
        self.assertEqual(self.setup.scan_uncertain, [])

    def test_transmit_timeout_is_not_an_absent_servo(self):
        self.wire.rc = -errno.ETIMEDOUT
        with self.assertRaises(OSError) as exc:
            self.setup.probe(10)
        self.assertNotIsInstance(exc.exception, ServoTimeout)
        self.scan()
        self.assertTrue(self.setup.error)
        self.assertEqual(self.setup.next_id, 0)

    def test_unassigned_hold_relax_and_one_time_write(self):
        self.scan()
        self.setup.select(1)
        self.setup.hold(1)
        self.assertTrue(self.setup.selected['torque'])
        self.assertEqual(self.wire.reg[1][42:44], self.wire.reg[1][56:58])
        with self.assertRaises(ValueError):
            self.setup.change(1, 30, True)
        self.setup.relax(1)
        self.assertFalse(self.setup.selected['torque'])
        self.assertEqual(self.wire.reg[1][46:48], b'\0\0')
        self.assertTrue(all(sid == 1 for sid, _, _ in self.wire.writes))
        self.wire.writes.clear()
        self.setup.change(1, 30, True)
        self.assertEqual(self.wire.writes, [(1, 55, b'\0'), (1, 5, b'\x1e'), (30, 55, b'\1')])
        self.assertNotIn(1, self.wire.reg)
        self.assertEqual(self.wire.reg[30][40], 0)
        self.assertEqual(self.wire.reg[30][55], 1)

    def test_ack_can_use_old_or_new_address(self):
        for current, new, mode in ((0, 10, 'old'), (253, 11, 'new')):
            self.wire.ack = mode
            self.scan()
            self.setup.select(current)
            self.setup.change(current, new, True)
            self.assertEqual(self.wire.reg[new][5], new)
            self.assertEqual(self.wire.reg[new][55], 1)

    def test_destination_invalid_after_scan_never_writes(self):
        self.scan()
        self.setup.select(1)
        for bad in (b'\xff', b'\0', packet(30, 0, [30]) + b'\0'):
            self.wire.faults[30, 5] = bad
            with self.assertRaises(IOError):
                self.setup.change(1, 30, True)
        self.assertEqual(self.wire.writes, [])

    def test_reserved_ids_never_transmit(self):
        for i in (-1, True, '1', 254, 255):
            with self.assertRaises(ValueError):
                self.bus.read_raw(i, 5, 1)
            with self.assertRaises(ValueError):
                self.bus.write_raw(1, 5, [i])
        self.assertEqual(self.wire.requests, [])


if __name__ == '__main__':
    unittest.main()
