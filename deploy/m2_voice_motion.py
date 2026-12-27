"""Connect speech hints to the existing M2 web owner's robotd connection."""

from collections import deque
import math
import threading
import time

from deploy.k230d_motion_feedback import GestureReceipt, _RollReference, _SwayReference
from deploy.k230d_trace import trace


class VoiceMotion:
    def __init__(self, gateway, diagnostic):
        self.gateway = gateway
        self.diagnostic = diagnostic
        self.client = None
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self.latest = None
        self.pending = self.watching = None
        self.cancel = deque(maxlen=8)
        self.roll = _RollReference()
        self.sway = _SwayReference()
        self.last_trace = 0
        self.thread = threading.Thread(target=self.run, name='voice-motion', daemon=True)

    def bind(self, client):
        with self.lock:
            self.client = client
            self.latest = None
            if self.pending or self.watching:
                for receipt in (self.pending, self.watching):
                    if receipt:
                        receipt.outcome = 'interrupted'
                        receipt.cancel()
                        self.cancel.append(receipt.gid)
                self.pending = self.watching = None
        self.wake.set()

    @property
    def started(self):
        return self.client is not None and self.ready() is not None

    def ready(self):
        g = self.gateway
        if (not self.client or self.client != g.owner or self.client != g.session
                or g.mode != 'policy' or (g.clock() - g.session_at) > .45
                or not g.control.get('ready') or g.control.get('owner') != 'web'
                or any(g.command) or any(g.head) or g.mouth or g.vocal):
            return None
        view = g.snapshot.view()
        state = view['state']
        age = view.get('state_age_s')
        safety = state.get('safety') or {}
        move = state.get('move') or {}
        gravity = safety.get('gravity') or []
        if (view.get('connection_error') or age is None or not 0 <= age < .30
                or state.get('policy') != 'xgo_walk' or not state.get('enabled')
                or view.get('health', {}).get('imu', {}).get('ready') is not True
                or safety.get('fallen') or safety.get('limp') or len(gravity) != 3
                or not gravity[2] < -.99 or state.get('head') != [0] * 4
                or move.get('requested') != [0] * 3 or move.get('applied') != [0] * 3
                or move.get('limited_by')):
            return None
        return view

    def status(self):
        view = self.gateway.snapshot.view()
        state, age = view['state'], view.get('state_age_s')
        if view.get('connection_error') or age is None or not 0 <= age < .35:
            return 'stale', None, None
        loop = state.get('loop') or {}
        mode = 'xgo_walk_idle' if self.ready() is not None else state.get('policy', 'inactive')
        return mode, loop.get('hz'), loop.get('missed')

    def speech(self, mouth, listening=False, sway_deg=None):
        if not self.client or not isinstance(mouth, (int, float)) or not math.isfinite(mouth):
            return
        sample = {'at_ms': time.monotonic_ns() // 1_000_000,
                  'mouth': min(.6, max(0., mouth)), 'listening': bool(listening)}
        if sway_deg is not None and not listening:
            sample['sway_deg'] = sway_deg
        with self.lock:
            self.latest = sample
        self.wake.set()

    def gesture(self, identifier, pose=None):
        with self.lock:
            if pose is None:
                for receipt in (self.pending, self.watching):
                    if receipt and receipt.gid == identifier:
                        receipt.outcome = 'interrupted'
                        receipt.cancel()
                self.cancel.append(identifier)
                receipt = None
            elif pose not in GestureReceipt.AXES or self.pending or self.ready() is None:
                return None
            else:
                receipt = GestureReceipt(pose)
                receipt.gid, receipt.sent = identifier, False
                self.pending = receipt
        self.wake.set()
        return receipt

    def start(self):
        self.thread.start()

    def close(self):
        self.bind(None)
        self.stopping.set()
        self.wake.set()
        self.thread.join(.3)

    def run(self):
        while not self.stopping.is_set():
            self.wake.wait(.02)
            self.wake.clear()
            try:
                self.tick()
            except (TypeError, OSError, ValueError, KeyError):
                self.diagnostic(0, 'voice_motion_error')
        self.tick()

    def tick(self):
        with self.lock:
            sample, self.latest = self.latest, None
            receipt, watching = self.pending, self.watching
            cancels = tuple(self.cancel)
            self.cancel.clear()
        g = self.gateway
        # Never queue behind incoming manual requests. robotd also rechecks
        # its existing Web lease on the current connection before accepting.
        if not g.lock.acquire(blocking=False):
            with self.lock:
                if self.latest is None:
                    self.latest = sample
                self.cancel.extend(cancels)
            return
        try:
            self.forward(g, sample, receipt, watching, cancels)
        finally:
            g.lock.release()

    def forward(self, g, sample, receipt, watching, cancels):
        view = self.ready()
        now = time.monotonic_ns() // 1_000_000
        for identifier in cancels:
            g.rpc.hint('robot.xgo.gesture', {'action': 'cancel', 'id': identifier})
            trace.emit('gesture_cancel', gid=identifier)
        if not view or cancels:
            self.roll.reset()
            self.sway.reset()
        if sample and view and 0 <= now - sample['at_ms'] < 80:
            if g.rpc.hint('robot.xgo.speech', sample):
                self.sway.forwarded(sample, self.roll.still)
                self.roll.forwarded(sample)
                if now - self.last_trace >= 80:
                    trace.emit('forwarded', **sample)
                    self.last_trace = now
        if watching is not None:
            if view and not cancels:
                watching.observe(view)
            else:
                watching.outcome = 'interrupted'
                g.rpc.hint('robot.xgo.gesture', {'action': 'cancel', 'id': watching.gid})
            if watching.outcome or now >= watching.until:
                trace.emit('gesture_result', gid=watching.gid, pose=watching.pose,
                           status=watching.outcome or 'unknown')
                self.diagnostic(0, 'voice_gesture_result', verified=watching.outcome == 'verified')
                with self.lock:
                    if watching is self.watching:
                        self.watching = None
        if receipt is None:
            if view and now >= self.roll.next_ms:
                self.roll.observe(view, now)
                self.roll.next_ms = now + 100
            return
        self.start_or_poll(g, view, receipt, now)

    def start_or_poll(self, g, view, receipt, now):
        with self.lock:
            if receipt is not self.pending:
                return
        identifier = receipt.gid
        stamp = identifier // 1_000_000
        accepted = False
        if view and not receipt.cancelled() and 0 <= now - stamp < 160:
            if not receipt.sent:
                receipt.observe(view)
                if receipt.outcome is None:
                    if receipt.pose in ('tilt_left', 'tilt_right'):
                        receipt.roll_home = self.roll.observe(view, stamp)
                    elif receipt.pose in _SwayReference.AXES:
                        self.sway.bind(receipt, stamp)
                    self.roll.reset()
                    self.sway.reset()
                    response = g.rpc.hint('robot.xgo.gesture', {
                        'action': 'start', 'id': identifier, 'at_ms': stamp, 'pose': receipt.pose})
                    receipt.sent = bool(response and response.get('accepted'))
                    if receipt.sent:
                        trace.emit('gesture_admitted', gid=identifier, pose=receipt.pose)
                        return
            else:
                result = g.rpc.hint('robot.xgo.gesture', {'action': 'poll', 'id': identifier})
                if not result or not result.get('started'):
                    return
                accepted = True
        if receipt.sent and not accepted:
            g.rpc.hint('robot.xgo.gesture', {'action': 'cancel', 'id': identifier})
        with self.lock:
            if receipt is not self.pending:
                return
            self.pending = None
            if receipt.cancelled():
                return
            receipt.start_detail = 'policy_started' if accepted else 'control_gate_closed'
            if accepted:
                receipt.until = now + 3500
                self.watching = receipt
            receipt.set_result(accepted)
        trace.emit('gesture_policy', gid=identifier, pose=receipt.pose, started=accepted)
