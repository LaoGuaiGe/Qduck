"""K230D runtime state and ownership adapters for the passive recorder."""
from web import server as remote
from deploy.k230d_guard_core import (
    Recorder, POLICIES, REASONS, STAGES, MESSAGES, age, choice, fault, number,
    parse_warning, resources,
)


def reason(exc):
    if isinstance(exc, remote.ApiError) or isinstance(exc.__cause__, remote.ApiError):
        return 'rpc_error'
    return MESSAGES.get(str(exc), 'unknown')


guard = Recorder()


class Snapshot(remote.Snapshot):
    def __init__(self,sid):
        super().__init__()
        self.sid = sid
        self.prev = self.overrun = self.pose = None

    def update(self,state):
        super().update(state)
        try:
            limits = (state.get('move') or {}).get('limited_by') or ()
            detail = next((f for v in limits if (f := fault(v))),None)
            safety = state.get('safety') or {}
            current = (choice(state.get('policy'),POLICIES),bool(state.get('enabled')),
                       bool(safety.get('fallen')),bool(safety.get('limp')),detail)
            prior = self.prev
            if current != prior:
                self.prev = current
                if detail and (not prior or detail != prior[4]):
                    guard.emit(self.sid,'limit',**detail)
                event = 'state_off' if prior and prior[1] and not current[1] else 'state'
                guard.emit(self.sid,event,policy=current[0],enabled=current[1],fallen=current[2],
                           limp=current[3],t=number(state.get('t')),
                           code=detail['code'] if detail else 'unknown')
            value = self.health.get('k230d_last_overrun')
            if value and value.get('at_us') != self.overrun:
                self.overrun = value.get('at_us')
                guard.emit(self.sid,'overrun', stage=choice(value.get('stage'),STAGES),
                           **{k:number(value.get(k)) for k in
                              ('at_us','elapsed_us','read_us','skipped','consecutive')})
            value = self.health.get('k230d_last_pose')
            if isinstance(value, dict):
                stamp = value.get('at_us')
                if type(stamp) is int and 0 <= stamp < 10**15 and (self.pose is None or stamp > self.pose):
                    self.pose = stamp
                    guard.emit(self.sid,'pose_tick',at_us=stamp,
                               stage=choice(value.get('stage'),('output','gain','transmit','error','other')),
                               **{k:number(value.get(k)) for k in
                                  ('read_us','enter_us','request_us','output_us','elapsed_us',
                                   'cpu_us','majflt','nvcsw','nivcsw')})
        except Exception:
            guard.errors += 1


class Gateway(remote.Gateway):
    def update_control(self,value):
        last = self.control
        result = super().update_control(value)
        try:
            if (last.get('generation') != self.generation or
                    last.get('owner') != value.get('owner') or
                    last.get('ready') != value.get('ready') or
                    last.get('web_connected') != value.get('web_connected')):
                guard.emit(self.snapshot.sid,'control',generation=number(self.generation),
                           owner=choice(value.get('owner'),('web','pad','none','gamepad')),
                           ready=bool(value.get('ready')),connected=bool(value.get('web_connected')),
                           why=choice(value.get('reason'),REASONS))
        except Exception:
            guard.errors += 1
        return result

    def expire(self):
        before = self.session
        stamp = self.session_at
        super().expire()
        if before and not self.session and self.session_at==stamp:
            guard.emit(self.snapshot.sid,'lease_loss',age_ms=age(self.clock(),stamp))
