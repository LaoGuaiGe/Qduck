//! The verified DoMi recovery actor. The caller owns phase timing and target filtering.

use std::{collections::BTreeMap, path::Path};

use serde::Deserialize;

use crate::obs::{ACTION_LEN, OBS_LEN, Observation};
use crate::policy::{Net, Policy, PolicyError, PolicyPaths};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Phase {
    Detect,
    Hold,
    Getup,
    Stand,
}

pub struct RecoveryFrame {
    pub raw: [f32; ACTION_LEN],
    pub inference_ms: f64,
    /// This tick's handoff gate. Use it when selecting the next tick's phase.
    pub ready: bool,
    pub role: &'static str,
}

#[derive(Clone, Copy, Debug, Eq, Ord, PartialEq, PartialOrd)]
enum Role {
    Walk,
    Parent,
    BaseRear,
    Expert,
    Stay,
}

impl Role {
    const ALL: [Self; 5] = [Self::Walk, Self::Parent, Self::BaseRear, Self::Expert, Self::Stay];

    fn label(self) -> &'static str {
        match self {
            Self::Walk => "WALK",
            Self::Parent => "PARENT",
            Self::BaseRear => "base_rear",
            Self::Expert => "expert",
            Self::Stay => "STAY",
        }
    }
}

#[derive(Deserialize)]
struct ModelFile {
    file: String,
}

#[derive(Deserialize)]
struct Specification {
    roles: BTreeMap<String, ModelFile>,
    braking_rule: Option<BrakingRule>,
    front_handoff: HandoffSpec,
}

#[derive(Deserialize)]
struct HandoffSpec {
    limit: f32,
    span: usize,
}

#[derive(Clone, Copy, Deserialize)]
#[serde(rename_all = "snake_case")]
enum Feature {
    FallGx,
    FallSide,
    FallUp,
    FallPitchRate,
    FallRollRate,
    FallYawRate,
    GetupSide,
    GetupUp,
    CaptureGx,
    CaptureSide,
    CaptureUp,
    CapturePitchRate,
    CaptureRollRate,
    CaptureYawRate,
    MaxPitchRate,
    MaxRollRate,
    CaptureHipPitch,
    CaptureKnee,
    CaptureAnkle,
    CaptureHipSpeed,
    CaptureKneeSpeed,
    CaptureAnkleSpeed,
}

const FEATURE_COUNT: usize = Feature::CaptureAnkleSpeed as usize + 1;

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum Side {
    Le,
    Gt,
}

#[derive(Deserialize)]
struct Condition {
    feature: Feature,
    side: Side,
    threshold: f32,
}

#[derive(Deserialize)]
struct BrakingRule {
    conditions: Vec<Condition>,
}

impl BrakingRule {
    fn matches(&self, values: &[f32; FEATURE_COUNT]) -> bool {
        self.conditions.iter().all(|test| {
            let value = values[test.feature as usize];
            match test.side {
                Side::Le => value <= test.threshold,
                Side::Gt => value > test.threshold,
            }
        })
    }
}

#[derive(Default)]
struct FallContext {
    previous: Option<Phase>,
    rear: bool,
    rolled: bool,
}

impl FallContext {
    fn update(&mut self, [gx, gy, _]: [f32; 3], phase: Phase) -> bool {
        if self.previous != Some(phase) {
            match phase {
                Phase::Hold => {
                    self.rear = gx < -0.55;
                    self.rolled = false;
                }
                Phase::Getup => self.rolled = self.rear && gy.abs() > 0.72,
                Phase::Detect | Phase::Stand => {}
            }
        }
        self.previous = Some(phase);
        self.rolled
    }
}

#[derive(Default)]
struct Signals {
    previous: Option<Phase>,
    captured: bool,
    values: [f32; FEATURE_COUNT],
}

impl Signals {
    fn update(
        &mut self,
        obs: &[f32; OBS_LEN],
        [gx, gy, gz]: [f32; 3],
        phase: Phase,
    ) -> bool {
        let [side, up] = [gy.abs(), -gz];
        let motion = [gx, side, up, obs[1], obs[0].abs(), obs[2].abs()];
        if self.previous != Some(phase) {
            match phase {
                Phase::Hold => {
                    self.values.fill(0.0);
                    self.captured = false;
                    self.values[..6].copy_from_slice(&motion);
                }
                Phase::Getup => self.values[6..8].copy_from_slice(&[side, up]),
                Phase::Detect | Phase::Stand => {}
            }
        }
        self.previous = Some(phase);

        if phase != Phase::Getup || self.captured {
            return false;
        }
        self.values[14] = self.values[14].max(obs[1].abs());
        self.values[15] = self.values[15].max(obs[0].abs());
        if up < 0.80 {
            return false;
        }

        self.values[8..14].copy_from_slice(&motion);
        // Mirror the right hip, knee and ankle; speeds repeat the position order.
        for (slot, left, right) in [(16, 8, 17), (17, 9, 18), (18, 10, 19)] {
            self.values[slot] = 0.5 * (obs[left] - obs[right]);
            self.values[slot + 3] = 0.5 * (obs[left + 14] - obs[right + 14]);
        }
        self.captured = true;
        true
    }
}

struct ReadyGate {
    limit: f32,
    history: Vec<f32>,
    front: bool,
    previous: Option<Phase>,
}

impl ReadyGate {
    fn new(spec: HandoffSpec) -> Self {
        Self { limit: spec.limit, history: vec![-1.0; spec.span], front: false, previous: None }
    }

    fn reset(&mut self) {
        self.history.fill(-1.0);
        self.front = false;
        self.previous = None;
    }

    fn step(&mut self, gx: f32, phase: Phase) -> bool {
        if phase == Phase::Hold && self.previous != Some(Phase::Hold) {
            self.front = gx > 0.55;
        }
        self.previous = Some(phase);
        if phase != Phase::Getup {
            self.history.fill(-1.0);
            return true;
        }

        self.history.rotate_left(1);
        *self.history.last_mut().expect("validated handoff span") = gx;
        !self.front || !self.history.iter().any(|&value| value > self.limit)
    }
}

struct Routing {
    rule: Option<BrakingRule>,
    handoff: ReadyGate,
    fall: FallContext,
    signals: Signals,
    braked: bool,
}

impl Routing {
    fn new(front_handoff: HandoffSpec, rule: Option<BrakingRule>) -> Self {
        Self {
            rule,
            handoff: ReadyGate::new(front_handoff),
            fall: FallContext::default(),
            signals: Signals::default(),
            braked: false,
        }
    }

    fn reset(&mut self) {
        self.handoff.reset();
        self.fall = FallContext::default();
        self.signals = Signals::default();
        self.braked = false;
    }

    fn step(&mut self, obs: &[f32; OBS_LEN], phase: Phase) -> (Role, bool) {
        let gravity = normalized_gravity(obs);
        let ready = self.handoff.step(gravity[0], phase);
        if phase == Phase::Hold && self.signals.previous != Some(Phase::Hold) {
            self.braked = false;
        }
        if self.signals.update(obs, gravity, phase)
            && let Some(rule) = &self.rule
        {
            self.braked = rule.matches(&self.signals.values);
        }
        let rolled_rear = self.fall.update(gravity, phase);
        let role = match phase {
            Phase::Detect | Phase::Hold => Role::Walk,
            Phase::Stand => Role::Stay,
            Phase::Getup if !rolled_rear => Role::Parent,
            Phase::Getup if self.rule.is_none() || self.braked => Role::Expert,
            Phase::Getup => Role::BaseRear,
        };
        (role, ready)
    }
}

fn normalized_gravity(obs: &[f32; OBS_LEN]) -> [f32; 3] {
    let [gx, gy, gz] = [obs[3], obs[4], obs[5]];
    let norm = (gx * gx + gy * gy + gz * gz).sqrt().max(1e-6);
    [gx / norm, gy / norm, gz / norm]
}

pub struct RecoveryPolicy {
    models: BTreeMap<Role, Policy>,
    routing: Routing,
}

impl RecoveryPolicy {
    pub fn load(directory: &Path) -> Result<Self, PolicyError> {
        let path = directory.join("roles.json");
        let config = std::fs::read(&path)
            .map_err(|error| PolicyError::Inference(format!("{}: {error}", path.display())))?;
        let spec: Specification = serde_json::from_slice(&config)
            .map_err(|error| PolicyError::Inference(format!("{}: {error}", path.display())))?;
        if spec.front_handoff.span == 0 || !spec.front_handoff.limit.is_finite() {
            return Err(PolicyError::Inference(format!("{}: invalid front handoff", path.display())));
        }

        let mut models = BTreeMap::new();
        for role in Role::ALL {
            let model = spec.roles.get(role.label()).filter(|model| model.file.ends_with(".onnx"))
                .ok_or_else(|| PolicyError::Inference(format!(
                    "{}: missing ONNX model for {}", path.display(), role.label()
                )))?;
            let policy = Policy::load(
                &PolicyPaths { walk: directory.join(&model.file), ..PolicyPaths::default() },
                0.0,
            )?;
            models.insert(role, policy);
        }

        Ok(Self { models, routing: Routing::new(spec.front_handoff, spec.braking_rule) })
    }

    pub fn reset(&mut self) {
        self.routing.reset();
    }

    pub fn step(
        &mut self,
        observation: [f32; OBS_LEN],
        phase: Phase,
    ) -> Result<RecoveryFrame, PolicyError> {
        if !observation.iter().all(|value| value.is_finite()) {
            return Err(PolicyError::Inference("nonfinite DoMi recovery observation".into()));
        }
        let (role, ready) = self.routing.step(&observation, phase);
        let model = self.models.get_mut(&role).expect("all recovery models were loaded");
        let (raw, elapsed) = model.infer_timed(&Observation::from_array(observation), Net::Walk)?;
        if !raw.iter().all(|value| value.is_finite()) {
            return Err(PolicyError::Inference("DoMi recovery produced nonfinite targets".into()));
        }
        Ok(RecoveryFrame { raw, inference_ms: elapsed.as_secs_f64() * 1000.0, ready, role: role.label() })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn observation(gravity: [f32; 3], gyro: [f32; 3]) -> [f32; OBS_LEN] {
        let mut observation = [0.0; OBS_LEN];
        observation[..3].copy_from_slice(&gyro);
        observation[3..6].copy_from_slice(&gravity);
        observation
    }

    fn router(braking: bool) -> Routing {
        let rule = braking.then(|| serde_json::from_str(r#"{
            "conditions":[
                {"feature":"fall_roll_rate","side":"gt","threshold":0.5},
                {"feature":"capture_pitch_rate","side":"gt","threshold":-2.0}
            ]
        }"#).unwrap());
        Routing::new(HandoffSpec { limit: 0.07, span: 8 }, rule)
    }

    #[test]
    fn front_and_either_side_use_parent_and_other_phases_keep_their_roles() {
        let mut routing = router(true);
        let upright = observation([0.0, 0.0, -1.0], [0.0; 3]);
        assert_eq!(routing.step(&upright, Phase::Detect).0.label(), "WALK");
        for gravity in [[2.0, 0.0, 0.0], [0.0, 2.0, 0.0], [0.0, -2.0, 0.0]] {
            let fallen = observation(gravity, [0.0; 3]);
            assert_eq!(routing.step(&fallen, Phase::Hold).0.label(), "WALK");
            assert_eq!(routing.step(&fallen, Phase::Getup).0.label(), "PARENT");
            assert_eq!(routing.step(&upright, Phase::Stand).0.label(), "STAY");
        }
    }

    #[test]
    fn rear_brake_is_decided_once_at_first_capture_and_resets_on_hold() {
        let mut routing = router(true);
        let rear = observation([-2.0, 0.0, 0.0], [0.75, 0.0, 0.0]);
        let sideways = observation([0.0, -2.0, 0.0], [0.0; 3]);
        let upright = observation([0.0, 0.0, -2.0], [0.0, -1.0, 0.0]);
        let later = observation([0.0, 0.0, -2.0], [0.0, -3.0, 0.0]);
        routing.step(&rear, Phase::Hold);
        assert_eq!(routing.step(&sideways, Phase::Getup).0.label(), "base_rear");
        assert_eq!(routing.step(&upright, Phase::Getup).0.label(), "expert");
        assert_eq!(routing.step(&later, Phase::Getup).0.label(), "expert");

        routing.step(&rear, Phase::Hold);
        assert_eq!(routing.step(&sideways, Phase::Getup).0, Role::BaseRear);
        assert_eq!(routing.step(&later, Phase::Getup).0, Role::BaseRear);
        assert_eq!(routing.step(&upright, Phase::Getup).0, Role::BaseRear);

        routing.reset();
        assert_eq!(routing.step(&sideways, Phase::Getup).0, Role::Parent);
        let mut unconditional = router(false);
        unconditional.step(&rear, Phase::Hold);
        assert_eq!(unconditional.step(&sideways, Phase::Getup).0, Role::Expert);
    }

    #[test]
    fn signals_keep_mirrored_angles_speeds_and_waiting_peaks() {
        let mut signals = Signals::default();
        let mut obs = observation([-1.0, 0.0, 0.0], [3.0, -4.0, -5.0]);
        assert!(!signals.update(&obs, normalized_gravity(&obs), Phase::Hold));
        assert_eq!(signals.values[..6], [-1.0, 0.0, 0.0, -4.0, 3.0, 5.0]);

        obs = observation([0.0, 1.0, 0.0], [-5.0, 6.0, 0.0]);
        assert!(!signals.update(&obs, normalized_gravity(&obs), Phase::Getup));
        assert_eq!(signals.values[6..8], [1.0, 0.0]);
        obs = observation([0.0, 0.0, -1.0], [2.0, -3.0, 7.0]);
        obs[8..11].copy_from_slice(&[2.0, 4.0, 6.0]);
        obs[17..20].copy_from_slice(&[-2.0, -4.0, -6.0]);
        obs[22..25].copy_from_slice(&[8.0, 10.0, 12.0]);
        obs[31..34].copy_from_slice(&[-8.0, -10.0, -12.0]);
        assert!(signals.update(&obs, normalized_gravity(&obs), Phase::Getup));
        assert_eq!(signals.values[8..14], [0.0, 0.0, 1.0, -3.0, 2.0, 7.0]);
        assert_eq!(signals.values[14..], [6.0, 5.0, 2.0, 4.0, 6.0, 8.0, 10.0, 12.0]);
        assert!(!signals.update(&obs, normalized_gravity(&obs), Phase::Getup));
    }

    #[test]
    fn front_handoff_waits_for_eight_clean_samples_after_a_forward_tilt() {
        let mut routing = router(true);
        let front = observation([1.0, 0.0, 0.0], [0.0; 3]);
        let upright = observation([0.0, 0.0, -1.0], [0.0; 3]);
        assert!(routing.step(&front, Phase::Hold).1);
        assert!(!routing.step(&front, Phase::Getup).1);
        for _ in 0..7 {
            assert!(!routing.step(&upright, Phase::Getup).1);
        }
        assert!(routing.step(&upright, Phase::Getup).1);

        assert!(routing.step(&front, Phase::Stand).1);
        assert!(routing.step(&upright, Phase::Getup).1);
        routing.reset();
        assert!(routing.step(&front, Phase::Getup).1);
    }
}
