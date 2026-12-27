
import errno
import io
import ssl
import threading
import unittest
from email.message import Message
from types import SimpleNamespace

from server import make_handler

class ResponseWriter:
    def __init__(self, error=None, fail_on=1):
        self.error, self.fail_on, self.writes = error, fail_on, []

    def write(self, data):
        self.writes.append(data)
        if self.error is not None and len(self.writes) >= self.fail_on:
            raise self.error
        return len(data)

class ReplyDisconnectTests(unittest.TestCase):
    def handler(self, writer, request_error=None):
        calls = []
        def request(*args):
            calls.append(args)
            if request_error is not None:
                raise request_error
            return {'accepted': True}

        gateway = SimpleNamespace(timely=True, lock=threading.Lock(),
                                  last_error='existing diagnostic', request=request)
        handler_class = make_handler(gateway)
        handler = handler_class.__new__(handler_class)
        handler.command, handler.path = 'POST', '/api/command'
        handler.request_version = 'HTTP/1.1'
        handler.headers = Message()
        handler.headers['Content-Type'] = 'application/json'
        handler.headers['Content-Length'] = '2'
        handler.headers['X-Control-Sequence'] = '1'
        handler.rfile, handler.wfile = io.BytesIO(b'{}'), writer
        handler.close_connection = False
        handler.connection = SimpleNamespace(settimeout=lambda timeout: None)
        handler.log_request = lambda *args: None
        return handler, gateway, calls

    def test_client_disconnect_during_headers_or_body_preserves_gateway_state(self):
        errors = (
            BrokenPipeError(errno.EPIPE, 'Broken pipe'),
            ConnectionResetError(errno.ECONNRESET, 'Connection reset'),
            ssl.SSLEOFError(ssl.SSL_ERROR_EOF, 'EOF on TLS connection'),
        )
        for error in errors:
            for fail_on in (1, 2):
                with self.subTest(error=type(error).__name__, fail_on=fail_on):
                    writer = ResponseWriter(error, fail_on)
                    handler, gateway, calls = self.handler(writer)
                    handler.do_POST()
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(gateway.last_error, 'existing diagnostic')
                    self.assertEqual(len(writer.writes), fail_on)
                    self.assertTrue(handler.close_connection)
                    self.assertIn(b'200 OK', writer.writes[0])

    def test_gateway_broken_pipe_is_still_reported_as_a_request_failure(self):
        error = BrokenPipeError(errno.EPIPE, 'robot IPC pipe failed')
        writer = ResponseWriter()
        handler, gateway, calls = self.handler(writer, error)
        handler.do_POST()
        self.assertEqual(len(calls), 1)
        self.assertIn('robot IPC pipe failed', gateway.last_error)
        self.assertIn(b'500', writer.writes[0])

if __name__ == '__main__':
    unittest.main()

