"""Client used by the K230D live session to ask the PC host for one plan."""
from __future__ import annotations

import json
import time
import urllib.request


class PlannerError(Exception):
    """The host planner is unavailable or returned an invalid plan."""


class PlannerClient:
    def __init__(self, base_url, timeout=0.6):
        self.base_url = str(base_url).rstrip('/')
        self.timeout = float(timeout)

    def plan(self, text, prior=None, commit=True):
        body = json.dumps({'text': text, 'prior': prior or None,
                           'commit': bool(commit)}, ensure_ascii=False).encode('utf-8')
        req = urllib.request.Request(
            self.base_url + '/v1/plan', data=body, method='POST',
            headers={'Content-Type': 'application/json; charset=utf-8'})
        started = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as response:
                data = json.loads(response.read().decode('utf-8'))
        except Exception as exc:
            raise PlannerError('planner unavailable') from exc
        if not isinstance(data, dict) or not isinstance(data.get('plan'), dict):
            raise PlannerError('invalid planner response')
        data['elapsed_ms'] = round((time.monotonic() - started) * 1000)
        return data
