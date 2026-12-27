"""Offline authorization checks for the K230D persona editor and optional V2 service."""
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from deploy.k230d_tests import test_k230d_usb as usb


class PersonaWebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ):
            os.environ.pop('EASYDUCK_EMOTION_URL', None)
            usb.UsbAccessTests.setUpClass()
            cls.handler = usb.UsbAccessTests.handler

    def setUp(self):
        self.app = Mock()
        self.app.live.persona_snapshot.return_value = {'ok': True, 'persona': {'name': 'Test'}}
        self.app.live.save_persona.return_value = {'ok': True, 'saved': True}
        self.app.live.reset_persona.return_value = {'ok': True, 'reset': True}
        http = patch('urllib.request.urlopen')
        connect = patch('socket.socket.connect')
        self.http = http.start()
        self.addCleanup(http.stop)
        self.connect = connect.start()
        self.addCleanup(connect.stop)

    def tearDown(self):
        self.http.assert_not_called()
        self.connect.assert_not_called()

    def send(self, port, path, method='GET', *, signed=True, secure=True):
        self.app.accounts.valid.return_value = signed
        ip = '192.168.7.1' if secure else '127.0.0.1'
        server = SimpleNamespace(secure=secure, usb_link=secure, usb_setup=secure and port == 443,
                                 server_address=(ip, port), server_port=port, app=self.app)
        host = ip if port in (443, 80) else f'{ip}:{port}'
        origin = ('https://' if secure else 'http://') + host
        return usb.request(self.handler, server, method, path, host, origin)

    def test_persona_and_v2_require_authenticated_https(self):
        for secure, signed, ports in ((True, False, (443, 9527)), (False, True, (80, 9527))):
            for port in ports:
                for method, path in (('GET', '/api/persona'), ('POST', '/api/persona'),
                                     ('POST', '/api/persona/reset'), ('GET', '/api/emotion')):
                    with self.subTest(secure=secure, port=port, method=method, path=path):
                        result = self.send(port, path, method, signed=signed, secure=secure)
                        self.assertEqual(result.status, 401)
        self.assertEqual(self.app.live.mock_calls, [])

    def test_signed_in_user_can_read_edit_and_restore(self):
        for port in (443, 9527):
            with self.subTest(port=port):
                live = self.app.live
                live.reset_mock()
                for method, path, action in (
                    ('GET', '/api/persona', live.persona_snapshot),
                    ('POST', '/api/persona', live.save_persona),
                    ('POST', '/api/persona/reset', live.reset_persona),
                ):
                    result = self.send(port, path, method)
                    self.assertEqual(result.status, 200)
                    self.assertEqual(json.loads(result.read()), action.return_value)
                live.persona_snapshot.assert_called_once_with()
                live.save_persona.assert_called_once_with({})
                live.reset_persona.assert_called_once_with()
                live.request.assert_not_called()

    def test_v2_is_disabled_without_a_host(self):
        for port in (443, 9527):
            result = self.send(port, '/api/emotion')
            self.assertEqual(result.status, 200)
            self.assertEqual(json.loads(result.read()), {'ok': False, 'error': 'disabled'})

    def test_usb_editor_is_only_in_signed_in_pages(self):
        for signed in (False, True):
            page = self.send(443, '/', signed=signed)
            self.assertEqual(page.status, 200)
            html = page.read()
            self.assertEqual(b'/emotion-editor.js' in html, signed)
            self.assertNotIn(b'data-emotion="1"', html)


if __name__ == '__main__':
    unittest.main()
