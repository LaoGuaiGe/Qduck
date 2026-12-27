//! The verified DoMi walking policy, shared by robotd and the offline reader.

use std::collections::BTreeMap;
use std::path::Path;

use serde::Deserialize;

use crate::Sensors;
use crate::model::{DEFAULT_POSITION, JOINT_SIGN, NUM_JOINTS};
use crate::obs::{ACTION_LEN, Command, OBS_LEN, Observation};
use crate::policy::{Net, Policy, PolicyError, PolicyPaths};

pub const CONTROL_HZ: u32 = 50;
const DIRECTION_SCALE: [f32; 3] = [0.30, 0.15, 0.45];

#[derive(Clone, Copy, Debug, Deserialize, Eq, Ord, PartialEq, PartialOrd)]
enum Expert {
    #[serde(rename = "line-5879")]
    Line,
    #[serde(rename = "robust-5500")]
    Robust,
    #[serde(rename = "stand")]
    Stand,
}

impl Expert {
    const ALL: [Self; 3] = [Self::Line, Self::Robust, Self::Stand];

    fn label(self) -> &'static str {
        match self {
            Self::Line => "line-5879",
            Self::Robust => "robust-5500",
            Self::Stand => "stand",
        }
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, Ord, PartialEq, PartialOrd)]
#[serde(rename_all = "kebab-case")]
enum Direction {
    Balance,
    Forward,
    Backward,
    Left,
    Right,
    TurnLeft,
    TurnRight,
}

impl Direction {
    const ALL: [Self; 7] = [Self::Balance, Self::Forward, Self::Backward, Self::Left,
                           Self::Right, Self::TurnLeft, Self::TurnRight];

    fn from_request(request: [f32; 3]) -> (Self, usize) {
        let [x, y, yaw] = std::array::from_fn(|i| request[i].abs() / DIRECTION_SCALE[i]);
        let axis = if x >= y && x >= yaw { 0 } else if y >= yaw { 1 } else { 2 };
        if [x, y, yaw][axis] < 1e-5 {
            (Self::Balance, axis)
        } else {
            (Self::ALL[1 + 2 * axis + usize::from(request[axis] < 0.0)], axis)
        }
    }

    fn label(self) -> &'static str {
        match self {
            Self::Balance => "balance",
            Self::Forward => "forward",
            Self::Backward => "backward",
            Self::Left => "left",
            Self::Right => "right",
            Self::TurnLeft => "turn-left",
            Self::TurnRight => "turn-right",
        }
    }
}

#[derive(Clone, Copy, Deserialize)]
struct Mode {
    expert: Expert,
    #[serde(default = "unit_scale")]
    scale: f32,
    #[serde(default = "default_heading")]
    heading: f64,
    #[serde(default)]
    yaw_bias: f64,
    #[serde(default)]
    cross: f32,
    #[serde(default)]
    fore_bias: f32,
    #[serde(default)]
    side_bias: f32,
    #[serde(default)]
    stop_dwell_frames: u32,
}

fn unit_scale() -> f32 { 1.0 }
fn default_heading() -> f64 { 2.1 }

#[derive(Deserialize)]
struct Config {
    files: BTreeMap<Expert, String>,
    modes: BTreeMap<Direction, Mode>,
    control_hz: u32,
    action_alpha: f32,
}

pub struct Frame {
    pub expert: &'static str,
    pub mode: &'static str,
    pub command: [f32; 3],
    pub raw: [f32; ACTION_LEN],
    pub filtered: [f32; ACTION_LEN],
    pub remaining_stop_frames: u32,
    pub policy_observation: [f32; OBS_LEN],
    pub inference_ms: f64,
}

pub struct MotionDriver {
    config: Config,
    models: BTreeMap<Expert, Policy>,
    direction: Option<Direction>,
    outgoing: Option<Mode>,
    remaining_stop_frames: u32,
    heading: f64,
    previous: [f32; ACTION_LEN],
    filtered: [f32; ACTION_LEN],
}

impl MotionDriver {
    pub fn load(directory: &Path) -> Result<Self, PolicyError> {
        let path = directory.join("motion.json");
        let input = std::fs::read(&path)
            .map_err(|e| PolicyError::Inference(format!("{}: {e}", path.display())))?;
        let config: Config = serde_json::from_slice(&input)
            .map_err(|e| PolicyError::Inference(format!("{}: {e}", path.display())))?;
        if config.control_hz != CONTROL_HZ || !(0.0..=1.0).contains(&config.action_alpha)
            || Direction::ALL.iter().any(|direction| !config.modes.contains_key(direction))
        {
            return Err(PolicyError::Inference("invalid DoMi motion config".into()));
        }
        let mut models = BTreeMap::new();
        for expert in Expert::ALL {
            let file = config.files.get(&expert).ok_or_else(|| {
                PolicyError::Inference(format!("DoMi config missing {} model", expert.label()))
            })?;
            let path = directory.join(file);
            let policy = Policy::load(&PolicyPaths { walk: path, ..PolicyPaths::default() }, 0.0)?;
            models.insert(expert, policy);
        }
        Ok(Self {
            config, models, direction: None, outgoing: None, remaining_stop_frames: 0,
            heading: 0.0, previous: [0.0; ACTION_LEN], filtered: [0.0; ACTION_LEN],
        })
    }

    pub fn reset(&mut self, previous: [f32; ACTION_LEN], filtered: Option<[f32; ACTION_LEN]>) {
        self.direction = None;
        self.outgoing = None;
        self.remaining_stop_frames = 0;
        self.heading = 0.0;
        self.previous = previous;
        self.filtered = filtered.unwrap_or(previous);
    }

    pub fn step(&mut self, mut observation: [f32; OBS_LEN], mut request: [f32; 3]) -> Result<Frame, PolicyError> {
        observation[34..48].copy_from_slice(&self.previous);
        if !observation.iter().chain(&request).all(|value| value.is_finite()) {
            return Err(PolicyError::Inference("nonfinite DoMi observation or request".into()));
        }
        let (direction, axis) = Direction::from_request(request);
        let mut mode = self.config.modes[&direction];
        if direction != Direction::Balance {
            self.remaining_stop_frames = 0;
            self.outgoing = Some(mode);
        } else if self.direction.is_some_and(|last| last != Direction::Balance) {
            self.remaining_stop_frames = self.outgoing.map_or(0, |last| last.stop_dwell_frames);
        }
        if direction == Direction::Balance && self.remaining_stop_frames > 0 {
            mode = self.outgoing.expect("the stop dwell starts from an outgoing mode");
            self.remaining_stop_frames -= 1;
        }
        let gravity = [observation[3], observation[4], observation[5]].map(f64::from);
        let norm = gravity.iter().map(|v| v * v).sum::<f64>().sqrt().max(1e-6);
        let [_, gy, gz] = gravity.map(|v| v / norm);
        let yaw_rate = (-gy * f64::from(observation[1]) - gz * f64::from(observation[2]))
            / (gy * gy + gz * gz).max(0.1);
        self.heading += yaw_rate / f64::from(CONTROL_HZ);
        if self.direction != Some(direction) {
            self.heading = 0.0;
        }
        self.direction = Some(direction);
        let yaw_error = (-self.heading.sin()).atan2(self.heading.cos());
        if direction != Direction::Balance {
            request[axis] *= mode.scale;
            if axis < 2 {
                request[2] = (f64::from(request[2]) + mode.heading * yaw_error + mode.yaw_bias)
                    .clamp(-0.65, 0.65) as f32;
                request[1 - axis] += mode.cross;
            } else {
                request[0] += mode.fore_bias;
                request[1] += mode.side_bias;
            }
        }
        observation[48..51].copy_from_slice(&request);
        let (raw, elapsed) = self.models.get_mut(&mode.expert).expect("all experts were loaded")
            .infer_timed(&Observation::from_array(observation), Net::Walk)?;
        let inference_ms = elapsed.as_secs_f64() * 1000.0;
        if !raw.iter().all(|value| value.is_finite()) {
            return Err(PolicyError::Inference("DoMi motion produced a nonfinite target".into()));
        }
        self.previous = raw;
        let alpha = self.config.action_alpha;
        self.filtered = std::array::from_fn(|i| alpha * raw[i] + (1.0 - alpha) * self.filtered[i]);
        Ok(Frame {
            expert: mode.expert.label(), mode: direction.label(), command: request, raw,
            filtered: self.filtered, remaining_stop_frames: self.remaining_stop_frames,
            policy_observation: observation, inference_ms,
        })
    }
}

/// The largest requested speeds exercised by the six verified test commands.
pub fn bounded_request(request: [f32; 3]) -> [f32; 3] {
    [request[0].clamp(-0.20, 0.30), request[1].clamp(-0.15, 0.15), request[2].clamp(-0.45, 0.45)]
}

/// Convert SCS measurements to the verified actor frame. The SCS driver decodes calibrated
/// positions but leaves velocity in the raw encoder direction. Observation applies J once
/// to each; the encoder direction is already present in the velocity and must stay there.
pub fn observe(sensors: &Sensors) -> [f32; OBS_LEN] {
    Observation::build(&sensors.imu, &sensors.positions, &sensors.velocities, &DEFAULT_POSITION,
                       &[0.0; ACTION_LEN], &Command::default()).into_array()
}

/// Pre-protection targets in 15-servo order. The board's Safety layer bounds the real write.
pub fn targets(filtered: &[f32; ACTION_LEN]) -> [f64; NUM_JOINTS] {
    let offsets = Observation::scatter_action(filtered);
    std::array::from_fn(|i| DEFAULT_POSITION[i] + JOINT_SIGN[i] * offsets[i])
}
