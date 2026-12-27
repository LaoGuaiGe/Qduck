"""Share the setup session with the local controller. Never proxy credentials."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ssl
import threading
from urllib.parse import urlsplit


def entry(app, https_port):
    class Entry(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            path = urlsplit(self.path)
            if path.path == '/api/session-check':
                valid = self.client_address[0] == '127.0.0.1' and app.session(self.headers.get('Cookie', ''))
                data = b'{"ok":true}' if valid else b'{"ok":false}'
                self.send_response(200 if valid else 401)
                self.send_header('Content-Type', 'application/json')
            else:
                host = self.connection.getsockname()[0]
                if self.headers.get('Host','').lower().split(':')[0] == 'easyduck.local':
                    host = 'easyduck.local'
                port = '' if https_port == 443 else ':' + str(https_port)
                target = path.path if path.path in ('/login','/navigate') else '/'
                if path.query and target != '/':
                    target += '?' + path.query
                self.send_response(302)
                self.send_header('Location', 'https://' + host + port + target)
                data = b''
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
    return Entry


def serve(app, handler, host, port, pem, tls_port=443):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(pem)

    class Secure(ThreadingHTTPServer):
        def finish_request(self, sock, address):
            sock.settimeout(10)
            try:
                with context.wrap_socket(sock, server_side=True) as connection:
                    super().finish_request(connection, address)
            except (ssl.SSLError, TimeoutError, ConnectionError):
                pass

    secure = Secure((host, tls_port), handler)
    try:
        plain = ThreadingHTTPServer((host, port), entry(app, secure.server_port))
    except Exception:
        secure.server_close()
        raise
    threading.Thread(target=secure.serve_forever, daemon=True).start()
    return plain, secure
