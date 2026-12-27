"""Exercise the K230D monitor and shared ServoSetup locally with no hardware."""
import io
import json
import runpy
import sys
import tempfile
import time
import unittest
from contextlib import nullcontext
from http.client import HTTPResponse
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import deploy

ROOT = Path(__file__).resolve().parents[2]


class IDWebTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        board = {'bus': {'k230d_half_duplex': True}, 'policy': {'enabled': False}}
        self.k = NS(check_board=lambda _: board, native_query=Mock(),
                    servo_port=lambda _: nullcontext((4, 5)),
                    imu_session=Mock(side_effect=OSError('no IMU')))
        stubs = {
            'k230d': self.k, 'k230d_gpio': Mock(),
            'deploy.factory_tls': NS(ensure_certificate=Mock()),
            'deploy.k230d_mdns': NS(HOST='easyduck.local'),
            'deploy.k230d_motion': NS(Drive=Mock()),
            'deploy.k230d_live': NS(Live=Mock(), LiveError=Exception, helper=Mock(), VIDEO=()),
        }
        # The editor imports calibration helpers when the first edit arrives.
        self.enterContext(patch.object(sys, 'path', sys.path.copy()))
        with patch.dict(sys.modules, stubs), \
                patch.object(deploy, 'k230d_network', Mock(), create=True), \
                patch.object(deploy, 'k230d_audio', NS(BINARY=()), create=True):
            web = runpy.run_path(str(ROOT / 'deploy/k230d_web.py'))
            app = web['Monitor'](ROOT / 'config/board/k230d.toml', self.state)
        self.handler = web['Handler']
        self.app = app
        self.id_bus = app.id_setup.bus
        self.bus = app.id_setup.bus = web['studio'].MockBus({'zero': {'1': 2000, '20': 2048}})
        self.bus.write_raw = Mock(wraps=self.bus.write_raw)
        self.bus.id_write_attempts = 1
        app.bus.port = (4, 5)
        self.addCleanup(app.close)

    def cmd(self, op, client='page', **fields):
        return self.app.command(dict(op=op, **fields), client)

    def scan(self):
        self.cmd('id_enter')
        self.cmd('id_scan')
        for _ in range(100):
            self.app.id_tick()
            if not self.app.id_setup.scanning:
                break
        self.assertEqual(self.app.id_setup.found, sorted(self.bus.pos))
        self.assertEqual(self.app.id_setup.next_id, 254)

    def test_idle_release_preserves_draft_and_reopens_editor(self):
        app = self.app
        self.assertIsNone(app._editor)
        self.cmd('discard')
        editor, revision = app._editor, app.revision
        self.assertIsNotNone(editor)
        with app.lock:
            app._retire(force=True)
        self.assertIsNone(app._editor)
        self.assertIsNone(app.id_setup._bus)
        self.assertEqual(app.revision, revision)
        self.cmd('discard')
        self.assertIsNot(app._editor, editor)
        self.assertEqual(app.revision, revision + 1)

    def test_preflight_and_change_preserve_profile_and_leave_torque_off(self):
        self.scan()
        with self.assertRaises(ValueError):
            self.cmd('id_change', id=1, new_id=30, single_confirmed=True)
        self.cmd('id_select', id=1)
        self.app.id_setup.scan_uncertain = [30]
        with self.assertRaisesRegex(ValueError,'回复异常'):
            self.cmd('id_change',id=1,new_id=30,single_confirmed=True)
        self.app.id_setup.scan_uncertain.clear()
        for dest, confirm in [(30, False), (30, 1), (20, True), (255, True), (True, True)]:
            with self.assertRaises(ValueError):
                self.cmd('id_change', id=1, new_id=dest, single_confirmed=confirm)
        self.bus.pos[30], self.bus.on[30] = 2000, False
        with self.assertRaises(ValueError):
            self.cmd('id_change', id=1, new_id=30, single_confirmed=True)
        del self.bus.pos[30], self.bus.on[30]
        self.bus.on[1] = True
        with self.assertRaises(ValueError):
            self.cmd('id_change', id=1, new_id=30, single_confirmed=True)
        self.bus.on[1] = False
        self.cmd('id_select', id=1)
        self.bus.write_raw.assert_not_called()
        self.cmd('id_change', id=1, new_id=30, single_confirmed=True)
        self.assertEqual(self.bus.pos, {30: 2000, 20: 2048})
        self.assertEqual(self.bus.on, {30: False, 20: False})
        self.assertEqual(self.bus.locks[30], 1)
        self.assertEqual(self.app.id_setup.found, [])
        journal = self.state / 'servo-id-changes.jsonl'
        rows = [json.loads(r) for r in journal.read_text().splitlines()]
        self.assertEqual([r['event'] for r in rows], ['before', 'after'])
        self.assertTrue(rows[-1]['verified'])
        self.assertFalse((self.state / 'visual_calibration.json').exists())
        self.cmd('id_exit')
        self.assertFalse(self.app.id_setup.active)

    def test_owner_and_mode_interlocks(self):
        for client in (None, '', ' ', 'x' * 81):
            with self.assertRaises(ValueError):
                self.cmd('id_enter', client)
        self.app.drive = Mock()
        with self.assertRaises(ValueError):
            self.cmd('id_enter')
        self.app.drive = None
        self.app.held.add(30)
        with self.assertRaises(ValueError):
            self.cmd('id_enter')
        self.app.held.clear()
        self.cmd('id_enter')
        self.assertTrue(self.app.state('page')['id_setup']['owned'])
        self.assertTrue(self.app.state('other')['id_setup']['busy'])
        for op in ('id_scan','off_all','id_change','id_relax','id_enter','id_exit'):
            with self.assertRaises(ValueError):
                self.cmd(op,'other')
        for op in ('on_all','save','preview','confirm_saved_home','imu_detect','torque'):
            with self.assertRaises(ValueError):
                self.cmd(op)
        with self.assertRaises(ValueError):
            self.app.control('control', {'preference':'web'}, 'other', 0)
        self.cmd('id_scan')
        self.app.id_tick()
        self.cmd('id_stop')
        self.cmd('id_exit')
        self.bus.write_raw.assert_not_called()

    def test_power_requires_selection_and_expiry_only_releases_own_hold(self):
        self.scan()
        self.cmd('id_select', id=1)
        with self.assertRaises(ValueError):
            self.cmd('id_hold', id=20)
        self.cmd('id_hold', id=1)
        self.assertEqual(self.bus.on, {1:True, 20:False})
        for op in ('id_exit','id_scan','id_change','id_select'):
            with self.assertRaises(ValueError):
                self.cmd(op,id=1,new_id=30,single_confirmed=True)
        self.app.id_deadline = 0
        self.app.state('other')
        self.app.id_tick()
        self.assertFalse(self.app.id_setup.active)
        self.bus.write_raw.assert_called_once_with(1,40,[0])
        self.cmd('id_enter','other')
        self.assertEqual(self.app.id_setup.found, [])
        self.bus.write_raw.assert_called_once()

    def test_explicit_relax_and_no_replay_on_close(self):
        self.scan()
        self.cmd('id_select', id=1)
        self.cmd('id_hold', id=1)
        self.cmd('id_relax', id=1)
        self.assertFalse(self.bus.on[1])
        self.app.session_end(self.app.id_session)
        self.assertFalse(self.app.id_setup.active)
        self.bus.write_raw.assert_called_once_with(1,40,[0])

    def test_scan_without_imu_or_ready_port_and_no_normal_poll(self):
        self.app.bus.port = None
        self.app.poll_ids = Mock(side_effect=AssertionError('poll during id mode'))
        self.cmd('id_enter')
        self.cmd('id_scan')
        self.app.thread.start()
        end = time.monotonic() + 2
        while self.app.id_setup.scanning and time.monotonic() < end:
            time.sleep(.01)
        self.assertEqual(self.app.id_setup.next_id, 254)
        self.assertEqual(self.app.id_setup.found, [1,20])
        self.app.poll_ids.assert_not_called()
        self.k.imu_session.assert_not_called()
        self.bus.write_raw.assert_not_called()

    def test_bad_normal_imu_does_not_end_the_new_id_session(self):
        self.app.bus.port = None
        # Keep the injected virtual ID bus until the simulated session starts.
        self.app._editor_until = time.monotonic() + 4
        def invalid_imu(*_args, **_kw):
            self.cmd('id_enter')
            self.cmd('id_scan')
            raise ValueError('invalid SFLP quaternion')
        self.k.imu_session.side_effect = invalid_imu
        self.app.state('page')
        self.app.thread.start()
        end = time.monotonic() + 2
        while self.app.id_setup.next_id < 254 and time.monotonic() < end:
            time.sleep(.01)
        self.assertEqual(self.app.id_setup.found,[1,20])
        self.assertEqual(self.app.id_setup.next_id,254)
        self.k.imu_session.assert_called_once()

    def test_real_id_adapter_with_virtual_uart(self):
        from collections import Counter
        bus = self.app.id_setup.bus = self.id_bus
        sent = Counter()
        def serial(request, size):
            sid, op, addr = request[2], request[4], request[5]
            if op == 2:
                return self.bus.read_raw(sid,addr,size)
            sent[addr] += 1
            self.bus.write_raw(sid,addr,request[6:-1])
        bus._exchange = serial
        self.scan()
        self.cmd('id_select',id=1)
        self.cmd('id_change',id=1,new_id=30,single_confirmed=True)
        self.assertEqual(sent, {55:2,5:1})
        self.assertEqual(self.bus.on,{30:False,20:False})
        self.assertFalse(self.app.id_pending())

    def test_authenticated_usb_route(self):
        server = NS(secure=True, usb_setup=True, usb_link=True, server_address=('192.168.7.1',443),
                    server_port=443, app=self.app)
        c = Mock()
        req = b'GET /navigate?target=servo_setup&lang=en HTTP/1.1\r\nHost: 192.168.7.1\r\nConnection: close\r\n\r\n'
        c.makefile.return_value = io.BytesIO(req)
        self.handler(c, ('192.168.7.2', 12345), server)
        c.makefile.return_value = io.BytesIO(b''.join(s.args[0] for s in c.sendall.call_args_list))
        response = HTTPResponse(c)
        response.begin()
        self.assertEqual(response.status,302)
        self.assertEqual(response.getheader('Location'),'https://192.168.7.1:8766/?lang=en#servo-id')


if __name__ == '__main__':
    unittest.main()
