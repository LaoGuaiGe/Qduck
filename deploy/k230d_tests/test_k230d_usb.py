"""Run from the repository root: python -m unittest discover -s deploy/k230d_tests -p test_k230d_usb.py"""
import io
import json
import runpy
import socket
import sys
import tempfile
import unittest
from contextlib import contextmanager
from http.client import HTTPResponse
from pathlib import Path
from threading import Event
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, Mock, call, patch

from deploy import usb_onboarding as usb


def request(handler, server, method, path, host, origin=None):
    """Use an in-memory HTTP exchange, including the handler's normal parser."""
    headers = [f'{method} {path} HTTP/1.1', f'Host: {host}', 'Connection: close']
    body = ''
    if method == 'POST':
        headers += [f'Origin: {origin or "https://" + host}', 'Content-Type: application/json',
                    'Content-Length: 2']
        body = '{}'
    client = Mock()
    client.makefile.return_value = io.BytesIO(('\r\n'.join(headers) + '\r\n\r\n' + body).encode())
    handler(client, ('192.168.7.2', 10000), server)
    reply = b''.join(c.args[0] for c in client.sendall.call_args_list)
    client.makefile.return_value = io.BytesIO(reply)
    response = HTTPResponse(client, method=method)
    response.begin()
    return response


class UsbSessionTests(unittest.TestCase):
    def test_plain_http_redirect_has_fixed_destination_and_no_body(self):
        for method in ('GET', 'HEAD', 'POST'):
            with self.subTest(method=method):
                response = request(usb.Redirect, Mock(), method, '/path?test=1', 'other.invalid')
                if method == 'POST':
                    self.assertEqual(response.status, 501)
                    self.assertIsNone(response.getheader('Location'))
                else:
                    self.assertEqual(response.status, 302)
                    self.assertEqual(response.getheader('Location'), 'https://192.168.7.1/')
                    self.assertEqual(response.getheader('Cache-Control'), 'no-store')
                    self.assertEqual(response.getheader('Content-Length'), '0')
                    self.assertEqual(response.read(), b'')

    def test_redirect_binds_usb_before_listen_and_closes_on_error(self):
        with patch.object(socket, 'SO_BINDTODEVICE', 25, create=True), \
                patch.object(usb, 'ThreadingHTTPServer') as factory:
            server = factory.return_value
            self.assertIs(usb.redirect_server(), server)
            factory.assert_called_once_with(('192.168.7.1', 80), usb.Redirect, bind_and_activate=False)
            self.assertEqual(server.mock_calls, [
                call.socket.setsockopt(socket.SOL_SOCKET, 25, b'usb0\0'),
                call.server_bind(), call.server_activate()])
            server.server_bind.side_effect = OSError('port busy')
            with self.assertRaises(OSError):
                usb.redirect_server()
            server.server_close.assert_called_once()

    def test_dhcp_uses_only_usb_and_supplies_no_default_route_or_dns(self):
        rows = [line.split() for line in usb.DHCP.splitlines() if line.strip()]
        self.assertIn(['interface', 'usb0'], rows)
        for name in ('start', 'end'):
            self.assertIn([name, '192.168.7.2'], rows)
        options = {r[1]: r[2:] for r in rows if r[0] in ('opt', 'option')}
        self.assertEqual(options['subnet'], ['255.255.255.252'])
        self.assertFalse({'router', 'dns', 'staticroutes', 'msstaticroutes'} & options.keys())

    @contextmanager
    def session(self):
        self.https = {p: MagicMock() for p in (443, 9527, 8766)}
        for server in self.https.values():
            server.__enter__.return_value = server
        self.http = MagicMock()
        self.http.__enter__.return_value = self.http
        self.dhcp = Mock()
        self.dhcp.poll.return_value = None

        def factory(addr):
            self.assertEqual(addr[0], '192.168.7.1')
            return self.https[addr[1]]

        done = Event()
        done.wait = Mock(return_value=False)
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(usb, 'RUNTIME', Path(tmp)), \
                patch.object(usb, 'UDC', Path(tmp) / 'absent'), \
                patch.object(usb, 'linked', side_effect=[True, False]), \
                patch.object(usb, 'has_address', return_value=False), \
                patch.object(usb, 'ip') as self.ip, \
                patch.object(usb, 'redirect_server', return_value=self.http) as self.redirect, \
                patch.object(socket, 'SO_BINDTODEVICE', 25, create=True), \
                patch.object(usb, 'threading') as self.threads, \
                patch.object(usb.subprocess, 'Popen', return_value=self.dhcp) as self.launch:
            yield lambda: usb.serve_session(Mock(), done, factory)

    def test_unplug_stops_four_listeners_dhcp_and_only_the_usb_address(self):
        with self.session() as run:
            run()
        for port, server in self.https.items():
            self.assertIs(server.secure, True)
            self.assertIs(server.usb_link, True)
            self.assertIs(server.usb_setup, port == 443)
            server.socket.setsockopt.assert_called_once_with(socket.SOL_SOCKET, 25, b'usb0\0')
        for server in [self.http, *self.https.values()]:
            server.shutdown.assert_called_once()
            server.__exit__.assert_called_once()
        self.assertEqual(self.threads.Thread.return_value.start.call_count, 4)
        self.dhcp.terminate.assert_called_once()
        self.dhcp.wait.assert_called_once()
        self.assertEqual(self.ip.call_args_list, [
            call('link', 'set', 'usb0', 'up'),
            call('address', 'add', '192.168.7.1/30', 'dev', 'usb0'),
            call('address', 'del', '192.168.7.1/30', 'dev', 'usb0')])

    def test_redirect_failure_keeps_https_and_dhcp_available(self):
        with self.session() as run:
            self.redirect.side_effect = OSError(98, 'busy')
            run()
        self.assertEqual(self.threads.Thread.return_value.start.call_count, 3)
        self.launch.assert_called_once()
        self.http.shutdown.assert_not_called()

    def test_dhcp_exit_releases_all_listeners(self):
        with self.session() as run:
            self.dhcp.poll.return_value = 1
            with self.assertRaises(OSError):
                run()
        for server in [self.http, *self.https.values()]:
            server.shutdown.assert_called_once()
            server.__exit__.assert_called_once()
        self.assertEqual(self.ip.call_args, call('address', 'del', '192.168.7.1/30', 'dev', 'usb0'))


class UsbAccessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Import the real HTTP handler with board-specific dependencies isolated.
        stubs = {
            'k230d': Mock(), 'k230d_gpio': Mock(), 'imu': NS(BacklogError=Exception),
            'calibration': NS(server=NS(App=object, Bus=object, ServoSetup=object)),
            'deploy': NS(k230d_network=Mock(), usb_onboarding=usb, k230d_audio=NS(BINARY=()),
                         k230d_camera=Mock(), k230d_isp=Mock()),
            'deploy.factory_tls': NS(ensure_certificate=Mock()),
            'deploy.k230d_mdns': NS(HOST='easyduck.local'),
            'deploy.k230d_motion': NS(Drive=Mock()),
            'deploy.k230d_guard': NS(guard=Mock(), choice=Mock(), reason=Mock()),
            'deploy.k230d_demand': NS(private=Mock(), release_pages=Mock()),
            'deploy.k230d_trace': NS(trace=Mock()),
            'deploy.k230d_live': NS(Live=Mock(), LiveError=Exception, helper=Mock(), VIDEO=()),
        }
        with patch.dict(sys.modules, stubs), patch.object(sys, 'path', sys.path.copy()):
            module = runpy.run_path(str(Path(usb.__file__).with_name('k230d_web.py')))
            cls.handler = module['Handler']
            cls.monitor = module['Monitor']

    def test_voice_hints_use_only_an_existing_drive(self):
        app = NS(drive=None)
        sway = [1., -2., 0.]
        self.monitor.speech(app, .3, sway_deg=sway)
        self.assertIsNone(app.drive)
        app.drive = Mock()
        self.monitor.speech(app, .3, sway_deg=sway)
        app.drive.speech.assert_called_once_with(.3, listening=False, sway_deg=sway)

    def setUp(self):
        self.app = Mock()
        self.app.board.return_value = {'wifi': {}}
        self.app.live.snapshot.return_value = {'state': 'off'}
        self.app.wifi.start.return_value = {'job': 1}

    def send(self, port, path, method='GET', *, signed=False, wired=True, host=None, origin=None):
        ip = '192.168.7.1' if wired else '192.168.1.9'
        self.app.accounts.valid.return_value = signed
        server = NS(secure=True, usb_link=wired, usb_setup=wired and port == 443,
                    server_address=(ip, port), server_port=port, app=self.app)
        return request(self.handler, server, method, path,
                       host or (ip if port == 443 else f'{ip}:{port}'), origin)

    def test_public_usb_setup_excludes_live_state_and_does_not_open_wifi_access(self):
        data = json.loads(self.send(443, '/api/status').read())['data']
        self.assertNotIn('live', data)
        self.app.live.snapshot.assert_not_called()
        self.assertEqual(self.send(443, '/api/wifi/scan', 'POST').status, 202)
        self.assertEqual(self.send(443, '/api/wifi/scan', 'POST', wired=False).status, 401)
        self.app.wifi.start.assert_called_once_with('scan', {})
        self.assertEqual(self.send(443, '/api/status', wired=False).status, 401)
        self.assertEqual(self.send(443, '/api/live', signed=True).status, 200)

    def test_unauthenticated_control_calibration_and_voice_are_blocked(self):
        for port, target in ((9527, 'control'), (8766, 'calibration')):
            response = self.send(port, '/')
            self.assertEqual(response.status, 302)
            self.assertEqual(response.getheader('Location'), f'https://192.168.7.1/login?target={target}')
        for port, path in ((443, '/api/live'), (9527, '/api/live'), (9527, '/api/intercom/open'),
                           (9527, '/api/command'), (8766, '/api/command')):
            with self.subTest(port=port, path=path):
                self.assertEqual(self.send(port, path, 'POST').status, 401)
        self.app.control.assert_not_called()
        self.app.command.assert_not_called()
        self.app.live.request.assert_not_called()
        self.app.audio.open.assert_not_called()

    def test_usb_host_and_origin_are_checked_even_with_a_session(self):
        self.assertEqual(self.send(443, '/api/status', host='easyduck.local', signed=True).status, 403)
        for port in (443, 9527, 8766):
            response = self.send(port, '/api/command', 'POST', signed=True, origin='https://other.invalid')
            self.assertEqual(response.status, 403)
        self.app.control.assert_not_called()
        self.app.command.assert_not_called()


if __name__ == '__main__':
    unittest.main()
