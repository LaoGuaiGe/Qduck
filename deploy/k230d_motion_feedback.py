"""Passive joint feedback for prescribed EasyDuck speech gestures."""
from collections import deque
from concurrent.futures import Future
import math


def _quiet_center(rows):
    if (len(rows) >= 3 and rows[-1][0] - rows[0][0] >= .15
            and all(max(a)-min(a) <= 1. for a in zip(*(r[1:] for r in rows)))):
        return tuple(sum(a)/len(a) for a in zip(*(r[1:] for r in rows)))


class _RollReference:
    """A measured, quiet roll before this call's current listening lean."""
    def __init__(self):
        self.still = deque(maxlen=4)
        self.reset()

    def reset(self):
        self.still.clear()
        self.last = self.center = self.lean = None
        self.next_ms = 0

    def forwarded(self, sample):
        now = sample['at_ms']
        if sample['listening']:
            if self.lean is None or not 0 <= now - self.lean <= 300:
                rows = self.still
                self.center = _quiet_center(rows)
                rows.clear()
            self.lean = now
        elif sample['mouth'] or 'sway_deg' in sample:
            self.reset()
            self.next_ms = now + 360

    def observe(self, view, now):
        s = view['state']
        row = (s['t'], *(math.degrees(a) for a in s['joints'][5:9]))
        if (len(row) != 5 or not all(map(math.isfinite, row)) or not 0 <= view['state_age_s'] < .30
                or view['connection_error'] or not s['enabled'] or s['policy'] != 'xgo_walk'
                or s['safety']['fallen'] or s['safety']['limp'] or s['head'] != [0]*4
                or s['move']['requested'] != [0]*3 or s['move']['applied'] != [0]*3
                or (self.last is not None and not 0 <= row[0] - self.last <= .32)):
            self.reset()
            return
        fresh = self.last != row[0]
        self.last = row[0]
        if self.lean is None or now - self.lean >= 1100:
            if fresh:
                self.still.append(row)
        elif self.center:
            # Same quiet neck, pitch and yaw. Require the measured roll to
            # agree with the negative 5.4 degree lean, never infer it from a hint.
            if any(abs(a-b)>2 for a,b in zip(row[1:4], self.center[:3])):
                self.center = None
            # The last sample stays fresh for 80ms. Rust holds 420ms then
            # starts a 360ms return. Require measured lean during that window.
            elif 0 <= now - self.lean <= 80 + 420 + 360 and 3 <= self.center[-1]-row[-1] <= 8:
                return self.center[-1]


class _SwayReference:
    """Keep the existing observer's last quiet measurements across speech."""
    # Policy input envelopes, not a source of measured joint angles.
    AXES = {'nod': (0, 6.75), 'shake': (1, 11.25)}

    def __init__(self):
        self.hints = deque(maxlen=20)
        self.reset()

    def reset(self):
        self.center = self.last = None
        self.hints.clear()

    def forwarded(self, sample, quiet):
        if sample['listening']:
            self.reset()
            return
        now = sample['at_ms']
        if self.last is not None and not 0 <= now - self.last <= 320:
            self.reset()
        if not sample['mouth'] and 'sway_deg' not in sample:
            return
        if quiet:
            self.reset()
            self.center = _quiet_center(quiet)
            self.stamp, self.since = quiet[-1][0], now
        self.last = now
        if 'sway_deg' in sample and (not self.hints or now > self.hints[-1][0]):
            self.hints.append((now, sample['sway_deg']))

    def bind(self, receipt, now):
        axis, limit = self.AXES[receipt.pose]
        recent = [(at, v[axis]) for at, v in self.hints if 0 <= now - at <= 260
                  and 1. <= abs(v[axis]) <= limit]
        if not recent:
            return
        # Even a centred start can exceed the old threshold on speech alone.
        # Demand a distinct peak outside the speech envelope in either case.
        receipt.sway_limit = limit
        if not self.center:
            return
        home = self.center[1 + axis]
        offset = receipt.origin - home
        # State stamps and gateway times have different epochs. Only compare
        # elapsed intervals and reject stale or discontinuous measurements.
        span = receipt.first - self.stamp
        if not 0 <= span <= 5. or abs(span * 1000 - (now - self.since)) > 320:
            return
        receipt.sway_peak = home + limit + 1.
        if not 2. <= abs(offset) <= limit + 1.:
            return
        aligned = [at for at, hint in recent if hint * offset > 0 and abs(hint - offset) <= 2.5]
        if aligned and now - aligned[-1] <= 160 and aligned[-1] - aligned[0] >= 40:
            receipt.sway_home = home


class GestureReceipt(Future):
    """The Future acknowledges a policy start. Only measured travel can confirm a gesture."""
    # Feedback joint, initial sign, minimum travel (degrees), earliest return (s).
    AXES = {'nod': (6, 1, 6, .84), 'shake': (7, 1, 8, 1.90),
            'look_left': (7, 1, 10, 1.80), 'look_right': (7, -1, 10, 1.80),
            'tilt_left': (8, -1, 8, 2.00), 'tilt_right': (8, 1, 8, 2.10)}

    def __init__(self, pose):
        super().__init__()
        self.pose = pose
        self.outcome = None
        self.start_detail = 'not_submitted'
        self.start_state = None
        self.first = self.last = None
        self.phase = self.home = 0
        self.roll_home = None
        self.sway_home = self.sway_peak = self.sway_limit = None
        self.peak = -math.inf

    def observe(self, view):
        if self.outcome is not None:
            return
        try:
            state, age = view['state'], view['state_age_s']
            axis, sign, travel, earliest = self.AXES[self.pose]
            stamp, angle = state['t'], math.degrees(state['joints'][axis])
            if (not 0 <= age < .30 or view['connection_error'] or not math.isfinite(angle)
                    or not math.isfinite(stamp) or (self.last is not None and
                    not 0 <= stamp - self.last <= .32)):
                self.outcome = 'unknown'
                return
            if (not state['enabled'] or state['policy'] != 'xgo_walk'
                    or state['safety']['fallen'] or state['safety']['limp']
                    or any(state['head']) or any(state['move']['requested'])
                    or ((self.roll_home is not None or self.pose in _SwayReference.AXES)
                        and any(state['move']['applied']))):
                self.outcome = 'interrupted'
                return
        except (KeyError, IndexError, TypeError, ValueError, OverflowError):
            self.outcome = 'unknown'
            return
        if self.last == stamp:
            return
        self.last = stamp
        if self.first is None:
            self.first, self.origin = stamp, angle
            self.first_age = age
            return
        elapsed = stamp - self.first
        delta = (angle - self.origin) * sign
        # A shake crosses the centre repeatedly. A single turn does not count.
        home_delta = angle - self.roll_home if self.roll_home is not None else angle - self.origin
        if self.sway_limit is not None:
            elapsed -= self.first_age
            self.peak = max(self.peak, angle)
        if self.sway_home is not None:
            home_delta = angle - self.sway_home
        if (self.phase == 0 and delta >= travel and home_delta * sign >= travel
                and (self.sway_peak is None or angle >= self.sway_peak)):
            self.phase = 1
        if self.pose == 'shake':
            if self.phase == 1 and home_delta <= -travel:
                self.phase = 2
            elif self.phase == 2 and home_delta >= travel:
                self.phase = 3
        complete = self.phase == (3 if self.pose == 'shake' else 1)
        if self.sway_limit is not None and self.sway_peak is None:
            # Without quiet history the onset is not a measured centre.
            # Keep the original origin and additionally check both return
            # readings against the observed peak, outside the sway envelope.
            complete = (complete and self.peak - self.origin > self.sway_limit
                        and self.peak - angle >= self.sway_limit + 1.)
        # The listening lean may leave roll several degrees off centre at onset.
        tolerance = 5 if axis == 8 else 3
        self.home = self.home + 1 if complete and abs(home_delta) <= tolerance else 0
        if elapsed >= earliest and self.home >= 2:
            self.outcome = 'verified'
