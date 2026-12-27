//! Offline only: the same DoMi controller used by robotd, driven through JSON lines.

use std::io::{self, BufRead, Write};
use std::path::PathBuf;

use clap::Parser;
use duck_control::model::NUM_JOINTS;
use duck_control::obs::{ACTION_LEN, OBS_LEN};
use duck_control::{Sensors, domi_walk};
use serde::Deserialize;
use serde_json::json;

#[derive(Parser)]
struct Args {
    /// Directory containing the three verified ONNX files and motion.json.
    #[arg(long)]
    policies: PathBuf,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RawFeedback {
    gyro: [f64; 3],
    gravity: [f64; 3],
    positions_rad: [f64; NUM_JOINTS],
    velocities_raw_rad_s: [f64; NUM_JOINTS],
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Input {
    observation: Option<Vec<f32>>,
    sensors: Option<RawFeedback>,
    request: Option<[f32; 3]>,
    reset: Option<bool>,
    previous: Option<[f32; ACTION_LEN]>,
    filtered: Option<[f32; ACTION_LEN]>,
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args = Args::parse();
    let mut driver = domi_walk::MotionDriver::load(&args.policies)?;
    let mut out = io::stdout().lock();
    for (index, line) in io::stdin().lock().lines().enumerate() {
        let line = line?;
        let frame: Input = serde_json::from_str(&line)
            .map_err(|e| format!("frame {}: {e}", index + 1))?;
        if frame.reset == Some(true) {
            if frame.observation.is_some() || frame.sensors.is_some() || frame.request.is_some() {
                return Err("reset must be sent on a separate line".into());
            }
            driver.reset(frame.previous.unwrap_or([0.0; ACTION_LEN]), frame.filtered);
            writeln!(out, "{}", json!({"reset": true}))?;
        } else {
            let request = frame.request.ok_or("missing request")?;
            let (observation, request) = match (frame.observation, frame.sensors) {
                (Some(values), None) => (values.try_into().map_err(|_: Vec<f32>| {
                    format!("observation must contain {OBS_LEN} values")
                })?, request),
                (None, Some(raw)) => {
                    let mut sensors = Sensors { positions: raw.positions_rad,
                        velocities: raw.velocities_raw_rad_s, ..Sensors::default() };
                    sensors.imu.gyro = raw.gyro;
                    sensors.imu.gravity = raw.gravity;
                    (domi_walk::observe(&sensors), domi_walk::bounded_request(request))
                }
                _ => return Err("provide either observation or sensors".into()),
            };
            let frame = driver.step(observation, request)?;
            let targets = domi_walk::targets(&frame.filtered);
            writeln!(out, "{}", json!({
                "expert": frame.expert, "mode": frame.mode, "command": frame.command,
                "raw": frame.raw, "filtered": frame.filtered,
                "remaining_stop_frames": frame.remaining_stop_frames,
                "policy_observation": frame.policy_observation.as_slice(),
                "targets_rad": targets, "inference_ms": frame.inference_ms,
            }))?;
        }
    }
    Ok(())
}
