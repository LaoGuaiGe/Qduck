//! DoMi V2 50 Hz fall detection, recovery and handoff to the ordinary motion driver.
//! The only inputs are the existing actor observation and the current motion request.
//! This layer has no bus, arming or torque interface.

use std::path::Path;

use crate::domi_recovery::{Phase, RecoveryPolicy};
use crate::domi_walk::{Frame, MotionDriver};
use crate::obs::{ACTION_LEN, OBS_LEN};
use crate::policy::PolicyError;

type Action = [f32; ACTION_LEN];
type Actor = [f32; OBS_LEN];
const ZERO: Action = [0.0; ACTION_LEN];
const COS_15: f32 = 0.965_925_8;
const COS_45: f32 = std::f32::consts::FRAC_1_SQRT_2;
const HZ: u32 = crate::domi_walk::CONTROL_HZ;

#[derive(Default)]
struct Detector {
    previous_neck: Option<f32>,
    blocked_reference: f32,
    blocked_age: u32,
    over: u32,
    upright: u32,
}

fn norm(v: &[f32]) -> f32 {
    v.iter().map(|x| x*x).sum::<f32>().sqrt()
}

impl Detector {
    // Same body/neck proxy and consecutive-frame counts as protocol.run().
    // The neck slot is in the 14-action training frame, not a servo ID.
    fn next(&mut self, obs: &Actor, phase: Phase, age: u32, ready: bool) -> Phase {
        let up = -obs[5] / norm(&obs[3..6]).max(1e-8);
        let neck = -0.5123 - obs[11];
        let folded = neck <= -2.5;
        let quiet = obs[25].abs().max(obs[26].abs()) < 0.15 && norm(&obs[..3]) < 0.25;
        let blocked = obs[3] >= 0.0 && quiet && (up <= 0.882948 || folded)
            && self.previous_neck.is_some_and(|prev| prev - neck >= 0.349066);
        if !blocked {
            self.blocked_age = 0;
        } else if self.blocked_age == 0 || (neck - self.blocked_reference).abs() > 0.05236 {
            self.blocked_reference = neck;
            self.blocked_age = 1;
        } else {
            self.blocked_age = self.blocked_age.saturating_add(1);
        }
        let head_down = (obs[3] > 0.0 && up <= 0.882948 && folded) || self.blocked_age >= 51;
        self.over = if matches!(phase, Phase::Detect | Phase::Stand) && (up < COS_45 || head_down) {
            self.over.saturating_add(1)
        } else { 0 };
        self.upright = if phase == Phase::Getup && up > COS_15 && !head_down {
            self.upright.saturating_add(1)
        } else { 0 };
        match phase {
            Phase::Detect | Phase::Stand if self.over >= 8 => Phase::Hold,
            Phase::Hold if age >= HZ => Phase::Getup,
            Phase::Getup if self.upright >= HZ && ready => Phase::Stand,
            _ => phase,
        }
    }
}

pub struct RecoveryDriver {
    policy: RecoveryPolicy,
    detector: Detector,
    phase: Phase,
    age: u32,
    previous: Action,
    filtered: Action,
    ready: bool,
}

impl RecoveryDriver {
    pub fn load(path: &Path) -> Result<Self, PolicyError> {
        Ok(Self {
            policy: RecoveryPolicy::load(path)?,
            detector: Detector::default(), phase: Phase::Detect, age: 0,
            previous: ZERO, filtered: ZERO, ready: true,
        })
    }

    pub fn reset(&mut self) {
        self.policy.reset();
        self.detector = Detector::default();
        self.phase = Phase::Detect;
        self.age = 0;
        self.previous = ZERO;
        self.filtered = ZERO;
        self.ready = true;
    }

    pub fn phase(&self) -> Phase { self.phase }
    pub fn handoff_ready(&self) -> bool { self.ready }

    fn advance(&mut self, obs: &Actor) -> Phase {
        // The handoff flag is from the LAST completed tick, before calling step().
        self.detector.next(obs, self.phase, self.age, self.ready)
    }

    fn record(&mut self, frame: &Frame) {
        self.previous = frame.raw;
        self.filtered = frame.filtered;
        self.detector.previous_neck = Some(-0.5123 - self.filtered[5]);
        self.age = self.age.saturating_add(1);
    }

    fn infer(&mut self, mut obs: Actor, next: Phase) -> Result<Frame, PolicyError> {
        if next != self.phase {
            self.phase = next;
            self.age = 0;
            self.previous = ZERO;
            self.filtered = ZERO;
        }
        obs[34..48].copy_from_slice(&self.previous);
        obs[48..].fill(0.0);
        let result = self.policy.step(obs, self.phase)?;
        self.ready = result.ready;
        let raw = if self.phase == Phase::Hold { ZERO } else { result.raw };
        let frame = Frame {
            mode: match self.phase {
                Phase::Detect => "DETECT",
                Phase::Hold => "HOLD",
                Phase::Getup => "GETUP",
                Phase::Stand => "STAND",
            },
            expert: result.role, command: [0.0; 3], raw,
            filtered: std::array::from_fn(|i| 0.55 * raw[i] + 0.45 * self.filtered[i]),
            remaining_stop_frames: 0, policy_observation: obs, inference_ms: result.inference_ms,
        };
        self.record(&frame);
        Ok(frame)
    }

    /// Run the standalone training protocol. Forced phases are for offline model comparison.
    pub fn replay(&mut self, obs: Actor, phase: Option<Phase>) -> Result<Frame, PolicyError> {
        let next = phase.unwrap_or_else(|| self.advance(&obs));
        self.infer(obs, next)
    }
}

/// The live entry point. Ordinary driving retains the verified six-direction policy.
pub struct DomiDriver {
    motion: MotionDriver,
    recovery: RecoveryDriver,
    neutral_after_getup: bool,
}

impl DomiDriver {
    pub fn load(path: &Path) -> Result<Self, PolicyError> {
        Ok(Self {
            motion: MotionDriver::load(path)?,
            recovery: RecoveryDriver::load(&path.join("recovery"))?,
            neutral_after_getup: false,
        })
    }

    pub fn reset(&mut self) {
        self.motion.reset(ZERO, None);
        self.recovery.reset();
        self.neutral_after_getup = false;
    }

    pub fn phase(&self) -> Phase { self.recovery.phase }
    pub fn recovering(&self) -> bool { matches!(self.phase(), Phase::Hold | Phase::Getup) }

    pub fn step(&mut self, obs: Actor, request: [f32; 3]) -> Result<Frame, PolicyError> {
        if !obs.iter().chain(&request).all(|v| v.is_finite()) {
            return Err(PolicyError::Inference("invalid DoMi input".into()));
        }
        let r = &mut self.recovery;
        let next = r.advance(&obs);
        let neutral = request.iter().all(|v| v.abs() < 1e-6);
        if next == Phase::Stand {
            // First run the independent STAY policy. A stick held through a fall
            // must not immediately replay the pre-fall command on landing.
            if r.phase == Phase::Stand && r.detector.over == 0 && self.neutral_after_getup && !neutral {
                self.motion.reset(r.previous, Some(r.filtered));
                r.policy.reset();
                r.phase = Phase::Detect;
                r.age = 0;
                r.ready = true;
                self.neutral_after_getup = false;
            } else {
                self.neutral_after_getup |= neutral;
                return r.infer(obs, next);
            }
        } else if next != Phase::Detect || r.detector.over > 0 {
            self.neutral_after_getup = false;
            let frame = r.infer(obs, next)?;
            // A transient tilt can clear before HOLD. Continue from the actual
            // pre-fall action, rather than an old cached walking target.
            if next == Phase::Detect {
                self.motion.reset(frame.raw, Some(frame.filtered));
            }
            return Ok(frame);
        }
        let frame = self.motion.step(obs, request)?;
        r.record(&frame);
        Ok(frame)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn gravity(g: [f32;3]) -> Actor {
        let mut obs = [0.0; OBS_LEN];
        obs[3..6].copy_from_slice(&g);
        obs
    }

    #[test]
    fn front_rear_and_sides_require_eight_consecutive_samples() {
        let up = gravity([0.,0.,-1.]);
        for axis in [[1.,0.,0.],[-1.,0.,0.],[0.,1.,0.],[0.,-1.,0.]] {
            let mut detector = Detector::default();
            let down = gravity(axis);
            for initial in [true, false] {
                for _ in 0..7 {
                    assert_eq!(detector.next(&down, Phase::Detect, 0, true), Phase::Detect);
                }
                if initial { assert_eq!(detector.next(&up, Phase::Detect, 0, true), Phase::Detect); }
            }
            assert_eq!(detector.next(&down, Phase::Detect, 0, true), Phase::Hold);
            assert_eq!(detector.next(&down, Phase::Hold, 49, true), Phase::Hold);
            assert_eq!(detector.next(&down, Phase::Hold, 50, true), Phase::Getup);
        }
    }

    #[test]
    fn handoff_requires_continuous_upright_and_previous_gate() {
        let mut d = Detector::default();
        let up = gravity([0.,0.,-1.]);
        for _ in 0..49 { assert_eq!(d.next(&up, Phase::Getup, 0, true), Phase::Getup); }
        assert_eq!(d.next(&gravity([0.5,0.,-0.86]), Phase::Getup, 0, true), Phase::Getup);
        for _ in 0..49 { assert_eq!(d.next(&up, Phase::Getup, 0, true), Phase::Getup); }
        assert_eq!(d.next(&up, Phase::Getup, 0, false), Phase::Getup);
        assert_eq!(d.next(&up, Phase::Getup, 0, true), Phase::Stand);
        for _ in 0..7 { assert_eq!(d.next(&gravity([0.,-1.,0.]), Phase::Stand, 0, true), Phase::Stand); }
        assert_eq!(d.next(&gravity([0.,-1.,0.]), Phase::Stand, 0, true), Phase::Hold);
    }

    #[test]
    fn blocked_head_prevents_early_handoff() {
        let mut d = Detector::default();
        let mut blocked = gravity([0.55,0.,-0.835]);
        blocked[11] = 2.1;
        for _ in 0..8 { d.next(&blocked, Phase::Detect, 0, true); }
        assert_eq!(d.over, 8);
        d.previous_neck = Some(-0.5123);
        blocked[3..6].copy_from_slice(&[0.01, 0., -1.]);
        for _ in 0..51 { d.next(&blocked, Phase::Getup, 0, false); }
        assert_eq!(d.upright, 0);
    }
}
