"""PC-hosted route-B planner service (no cloud, no board audio/motion).

Run on the PC:
    python -m deploy.emotion.host_service --port 8780

The K230D reaches it through the operator's existing USB/SSH tunnel.  It
returns one behaviour plan and the matching short pre-response instruction.
It does not read the MOSS key, touch audio devices, or issue motor commands.
"""
from __future__ import annotations

import argparse
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import perception
from .semantic import SemanticPlanner
from .state import EmotionState


class PlannerService:
    def __init__(self, planner=None, fallback=None):
        self.planner = planner or SemanticPlanner()
        self.fallback = fallback or perception.analyze
        self.started = time.time()
        self.states = {}
        self.requests = {}
        self.history = {}

    def plan(self, text, prior=None, user_id='default', commit=True):
        if not isinstance(text, str) or not text.strip() or len(text) > 1000:
            raise ValueError('invalid text')
        if prior is not None and not isinstance(prior, dict):
            raise ValueError('invalid prior')
        if not isinstance(user_id, str) or not 0 < len(user_id) <= 128:
            raise ValueError('invalid user')
        if not isinstance(commit, bool):
            raise ValueError('invalid commit')
        state = self.states.get(user_id)
        if state is None:
            state = self.states[user_id] = EmotionState()
        state.decay()
        effective_prior = prior if prior is not None else state.prior()
        source = 'semantic'
        try:
            p = self.planner.analyze(text, effective_prior)
        except Exception:
            source = 'fallback'
            p = self.fallback(text, effective_prior)
        if commit:
            state.apply_plan(p.as_dict())
            self.requests[user_id] = self.requests.get(user_id, 0) + 1
            history = self.history.setdefault(user_id, [])
            history.append({
                'at': time.time(), 'text': text[:300],
                'emotion': p.emotion.name, 'gesture': p.gesture.type,
                'intent': p.intent, 'cause': p.cause, 'source': source,
            })
            del history[:-20]
        return {
            'plan': p.as_dict(),
            'instruction': perception.plan_instruction(p),
            'hint': perception.speech_hint(p),
            'source': source,
            'state': state.snapshot(),
            'plan_requests': self.requests.get(user_id, 0),
        }


def handler_for(service):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _json(self, status, obj):
            body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == '/health':
                self._json(200, {'ok': True, 'service': 'easyduck-emotion-host',
                                 'uptime_s': round(time.time() - service.started, 1)})
                return
            if url.path == '/v1/state':
                user_id = parse_qs(url.query).get('user_id', ['default'])[0]
                state = service.states.get(user_id)
                self._json(200, {'ok': True, 'user_id': user_id,
                                 'state': state.snapshot() if state else EmotionState().snapshot(),
                                 'plan_requests': service.requests.get(user_id, 0),
                                 'history': service.history.get(user_id, [])})
                return
            self.send_error(404)

        def do_POST(self):
            if self.path != '/v1/plan':
                self.send_error(404)
                return
            lengths = self.headers.get_all('Content-Length', [])
            if len(lengths) != 1 or not lengths[0].isdigit() or not 0 < int(lengths[0]) < 16384:
                self._json(400, {'error': 'invalid size'})
                return
            try:
                data = json.loads(self.rfile.read(int(lengths[0])).decode('utf-8'))
                if not isinstance(data, dict):
                    raise ValueError('object required')
                result = service.plan(data.get('text'), data.get('prior'),
                                      data.get('user_id', 'default'), data.get('commit', True))
            except (ValueError, TypeError, UnicodeError, KeyError):
                self._json(400, {'error': 'invalid request'})
                return
            except Exception:
                self._json(503, {'error': 'planner unavailable'})
                return
            self._json(200, result)

    return Handler


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--port', type=int, default=8780)
    args = ap.parse_args()
    service = PlannerService()
    server = ThreadingHTTPServer((args.host, args.port), handler_for(service))
    server.daemon_threads = True
    print(f'emotion host planner: http://{args.host}:{args.port}', flush=True)
    server.serve_forever()


if __name__ == '__main__':
    main()
