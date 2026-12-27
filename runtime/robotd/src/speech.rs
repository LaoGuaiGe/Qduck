//! Playback mouth hints and bounded gestures at the policy input.
use crate::xgo::{Frame, Network};
use duck_control::{DEFAULT_POSITION, Sensors};

const SPEECH_MOUTH_GAIN: f64 = 1.25;
pub const REQUEST_MS: u64 = 180;

#[derive(Clone, Copy, Debug, Default, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Speech {
    pub at_ms: u64,
    pub mouth: f64,
    #[serde(default)]
    pub listening: bool,
    // Local playback analysis only. These are bounded policy hints in degrees,
    // never servo targets. Legacy mouth-only messages imply no speech sway.
    #[serde(default)]
    pub sway_deg: Option<[f64; 3]>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Gesture {
    Nod,
    TiltLeft,
    TiltRight,
    Shake,
    LookLeft,
    LookRight,
}

#[derive(Clone, Copy, Debug, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct GestureRequest {
    pub id: u64,
    pub at_ms: u64,
    pub pose: Option<Gesture>,
}

impl GestureRequest {
    pub fn fresh(self, now: u64) -> bool {
        self.id != 0 && self.at_ms != 0
            && now.checked_sub(self.at_ms).is_some_and(|age| age < REQUEST_MS)
    }
}

// Same Linux monotonic clock as the web adapter.
pub fn clock_ms() -> u64 {
    let mut ts = libc::timespec { tv_sec: 0, tv_nsec: 0 };
    // SAFETY: ts is writable for the duration of the call.
    if unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, &mut ts) } != 0 {
        return 0;
    }
    ts.tv_sec as u64 * 1000 + ts.tv_nsec as u64 / 1_000_000
}

impl Speech {
    pub fn valid(&self) -> bool {
        self.at_ms > 0 && (0.0..=0.6).contains(&self.mouth)
            && self.sway_deg.is_none_or(|v| v.iter().zip(SWAY_LIMITS)
                .all(|(x, limit)| x.is_finite() && x.abs() <= limit))
    }

    fn mouth_at(self, now: u64) -> f64 {
        if self.valid() && now.checked_sub(self.at_ms).is_some_and(|age| age < 80) {
            self.mouth * SPEECH_MOUTH_GAIN
        } else {
            0.0
        }
    }
}

// Inputs in degrees and milliseconds. Each segment starts and ends at zero speed.
// Left/right follow the same command axes as the existing manual controls.
// The intermediate pitch knot limits neck motion during the return.
const NOD: &[(u64, f64)] =
    &[(200, 16.3), (240, 16.3), (440, 3.5), (620, -1.0), (780, -5.2), (940, 0.0)];
const TILT_LEFT: &[(u64, f64)] =
    &[(380, -18.7), (740, -17.6), (1460, -17.6), (1960, 2.0), (2200, 0.0)];
const TILT_RIGHT: &[(u64, f64)] =
    &[(800, 22.5), (1050, 21.4), (1460, 21.4), (2080, -0.35), (2300, 0.0)];
const LOOK_LEFT: &[(u64, f64)] =
    &[(320, 25.0), (700, 24.0), (1240, 24.0), (1760, -2.7), (1980, 0.0)];
const LOOK_RIGHT: &[(u64, f64)] =
    &[(320, -28.0), (700, -27.0), (1240, -27.0), (1760, 3.0), (1980, 0.0)];
const SHAKE: &[(u64, f64)] =
    &[(300, 22.4), (780, -24.5), (1200, 18.0), (1560, -13.0), (1880, 3.0), (2080, 0.0)];

// The final two segments compensate and settle, except for the original nod.
fn return_knot(points: &[(u64, f64)], nod: bool) -> (u64, f64) {
    points[if nod { 1 } else { points.len() - 3 }]
}

impl Gesture {
    fn trajectory(self) -> (usize, &'static [(u64, f64)]) {
        match self {
            Self::Nod => (1, NOD),
            Self::TiltLeft => (3, TILT_LEFT),
            Self::TiltRight => (3, TILT_RIGHT),
            Self::Shake => (2, SHAKE),
            Self::LookLeft => (2, LOOK_LEFT),
            Self::LookRight => (2, LOOK_RIGHT),
        }
    }
}

fn curve(ms: u64, mut from: f64, points: &[(u64, f64)]) -> Option<f64> {
    let mut start = 0;
    for &(end, to) in points {
        if ms < end {
            let t = (ms - start) as f64 / (end - start) as f64;
            let ease = 0.5 - 0.5 * (std::f64::consts::PI * t).cos();
            return Some(from + (to - from) * ease);
        }
        from = to;
        start = end;
    }
    None
}

#[derive(Clone, Copy)]
struct Running {
    id: u64,
    pose: Gesture,
    initial: f64,
    hold_ms: u64,
    from_lean: bool,
    started: u64,
    release: Option<(u64, f64)>,
}

// Same envelopes as the original speech sway. No audio analysis, blocking
// work, file I/O or per-sample heap allocation in this control tick.
const SWAY_LIMITS: [f64; 3] = [6.75, 11.25, 3.375];

#[derive(Default)]
struct Sway {
    start: Option<u64>,
    last_at: Option<u64>,
    degrees: [f64; 3],
    settling_until: u64,
}

impl Sway {
    fn active(&self, now: u64) -> bool {
        self.degrees != [0.0; 3] || now < self.settling_until
    }

    fn step(&mut self, sample: Speech, now: u64) -> [f64; 3] {
        let fresh = sample.valid() && !sample.listening
            && now.checked_sub(sample.at_ms).is_some_and(|age| age < 80);
        let Some(values) = sample.sway_deg.filter(|_| fresh) else {
            // Release immediately on interrupt, failed analysis or stale input.
            *self = Self { settling_until: self.settling_until, ..Self::default() };
            return [0.; 3];
        };
        if self.last_at.is_some_and(|at| at >= sample.at_ms) {
            return self.degrees;
        }
        if self.last_at.is_some_and(|t| sample.at_ms - t >= 80) {
            self.start = None;
            self.degrees = [0.; 3];
        }
        self.last_at = Some(sample.at_ms);
        if values == [0.; 3] {
            self.degrees = [0.; 3];
            return self.degrees;
        }
        self.start.get_or_insert(now);
        // Limit jumps after gaps. Preserve the live trajectory between updates.
        let step = [2.2, 2.5, 1.25];
        for i in 0..3 {
            self.degrees[i] += (values[i] - self.degrees[i]).clamp(-step[i], step[i]);
            self.degrees[i] = self.degrees[i].clamp(-SWAY_LIMITS[i], SWAY_LIMITS[i]);
        }
        self.settling_until = now + 260;
        self.degrees
    }
}

#[derive(Default)]
struct Attention {
    lean: Option<(u64, u64)>,
    sway: Sway,
    listening: bool,
}

impl Attention {
    fn update(&mut self, frame: &mut Frame, sample: Speech, now: u64, explicit: bool) {
        let fresh = sample.valid() && now.checked_sub(sample.at_ms).is_some_and(|age| age < 80);
        let listening = fresh && sample.listening && !explicit;
        let level = if fresh { sample.mouth } else { 0.0 };
        if listening && !self.listening && self.lean.is_none() {
            self.lean = Some((now, now + 420));
        }
        self.listening = listening;
        if let Some((start, until)) = &mut self.lean {
            if listening && now < *until {
                // Only fresh heartbeats extend a listening pose. Loss of the
                // stream still releases it, even if the conversation never ends.
                *until = now + 420;
            }
            if explicit || level > 0.05 {
                *until = (*until).min(now.max(*start + 320));
            }
            let hold = *until - *start;
            let path = [(320, -5.4), (hold, -5.4), (hold + 360, 2.0), (hold + 560, 0.0)];
            if let Some(angle) = curve(now - *start, 0.0, &path) {
                frame.head[3] = angle.to_radians();
            } else {
                self.lean = None;
            }
        }
        if explicit {
            self.sway = Sway::default();
            return;
        }
        let [pitch, yaw, roll] = self.sway.step(sample, now);
        frame.head[1] = pitch.to_radians();
        frame.head[2] = yaw.to_radians();
        if self.sway.active(now) && let Some(start) = self.sway.start {
            let blend = (now.saturating_sub(start) as f64 / 300.0).min(1.0);
            frame.head[3] = frame.head[3] * (1.0 - blend) + roll.to_radians() * blend;
            if blend >= 1.0 { self.lean = None; }
        }
    }
}

#[derive(Default)]
pub struct Gestures {
    attention: Attention,
    stance: Option<(u64, f64)>,
    running: Option<Running>,
    last_request: u64,
    last_tick: Option<u64>,
    pub emitted: Option<u64>,
}

impl Gestures {
    pub fn cancel(&mut self) {
        self.attention = Attention::default();
        self.stance = None;
        self.running = None;
        self.emitted = None;
    }

    pub fn active(&self) -> bool {
        self.running.is_some() || self.attention.lean.is_some()
            || self.attention.sway.active(self.last_tick.unwrap_or(0))
    }

    pub fn apply(&mut self, frame: &mut Frame, sensors: &Sensors, neck_target: Option<f64>,
                 sample: Speech, request: Option<GestureRequest>, now: u64) {
        self.emitted = None;
        let new_pose = request.and_then(|r| {
            if r.id <= self.last_request { return None; }
            self.last_request = r.id;
            if r.fresh(now) { r.pose.map(|pose| (r.id, pose)) } else { None }
        });
        if self.last_tick.replace(now).is_some_and(|t| now < t || now - t > 60) {
            self.cancel();
        }
        let mouth_free = !frame.zero_action && !frame.reset && !frame.picking
            && !frame.rolling && frame.mouth == 0.0;
        if mouth_free && (frame.network == Network::Walk || frame.user_posture) {
            frame.mouth = sample.mouth_at(now);
        }
        if !mouth_free || frame.network != Network::Walk {
            self.cancel();
            return;
        }

        let g = sensors.imu.gravity;
        let norm = g.iter().map(|v| v*v).sum::<f64>().sqrt();
        let upright = (0.9..=1.1).contains(&norm) && -g[2] / norm > 8f64.to_radians().cos();
        let quiet = sensors.imu.gyro.iter().all(|v| v.abs() < 0.25)
            && (0..5).chain(10..15).all(|j| sensors.velocities[j].abs() < 0.35
                && (sensors.positions[j] - DEFAULT_POSITION[j]).abs() < 0.20);
        let Some(target) = neck_target else {
            self.cancel();
            return;
        };
        let neck = sensors.positions[5];
        let neck_stable = (neck - DEFAULT_POSITION[5]).abs() < 0.20
            && (target - DEFAULT_POSITION[5]).abs() < 0.20
            && (neck - target).abs() < 0.09
            && self.stance.is_none_or(|(_, reference)| (neck - reference).abs() < 0.09);
        if !upright || !quiet || !neck_stable
            || frame.twist != [0.0; 3] || frame.head != [0.0; 4]
        {
            self.cancel();
            return;
        }

        if let Some(running) = self.running.as_mut() {
            self.attention.update(frame, sample, now, true);
            let (axis, points) = running.pose.trajectory();
            let elapsed = now - running.started - running.hold_ms;
            let keep = request.is_some_and(|r| r.id == running.id && r.pose == Some(running.pose));
            // On confirmed audio stop, skip any remaining expressive motion.
            // Keep a return already in progress, or go straight to its compensated return.
            let return_start = return_knot(points, running.pose == Gesture::Nod).0;
            // Stay engaged through a continuing phrase, with a bounded dwell.
            if keep && matches!(running.pose, Gesture::TiltLeft | Gesture::TiltRight
                | Gesture::LookLeft | Gesture::LookRight) && elapsed >= return_start
                && elapsed < return_start + 20 && running.release.is_none()
                && sample.mouth_at(now) > 0.04 && running.hold_ms < 800
            {
                running.hold_ms += 20;
            }
            if !keep && elapsed < return_start && running.release.is_none() {
                let current = curve(elapsed, running.initial, points).unwrap_or_default();
                running.release = Some((now, current));
            }
            let value = if let Some((since, from)) = running.release {
                if running.pose == Gesture::Shake {
                    // Near a reversal the policy still tracks the preceding side.
                    // Use that side for the return bias, not the near-zero input.
                    let phase = since - running.started;
                    let side = if phase > SHAKE[0].0 && from.abs() < 2.3 {
                        curve(phase - 120, 0.0, SHAKE).unwrap_or(from)
                    } else { from };
                    let bias = if side >= 0.0 { -2.7 } else { 3.0 };
                    let settle = bias * (side.abs() / 3.0).min(1.0);
                    curve(now - since, from, &[(440, settle), (660, 0.0)])
                } else {
                    let (start, peak) = return_knot(points, running.pose == Gesture::Nod);
                    curve(start + (now - since), 0.0, points).map(|v| v * from / peak)
                }
            } else {
                curve(elapsed, running.initial, points)
            };
            if let Some(value) = value {
                // Limit neck excursion when nodding out of a listening lean.
                let scale = if running.from_lean && running.pose == Gesture::Nod && value > 0.0 {
                    0.93
                } else { 1.0 };
                frame.head[axis] = (scale * value).to_radians();
                if keep && value != 0.0 { self.emitted = Some(running.id); }
            } else {
                self.cancel();
            }
            return;
        }

        if self.attention.lean.is_none() && !self.attention.sway.active(now)
            && (!(5..9).all(|j| sensors.velocities[j].abs() < 0.2)
            || !(6..9).all(|j| (sensors.positions[j] - DEFAULT_POSITION[j]).abs() < 0.09))
        {
            self.cancel();
            return;
        }
        // Completion and cancellation both reset stance. Count the quiet interval
        // from the next stable sample, independently of the previous trajectory.
        let (since, _) = *self.stance.get_or_insert((now, target));
        if now - since < 1000 { return; }
        let previous_sway = self.attention.sway.degrees;
        self.attention.update(frame, sample, now, new_pose.is_some());
        if let Some((id, pose)) = new_pose {
            // Blend a same-axis transition from its current reference.
            let axis = pose.trajectory().0;
            if previous_sway[axis - 1] != 0.0 {
                frame.head[axis] = previous_sway[axis - 1].to_radians();
            }
            if axis == 3 {
                self.attention.lean = None;
            }
            self.running = Some(Running {
                id, pose, initial: frame.head[axis].to_degrees(), started: now, release: None,
                from_lean: self.attention.lean.is_some(), hold_ms: 0,
            });
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn standing() -> Sensors {
        Sensors { positions: DEFAULT_POSITION, ..Default::default() }
    }

    fn neutral() -> Frame {
        Frame {
            network: Network::Walk, zero_action: false, reset: false, twist: [0.; 3],
            head: [0.; 4], mouth: 0., user_posture: false, picking: false, rolling: false,
        }
    }

    fn tick(state: &mut Gestures, frame: &mut Frame, request: Option<GestureRequest>, ms: u64) {
        // Single-gesture fixtures end the utterance when its motion ends.
        // Continuous speech before and after a gesture is covered separately.
        let speaking = state.running.is_some() || request.is_some_and(|r| r.at_ms == ms);
        state.apply(frame, &standing(), Some(DEFAULT_POSITION[5]),
                    Speech { at_ms: ms, mouth: if speaking { 0.3 } else { 0.0 }, listening: false, sway_deg: None }, request, ms);
    }

    fn ready() -> Gestures {
        let mut state = Gestures::default();
        for ms in (0..1000).step_by(20) {
            let mut frame = neutral();
            tick(&mut state, &mut frame, None, ms);
            assert_eq!(frame.head, [0.; 4]);
            assert!(!state.active());
        }
        state
    }

    #[test]
    fn every_gesture_stays_on_its_single_axis_and_only_starts_once() {
        for pose in [Gesture::Nod, Gesture::TiltLeft, Gesture::TiltRight, Gesture::Shake,
                     Gesture::LookLeft, Gesture::LookRight] {
            let (axis, points) = pose.trajectory();
            let mut state = ready();
            let request = Some(GestureRequest { id: 1, at_ms: 1000, pose: Some(pose) });
            let mut moved = false;
            for ms in (1000..5200).step_by(20) {
                let mut frame = neutral();
                let speaking = state.running.is_some() || ms == 1000;
                tick(&mut state, &mut frame, request, ms);
                assert_eq!(frame.twist, [0.; 3]);
                assert_eq!(frame.network, Network::Walk);
                assert!(!frame.reset && !frame.zero_action);
                assert_eq!(frame.mouth, if speaking { 0.375 } else { 0.0 });
                assert!(frame.head.iter().enumerate().all(|(j, &v)| j == axis || v == 0.));
                if frame.head[axis] != 0. {
                    let hold = match pose {
                        Gesture::Nod | Gesture::Shake => 0,
                        _ => 800, // tick supplies continuous playback.
                    };
                    assert!(ms < 1000 + points.last().unwrap().0 + hold);
                    assert_eq!(state.emitted, Some(1));
                    moved = true;
                }
            }
            assert!(moved && !state.active());
        }
    }

    #[test]
    fn a_new_turn_requires_one_stable_second_after_return() {
        let mut state = ready();
        let mut request = GestureRequest { id: 1, at_ms: 1000, pose: Some(Gesture::Nod) };
        let end = 1000 + NOD.last().unwrap().0;
        for ms in (1000..=end).step_by(20) {
            tick(&mut state, &mut neutral(), Some(request), ms);
        }
        assert!(!state.active());
        request = GestureRequest { id: 2, at_ms: end + 800, pose: Some(Gesture::Shake) };
        for ms in (end + 20..=end + 1100).step_by(20) {
            let hint = (ms >= request.at_ms).then_some(request);
            tick(&mut state, &mut neutral(), hint, ms);
            assert!(!state.active());
        }
        request.id = 3;
        request.at_ms = end + 1120;
        tick(&mut state, &mut neutral(), Some(request), request.at_ms);
        assert!(state.active());
    }

    #[test]
    fn a_late_or_ineligible_hint_never_starts_later() {
        let mut state = ready();
        let stale = Some(GestureRequest { id: 1, at_ms: 800, pose: Some(Gesture::Nod) });
        tick(&mut state, &mut neutral(), stale, 1000);
        assert!(!state.active());
        let fresh = Some(GestureRequest { id: 2, at_ms: 1020, pose: Some(Gesture::Nod) });
        let mut manual = neutral();
        manual.head[0] = 0.1;
        tick(&mut state, &mut manual, fresh, 1020);
        assert_eq!(manual.head, [0.1, 0., 0., 0.]);
        for ms in (1040..2500).step_by(20) {
            let mut frame = neutral();
            tick(&mut state, &mut frame, fresh, ms);
            assert_eq!(frame.head, [0.; 4]);
            assert!(!state.active());
        }
    }

    #[test]
    fn semantic_stop_returns_smoothly_but_manual_input_preempts() {
        let mut state = ready();
        let request = Some(GestureRequest { id: 1, at_ms: 1000, pose: Some(Gesture::Nod) });
        let peak = 1000 + NOD[0].0;
        for ms in (1000..peak).step_by(20) {
            tick(&mut state, &mut neutral(), request, ms);
        }
        let mut frame = neutral();
        tick(&mut state, &mut frame, None, peak);
        assert!((frame.head[1].to_degrees() - NOD[0].1).abs() < 1e-6);
        assert_eq!(state.emitted, None);
        let mut manual = neutral();
        manual.head[2] = -0.2;
        tick(&mut state, &mut manual, None, peak + 20);
        assert_eq!(manual.head, [0., 0., -0.2, 0.]);
        assert!(!state.active());
    }

    #[test]
    fn listening_expires_and_manual_input_has_priority() {
        let mut state = ready();
        // Last fresh tick at 1360, hold 420 ms, then ease back for 560 ms.
        for ms in (1000..=2360).step_by(20) {
            let mut frame = neutral();
            let hint = Speech { at_ms: ms.min(1300), mouth: 0.0, listening: true, sway_deg: None };
            state.apply(&mut frame, &standing(), Some(DEFAULT_POSITION[5]), hint, None, ms);
            assert_eq!(frame.twist, [0.; 3]);
            if ms == 1320 { assert!(frame.head[3] < -0.05); }
            if ms == 2360 { assert_eq!(frame.head, [0.; 4]); }
        }
        for ms in (2380..=2660).step_by(20) {
            let mut frame = neutral();
            if ms == 2660 { frame.head[2] = 0.12; }
            let hint = Speech { at_ms: ms, mouth: 0.0, listening: true, sway_deg: None };
            state.apply(&mut frame, &standing(), Some(DEFAULT_POSITION[5]), hint, None, ms);
            if ms == 2660 { assert_eq!(frame.head, [0., 0., 0.12, 0.]); }
        }
    }

    #[test]
    fn fixed_pose_and_protection_cannot_accept_a_gesture() {
        let req = Some(GestureRequest { id: 1, at_ms: 1000, pose: Some(Gesture::Shake) });
        for mut frame in [
            Frame { network: Network::Posture, user_posture: true, ..neutral() },
            Frame { reset: true, ..neutral() },
            Frame { picking: true, ..neutral() },
            Frame { rolling: true, ..neutral() },
            Frame { zero_action: true, ..neutral() },
        ] {
            let mut state = ready();
            tick(&mut state, &mut frame, req, 1000);
            assert_eq!(frame.head, [0.; 4]);
            assert!(!state.active());
        }
    }

    fn talk(state: &mut Gestures, ms: u64, mouth: f64, request: Option<GestureRequest>) -> Frame {
        let mut frame = neutral();
        let sample = Speech {
            at_ms: ms, mouth, listening: false,
            sway_deg: (mouth > 0.).then_some(SWAY_LIMITS),
        };
        state.apply(&mut frame, &standing(), Some(DEFAULT_POSITION[5]), sample, request, ms);
        frame
    }

    #[test]
    fn sway_preserves_mouth_bounds_and_has_no_tool_receipt() {
        let mut state = ready();
        let mut peaks = [0.0f64; 4];
        for ms in (1000..4800).step_by(20) {
            let frame = talk(&mut state, ms, 0.6, None);
            assert_eq!(frame.mouth, 0.75);
            assert_eq!(state.emitted, None);
            for (peak, angle) in peaks.iter_mut().zip(frame.head) {
                assert!(angle.is_finite());
                *peak = peak.max(angle.abs().to_degrees());
            }
        }
        assert_eq!(peaks[0], 0.0);
        for (peak, limit) in peaks[1..].iter().zip([6.75, 11.25, 3.375]) {
            assert!(*peak > 0.9 * limit && *peak <= limit + 1e-9);
        }
        for ms in (4800..5400).step_by(20) {
            let frame = talk(&mut state, ms, 0.0, None);
            if ms >= 4900 { assert_eq!(frame.head, [0.0; 4]); }
        }
        assert!(!state.active());
    }

    #[test]
    fn sample_duplicates_do_not_advance_sway_and_stale_input_returns_zero() {
        let mut state = ready();
        for ms in (1000..1400).step_by(20) {
            talk(&mut state, ms, 0.25, None);
        }
        let held = talk(&mut state, 1400, 0.3, None);
        assert_ne!(held.head, [0.0; 4]);
        for ms in (1420..1760).step_by(20) {
            let mut frame = neutral();
            let sample = Speech { at_ms: 1400, mouth: 0.3, listening: false, sway_deg: Some(SWAY_LIMITS) };
            state.apply(&mut frame, &standing(), Some(DEFAULT_POSITION[5]), sample, None, ms);
            if ms < 1480 {
                assert_eq!(frame.head, held.head);
            } else {
                assert_eq!(frame.head, [0.0; 4]);
                assert_eq!(frame.mouth, 0.0);
            }
        }
        assert!(!state.active());
    }

    #[test]
    fn explicit_gesture_preempts_and_sway_returns_after_settling() {
        for pose in [Gesture::Nod, Gesture::Shake] {
            let mut state = ready();
            for ms in (1000..1600).step_by(20) { talk(&mut state, ms, 0.3, None); }
            let id = 11;
            let req = Some(GestureRequest { id, at_ms: 1600, pose: Some(pose) });
            let (axis, points) = pose.trajectory();
            let end = 1600 + points.last().unwrap().0;
            let mut seen = false;
            let mut resumed = false;
            for ms in (1600..end+1800).step_by(20) {
                let frame = talk(&mut state, ms, 0.3, req);
                if ms < end {
                    seen |= state.emitted == Some(id);
                    for (i, value) in frame.head.iter().enumerate() {
                        if i != axis { assert_eq!(*value, 0.0); }
                    }
                } else {
                    assert_eq!(state.emitted, None);
                    if ms <= end+1000 { assert_eq!(frame.head, [0.0; 4]); }
                    resumed |= frame.head[3] != 0.0;
                }
            }
            assert!(seen && resumed);
        }
    }

    #[test]
    fn manual_movement_and_bad_posture_override_sway() {
        for case in 0..4 {
            let mut state = ready();
            for ms in (1000..1600).step_by(20) { talk(&mut state, ms, 0.3, None); }
            assert!(state.active());
            let mut frame = neutral();
            let mut sensors = standing();
            match case {
                0 => frame.twist[0] = 0.1,
                1 => frame.head[2] = 0.1,
                2 => sensors.imu.gravity[2] = -0.2,
                _ => sensors.velocities[0] = 2.0,
            }
            let before = (frame.head, frame.twist);
            let sample = Speech { at_ms: 1600, mouth: 0.3, listening: false, sway_deg: Some(SWAY_LIMITS) };
            state.apply(&mut frame, &sensors, Some(DEFAULT_POSITION[5]), sample, None, 1600);
            assert_eq!(before, (frame.head, frame.twist));
            assert!(!state.active());
        }
    }

    #[test]
    fn no_sound_analysis_no_canned_loop() {
        let mut state = ready();
        for ms in (1000..4600).step_by(20) {
            let mut f = neutral();
            let sample = Speech { at_ms: ms, mouth: 0.4, listening: false, sway_deg: None };
            state.apply(&mut f, &standing(), Some(DEFAULT_POSITION[5]), sample, None, ms);
            assert_eq!(f.head, [0.; 4]);
            assert_eq!(f.mouth, 0.5);
        }
    }

    #[test]
    fn reject_invalid_analysis_and_release_on_interrupt() {
        for bad in [[6.751,0.,0.],[0.,-11.251,0.],[0.,0.,3.376],[f64::NAN,0.,0.],[0.,0.,f64::INFINITY]] {
            let sample = Speech { at_ms: 1200, mouth: 0.4, listening: false, sway_deg: Some(bad) };
            assert!(!sample.valid());
        }
        let mut state = ready();
        for ms in (1000..1400).step_by(20) {
            talk(&mut state, ms, 0.3, None);
        }
        assert_eq!(talk(&mut state, 1400, 0.0, None).head, [0.;4]);
    }
}
