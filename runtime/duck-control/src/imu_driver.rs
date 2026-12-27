//! Sensor-frame contract and common processing. No device I/O in the control loop.
use crate::imu::{ImuData, mul, rotate, rotate_inverse};
use std::{
    io,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    thread,
    time::{Duration, Instant},
};
#[derive(Debug, Clone)]
pub struct I2cImuConfig {
    pub model: String,
    pub dev: String,
    pub addr: u8,
    pub fusion: String,
    pub lever_arm: [f64; 3],
    pub g_filter_k: f64,
    pub accel_trust_g: f64,
    pub m2_short_io_retry: bool,
}
impl I2cImuConfig {
    pub(crate) fn retry_lsm_runtime_io(&self) -> bool {
        self.m2_short_io_retry && self.model == "lsm6dsv16x"
    }

    pub fn validate(&self) -> io::Result<()> {
        let valid = match self.model.as_str() {
            "lsm6dsv16x" => {
                [0x6a, 0x6b].contains(&self.addr)
                    && ["sflp", "comp"].contains(&self.fusion.as_str())
            }
            "bno085" => [0x4a, 0x4b].contains(&self.addr) && self.fusion == "game_rv",
            _ => false,
        };
        if !valid
            || !self.dev.starts_with("/dev/i2c-")
            || !self.g_filter_k.is_finite()
            || !(0.0..=1.0).contains(&self.g_filter_k)
            || !self.accel_trust_g.is_finite()
            || self.accel_trust_g <= 0.0
            || self.lever_arm.iter().any(|v| !v.is_finite())
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid IMU model/device/address/fusion or filter parameters",
            ));
        }
        Ok(())
    }
}
#[derive(Clone, Copy, Debug)]
pub struct Timed<const N: usize> {
    pub value: [f64; N],
    pub at: Instant,
}
/// Quaternion wxyz rotates sensor to world; gyro rad/s, accel m/s². None means missing.
#[derive(Clone, Copy, Debug, Default)]
pub struct Sample {
    pub quat: Option<Timed<4>>,
    pub gyro: Option<Timed<3>>,
    pub accel: Option<Timed<3>>,
}
#[derive(Clone, Copy, Debug, Default)]
pub struct Capabilities {
    pub orientation: bool,
    pub gyro: bool,
    pub accel: bool,
}
pub trait Driver: Send {
    fn capabilities(&self) -> Capabilities;
    /// Only newly received reports. Returning a cached report here violates the contract.
    fn read(&mut self) -> io::Result<Sample>;
    fn close(&mut self) -> io::Result<()>;
}
pub fn open(c: &I2cImuConfig) -> io::Result<Box<dyn Driver>> {
    c.validate()?;
    match c.model.as_str() {
        "lsm6dsv16x" => Ok(Box::new(crate::imu_i2c::Lsm6dsv16xI2c::open(c)?)),
        "bno085" => Ok(Box::new(crate::imu_bno085::Bno085::open(c)?)),
        _ => Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "unregistered IMU",
        )),
    }
}
pub fn normalized(q: [f64; 4]) -> io::Result<[f64; 4]> {
    let n = q.iter().map(|v| v * v).sum::<f64>().sqrt();
    if !n.is_finite() || !(1e-9..=10.0).contains(&n) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "invalid quaternion",
        ));
    }
    Ok(q.map(|v| v / n))
}
#[derive(Clone, Copy, Debug)]
pub struct Calibration {
    pub mount: [f64; 4],
    pub bias: [f64; 3],
    pub confirmed: bool,
}
impl Calibration {
    /// Untagged historical files are LSM sensor-frame calibrations only.
    pub fn from_profile(v: &serde_json::Value, model: &str) -> io::Result<Self> {
        if v.get("imu_calibrations").is_some_and(|m| !m.is_object()) {
            return Err(io::Error::other("invalid IMU calibration map"));
        }
        let entry = v
            .get("imu_calibrations")
            .and_then(|m| m.get(model))
            .or_else(|| {
                v.get("imu").filter(|e| {
                    e.get("model")
                        .and_then(|s| s.as_str())
                        .unwrap_or("lsm6dsv16x")
                        == model
                })
            });
        let Some(e) = entry else {
            return Ok(Self {
                mount: [1., 0., 0., 0.],
                bias: [0.; 3],
                confirmed: false,
            });
        };
        if e.get("model").is_some_and(|m| m.as_str() != Some(model)) {
            return Err(io::Error::other("IMU calibration model mismatch"));
        }
        if e.get("mount_valid").is_some_and(|v| !v.is_boolean()) {
            return Err(io::Error::other("invalid IMU calibration validity"));
        }
        let mount: [f64; 4] =
            serde_json::from_value(e["mount"].clone()).map_err(io::Error::other)?;
        let bias: [f64; 3] =
            serde_json::from_value(e["gyro_bias"].clone()).map_err(io::Error::other)?;
        if (mount.iter().map(|v| v * v).sum::<f64>() - 1.).abs() > 0.001
            || bias.iter().any(|v| !v.is_finite() || v.abs() > 0.2)
        {
            return Err(io::Error::other("invalid IMU calibration"));
        }
        if e.get("frame")
            .is_some_and(|f| f.as_str() != Some("sensor-v1"))
        {
            return Err(io::Error::other("unknown IMU calibration frame"));
        }
        Ok(Self {
            mount: normalized(mount)?,
            bias,
            confirmed: e
                .get("mount_valid")
                .and_then(|x| x.as_bool())
                .unwrap_or(true),
        })
    }
}
#[derive(Clone, Debug, Default)]
pub struct Status {
    pub sample: Sample,
    pub caps: Capabilities,
    pub error: Option<String>,
    pub connected: bool,
    hold_until: Option<Instant>,
    continuity: u64,
}
const MAX_AGE: Duration = Duration::from_millis(150);
const M2_RETRY_INTERVAL: Duration = Duration::from_millis(5);
const M2_RETRY_WINDOW: Duration = Duration::from_millis(60);
const M2_RETRY_FAILURES: u8 = 2;

#[cfg(target_os = "linux")]
fn transient_i2c_error(error: &io::Error) -> bool {
    matches!(
        error.raw_os_error(),
        Some(libc::EIO | libc::EREMOTEIO | libc::EAGAIN | libc::EINTR | libc::ENXIO | libc::ETIMEDOUT)
    )
}
#[cfg(not(target_os = "linux"))]
fn transient_i2c_error(_error: &io::Error) -> bool {
    false
}

fn m2_read_backoff(backoff: u64, draining_fifo: &mut bool, result: &io::Result<Sample>, any: bool) -> u64 {
    let discarded_batch = *draining_fifo && result.is_ok();
    *draining_fifo = result.as_ref().is_err_and(|error| {
        error.kind() == io::ErrorKind::WouldBlock && error.raw_os_error().is_none()
    });
    // A 60 Hz FIFO can outfill the 16-word drain once polling backs off. Keep
    // polling through backlog and the first clean drain without publishing them.
    if any || *draining_fifo || discarded_batch { 20 } else { (backoff * 2).min(500) }
}

impl Status {
    fn retained_at(&self, now: Instant) -> bool {
        self.hold_until.is_some_and(|deadline| now < deadline)
    }

    fn orientation(&self, cal: Calibration, now: Instant, permit_hold: bool) -> Option<ImuData> {
        if self.error.is_some() && !(permit_hold && self.retained_at(now)) {
            return None;
        }
        body(self.sample, cal, now)
    }
}
pub fn fresh<const N: usize>(v: Option<Timed<N>>, now: Instant) -> bool {
    v.is_some_and(|x| {
        now.checked_duration_since(x.at)
            .is_some_and(|age| age <= MAX_AGE)
    })
}
/// Apply mounting once, identically for every driver.
pub fn body(s: Sample, c: Calibration, now: Instant) -> Option<ImuData> {
    if !c.confirmed || !fresh(s.quat, now) || !fresh(s.gyro, now) {
        return None;
    }
    let q = normalized(mul(
        s.quat?.value,
        [c.mount[0], -c.mount[1], -c.mount[2], -c.mount[3]],
    ))
    .ok()?;
    let w = s.gyro?.value;
    let gyro = rotate(c.mount, std::array::from_fn(|i| w[i] - c.bias[i]));
    if gyro.iter().any(|v| !v.is_finite()) {
        return None;
    }
    Some(ImuData {
        quat: q,
        gyro,
        gravity: rotate_inverse(q, [0., 0., -1.]),
    })
}
/// Host complementary fusion, sensor frame. Mounting and bias stay in this layer.
pub struct Processor {
    pub sample: Sample,
    config: I2cImuConfig,
    cal: Calibration,
    last: Option<Instant>,
    prev: [f64; 3],
}
fn cross(a: [f64; 3], b: [f64; 3]) -> [f64; 3] {
    [
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    ]
}
impl Processor {
    pub fn new(config: I2cImuConfig, cal: Calibration) -> Self {
        Self {
            sample: Sample::default(),
            config,
            cal,
            last: None,
            prev: [0.; 3],
        }
    }
    pub fn update(&mut self, s: Sample) {
        if let Some(q) = s.quat {
            if let Ok(value) = normalized(q.value) {
                self.sample.quat = Some(Timed { value, ..q });
            }
        }
        if let Some(a) = s.accel {
            if a.value.iter().all(|v| v.is_finite()) {
                self.sample.accel = Some(a);
            }
        }
        if let Some(w) = s.gyro {
            if !w.value.iter().all(|v| v.is_finite()) {
                return;
            }
            self.sample.gyro = Some(w);
            if self.config.fusion != "comp" {
                return;
            }
            let Some(a) = self.sample.accel.filter(|a| fresh(Some(*a), w.at)) else {
                return;
            };
            let dt = self
                .last
                .map(|t| w.at.saturating_duration_since(t).as_secs_f64())
                .unwrap_or(0.);
            self.last = Some(w.at);
            let gyro = std::array::from_fn(|i| w.value[i] - self.cal.bias[i]);
            let r = rotate_inverse(self.cal.mount, self.config.lever_arm);
            let alpha = if dt > 0. && dt < 0.1 {
                std::array::from_fn(|i| (gyro[i] - self.prev[i]) / dt)
            } else {
                [0.; 3]
            };
            self.prev = gyro;
            let cent = cross(gyro, cross(gyro, r));
            let tang = cross(alpha, r);
            let a: [f64; 3] = std::array::from_fn(|i| a.value[i] - cent[i] - tang[i]);
            let mag = a.iter().map(|v| v * v).sum::<f64>().sqrt();
            let trusted = mag > 1e-6 && (mag / 9.80665 - 1.).abs() < self.config.accel_trust_g;
            if self.sample.quat.is_none() || dt >= 0.1 {
                // No invented initial orientation: align measured specific force with world up.
                self.sample.quat = None;
                if !trusted {
                    return;
                }
                let u = a.map(|v| v / mag);
                let q = if u[2] < -0.999999 {
                    [0., 1., 0., 0.]
                } else {
                    match normalized([1. + u[2], u[1], -u[0], 0.]) {
                        Ok(q) => q,
                        Err(_) => return,
                    }
                };
                self.sample.quat = Some(Timed { value: q, at: w.at });
                return;
            }
            if dt <= 0. {
                return;
            }
            let q = self.sample.quat.unwrap().value;
            let correction = if trusted {
                cross(a.map(|v| v / mag), rotate_inverse(q, [0., 0., 1.]))
            } else {
                [0.; 3]
            };
            let rate: [f64; 3] =
                std::array::from_fn(|i| gyro[i] + self.config.g_filter_k * correction[i] / dt);
            let dq = mul(q, [0., rate[0], rate[1], rate[2]]);
            if let Ok(value) = normalized(std::array::from_fn(|i| q[i] + 0.5 * dt * dq[i])) {
                self.sample.quat = Some(Timed { value, at: w.at });
            }
        }
    }
}

#[derive(Default)]
struct M2ReadRecovery {
    last_valid: Sample,
    error: Option<String>,
    hold_until: Option<Instant>,
    failures: u8,
    continuity: u64,
    broken: bool,
}

impl M2ReadRecovery {
    fn mark_break(&mut self) {
        if !self.broken && self.last_valid.quat.is_some() {
            self.continuity = self.continuity.wrapping_add(1);
            self.broken = true;
        }
    }

    fn update(
        &mut self,
        processor: &mut Processor,
        result: io::Result<Sample>,
        caps: Capabilities,
        now: Instant,
    ) -> Status {
        // Keep the break visible even when a new valid pair arrives before the
        // next control tick or the adapter returns only after the deadline.
        let expired = self.last_valid.quat.zip(self.last_valid.gyro)
            .is_some_and(|(q, w)| now > q.at.min(w.at) + MAX_AGE);
        if expired || self.hold_until.is_some_and(|deadline| now >= deadline) {
            self.mark_break();
        }
        match result {
            Ok(sample) => {
                processor.update(sample);
                if body(processor.sample, processor.cal, now).is_some() {
                    self.last_valid = processor.sample;
                    self.error = None;
                    self.hold_until = None;
                    self.failures = 0;
                    self.broken = false;
                }
            }
            Err(error) => {
                // The next orientation must be rebuilt from reports after this failure.
                // In particular, new gyro data cannot make a previously published quaternion valid.
                processor.sample = Sample::default();
                processor.last = None;
                processor.prev = [0.; 3];
                let transient = transient_i2c_error(&error);
                if self.error.is_none() && transient {
                    self.hold_until = self.last_valid.quat.zip(self.last_valid.gyro)
                        .map(|(q, w)| (q.at.min(w.at) + MAX_AGE).min(now + M2_RETRY_WINDOW))
                        .filter(|deadline| now < *deadline);
                }
                self.failures = self.failures.saturating_add(1);
                if !transient || self.failures > M2_RETRY_FAILURES {
                    self.hold_until = None;
                }
                if self.hold_until.is_none() {
                    self.mark_break();
                }
                self.error = Some(error.to_string());
            }
        }
        let mut status = Status {
            sample: processor.sample,
            caps,
            error: self.error.clone(),
            connected: false,
            hold_until: self.hold_until,
            continuity: self.continuity,
        };
        if self.error.is_some() {
            status.sample = self.last_valid;
        }
        status.connected = status.orientation(processor.cal, now, true).is_some();
        status
    }
}

// The worker publishes whole immutable snapshots; control reads never contend
// with a publisher lock or wait for device I/O.
pub struct Reader {
    state: Arc<arc_swap::ArcSwap<Status>>,
    stop: Arc<AtomicBool>,
    worker: Option<thread::JoinHandle<()>>,
    cal: Calibration,
    m2_short_io_retry: bool,
}
impl Reader {
    pub fn start(c: I2cImuConfig, cal: Calibration) -> io::Result<Self> {
        c.validate()?;
        let state = Arc::new(arc_swap::ArcSwap::from_pointee(Status::default()));
        let stop = Arc::new(AtomicBool::new(false));
        let shared = state.clone();
        let quit = stop.clone();
        let retry_lsm = c.retry_lsm_runtime_io();
        let worker = thread::Builder::new()
            .name("imu-reader".into())
            .spawn(move || {
                let mut retry_delay = Duration::from_millis(250);
                let mut init_error = None;
                let mut d = loop {
                    if quit.load(Ordering::Acquire) {
                        return;
                    }
                    match open(&c) {
                        Ok(driver) => {
                            if init_error.is_some() {
                                tracing::info!(model=%c.model, "IMU initialization recovered");
                            }
                            break driver;
                        }
                        Err(error) => {
                            let message = format!("{}: {error}", c.model);
                            if init_error.as_ref() != Some(&message) {
                                tracing::warn!(model=%c.model, %error, "IMU initialization failed; retrying");
                                shared.store(Arc::new(Status {
                                    error: Some(message.clone()),
                                    ..Status::default()
                                }));
                                init_error = Some(message);
                            }
                            thread::park_timeout(retry_delay);
                            retry_delay = (retry_delay * 2).min(Duration::from_secs(2));
                        }
                    }
                };
                let mut p = Processor::new(c, cal);
                let caps = d.capabilities();
                let mut backoff = 20;
                let mut last_error = None;
                let mut recovery = M2ReadRecovery::default();
                let mut last_continuity = 0;
                let mut draining_fifo = false;
                while !quit.load(Ordering::Acquire) {
                    let result = d.read();
                    let now = Instant::now();
                    let any = result.as_ref().is_ok_and(|sample| {
                        sample.quat.is_some() || sample.gyro.is_some() || sample.accel.is_some()
                    });
                    if retry_lsm {
                        backoff = m2_read_backoff(backoff, &mut draining_fifo, &result, any);
                        let status = recovery.update(&mut p, result, caps, now);
                        let retained = status.retained_at(now);
                        if status.error != last_error && let Some(error) = &status.error {
                            tracing::warn!(%error, retained, "M2 IMU read failed");
                        }
                        if status.continuity != last_continuity {
                            tracing::warn!(
                                error = status.error.as_deref(),
                                "M2 IMU orientation continuity lost; existing torque session must end"
                            );
                        }
                        if last_error.is_some() && status.error.is_none() {
                            tracing::info!("M2 IMU read recovered with new orientation and gyro");
                        }
                        last_error = status.error.clone();
                        last_continuity = status.continuity;
                        shared.store(Arc::new(status));
                        thread::park_timeout(if retained { M2_RETRY_INTERVAL } else { Duration::from_millis(backoff) });
                        continue;
                    }
                    let mut status = Status {
                        sample: p.sample,
                        caps,
                        error: None,
                        connected: true,
                        hold_until: None,
                        continuity: 0,
                    };
                    match result {
                        Ok(sample) => {
                            p.update(sample);
                            status.sample = p.sample;
                            let now = Instant::now();
                            status.connected = fresh(p.sample.quat, now)
                                || fresh(p.sample.gyro, now)
                                || fresh(p.sample.accel, now);
                            backoff = if any { 20 } else { (backoff * 2).min(500) };
                        }
                        Err(e) => {
                            status.error = Some(e.to_string());
                            status.connected = false;
                            backoff = if e.kind() == io::ErrorKind::WouldBlock {
                                20
                            } else {
                                (backoff * 2).min(500)
                            };
                        }
                    }
                    if status.error != last_error {
                        if let Some(e) = &status.error {
                            tracing::warn!(error=%e,"IMU read failed");
                        }
                        last_error = status.error.clone();
                    }
                    shared.store(Arc::new(status));
                    // park is interruptible by Drop; no device lock is held during I/O or waiting.
                    thread::park_timeout(Duration::from_millis(backoff));
                }
                let result = d.close();
                let mut status = (**shared.load()).clone();
                status.connected = false;
                status.sample = Sample::default();
                status.hold_until = None;
                if let Err(e) = result {
                    status.error = Some(e.to_string());
                }
                shared.store(Arc::new(status));
            })?;
        Ok(Self {
            state,
            stop,
            worker: Some(worker),
            cal,
            m2_short_io_retry: retry_lsm,
        })
    }
    pub fn status(&self) -> Option<Status> {
        Some((**self.state.load()).clone())
    }
    pub fn read_sample(&self) -> Option<ImuData> {
        self.state.load().orientation(self.cal, Instant::now(), true)
    }
    pub fn fresh(&self) -> bool {
        self.read_sample().is_some()
    }
    pub fn ready(&self) -> bool {
        self.state.load().orientation(self.cal, Instant::now(), false).is_some()
    }
    pub(crate) fn requires_fresh_arm(&self) -> bool {
        self.m2_short_io_retry
    }
    pub(crate) fn arm_generation(&self) -> Option<u64> {
        let status = self.state.load();
        status.orientation(self.cal, Instant::now(), false).map(|_| status.continuity)
    }
    pub(crate) fn sample_during_arm(&self, generation: Option<u64>) -> Option<ImuData> {
        let status = self.state.load();
        if generation.is_some_and(|generation| generation != status.continuity) {
            return None;
        }
        status.orientation(self.cal, Instant::now(), true)
    }
}
impl Drop for Reader {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Release);
        if let Some(t) = self.worker.take() {
            t.thread().unpark();
            let _ = t.join();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn status_publication_does_not_make_a_fresh_sample_unavailable() {
        let now=Instant::now();
        let status=Status { sample:Sample {
            quat:Some(Timed {value:[1.,0.,0.,0.],at:now}),
            gyro:Some(Timed {value:[0.;3],at:now}),accel:None,
        },connected:true,..Status::default() };
        let reader=Reader {state:Arc::new(arc_swap::ArcSwap::from_pointee(status)),stop:Arc::new(AtomicBool::new(false)),
            worker:None,cal:Calibration {mount:[1.,0.,0.,0.],bias:[0.;3],confirmed:true},m2_short_io_retry:false};
        let previous=reader.state.load();
        reader.state.store(Arc::new((**previous).clone()));
        assert!(reader.ready(),"publishing a status must not invalidate fresh IMU data");
        // A held old snapshot must not hide a newly published device error.
        let mut failed=(**previous).clone();failed.error=Some("read failed".into());
        reader.state.store(Arc::new(failed));assert!(!reader.ready());
        reader.state.store(Arc::new((**previous).clone()));assert!(reader.ready());
        let mut stale=(**previous).clone();
        stale.sample.quat.as_mut().unwrap().at=now-Duration::from_millis(151);
        reader.state.store(Arc::new(stale));assert!(!reader.ready());
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn m2_fifo_backlog_drains_without_exponential_backoff() {
        let mut backoff = 40;
        let mut draining_fifo = false;
        let mut pending = 120;
        for _ in 0..12 {
            if pending <= 16 {
                break;
            }
            let overloaded = Err(io::Error::new(io::ErrorKind::WouldBlock,
                "LSM FIFO backlog; draining stale samples"));
            backoff = m2_read_backoff(backoff, &mut draining_fifo, &overloaded, false);
            assert_eq!(backoff, 20, "backlog must drain at the normal polling rate");
            // The chip produces 60 words/s and pops at most 16 each poll.
            pending = pending - 16 + (60 * backoff).div_ceil(1000);
        }
        assert!(pending <= 16, "FIFO should reach the one-batch drain threshold");
        let empty = Ok(Sample::default());
        backoff = m2_read_backoff(backoff, &mut draining_fifo, &empty, false);
        assert_eq!(backoff, 20, "discarding the quarantine batch keeps normal polling");
        backoff = m2_read_backoff(backoff, &mut draining_fifo, &empty, false);
        assert_eq!(backoff, 40, "ordinary empty polls still back off");
        let eagain = Err(io::Error::from_raw_os_error(libc::EAGAIN));
        assert_eq!(eagain.as_ref().unwrap_err().kind(), io::ErrorKind::WouldBlock);
        backoff = m2_read_backoff(backoff, &mut draining_fifo, &eagain, false);
        assert_eq!(backoff, 80, "a real adapter error with the same kind still backs off");
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn m2_retry_preserves_age_and_requires_a_new_orientation_pair() {
        let at = Instant::now();
        let cal = Calibration { mount: [1., 0., 0., 0.], bias: [0.; 3], confirmed: true };
        let mut p = Processor::new(config("sflp"), cal);
        let mut recovery = M2ReadRecovery::default();
        let caps = Capabilities::default();
        let transient = || Err(io::Error::from_raw_os_error(libc::EREMOTEIO));
        let missing = recovery.update(&mut p, transient(), caps, at);
        assert!(missing.orientation(cal, at, true).is_none());
        assert!(missing.hold_until.is_none(), "startup cannot enter a grace window");

        let initial = Sample {
            quat: Some(Timed { value: [1., 0., 0., 0.], at }),
            gyro: Some(Timed { value: [0.; 3], at }),
            accel: None,
        };
        assert!(recovery.update(&mut p, Ok(initial), caps, at).orientation(cal, at, false).is_some());
        let failure_at = at + Duration::from_millis(120);
        let held = recovery.update(&mut p, transient(), caps, failure_at);
        assert_eq!(held.sample.quat.unwrap().at, at);
        assert_eq!(held.sample.gyro.unwrap().at, at);
        assert_eq!(held.continuity, 0);
        assert!(held.orientation(cal, failure_at, true).is_some());
        assert!(held.orientation(cal, failure_at, false).is_none(), "cannot arm from a grace sample");
        assert!(held.orientation(cal, at + Duration::from_millis(151), true).is_none());

        let gyro_at = failure_at + M2_RETRY_INTERVAL;
        let only_gyro = Sample { gyro: Some(Timed { value: [1.; 3], at: gyro_at }), ..Sample::default() };
        let still_held = recovery.update(&mut p, Ok(only_gyro), caps, gyro_at);
        assert_eq!(still_held.sample.gyro.unwrap().at, at);
        assert!(still_held.orientation(cal, gyro_at, false).is_none());
        let quat_at = gyro_at + M2_RETRY_INTERVAL;
        let only_quat = Sample { quat: Some(Timed { value: [1., 0., 0., 0.], at: quat_at }), ..Sample::default() };
        let recovered = recovery.update(&mut p, Ok(only_quat), caps, quat_at);
        assert_eq!(recovered.sample.quat.unwrap().at, quat_at);
        assert_eq!(recovered.sample.gyro.unwrap().at, gyro_at);
        assert_eq!(recovered.continuity, held.continuity);
        assert!(recovered.orientation(cal, quat_at, false).is_some());
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn m2_retry_expires_and_never_masks_invalid_data_or_continuous_io_errors() {
        let at = Instant::now();
        let cal = Calibration { mount: [1., 0., 0., 0.], bias: [0.; 3], confirmed: true };
        let mut p = Processor::new(config("sflp"), cal);
        let mut recovery = M2ReadRecovery::default();
        let caps = Capabilities::default();
        let valid_pair = Sample {
            quat: Some(Timed { value: [1., 0., 0., 0.], at }),
            gyro: Some(Timed { value: [0.; 3], at }),
            accel: None,
        };
        let transient = || Err(io::Error::from_raw_os_error(libc::EIO));
        recovery.update(&mut p, Ok(valid_pair), caps, at);
        let held = recovery.update(&mut p, transient(), caps, at);
        assert!(held.orientation(cal, at + M2_RETRY_WINDOW, true).is_none());
        recovery.update(&mut p, Ok(Sample::default()), caps, at + M2_RETRY_INTERVAL);
        assert!(recovery.update(&mut p, transient(), caps, at).orientation(cal, at, true).is_some());
        assert!(recovery.update(&mut p, transient(), caps, at).orientation(cal, at, true).is_none());
        recovery.update(&mut p, Ok(valid_pair), caps, at);
        let invalid = Err(io::Error::new(io::ErrorKind::InvalidData, "invalid SFLP quaternion"));
        assert!(recovery.update(&mut p, invalid, caps, at).orientation(cal, at, true).is_none());
        assert!(recovery.update(&mut p, transient(), caps, at).orientation(cal, at, true).is_none());
        assert!(!transient_i2c_error(&io::Error::from(io::ErrorKind::WouldBlock)), "FIFO backlog is not an I/O retry");
        assert!(!transient_i2c_error(&io::Error::from(io::ErrorKind::UnexpectedEof)), "short transfer is not retried in place");
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn m2_armed_session_detects_a_timeout_hidden_by_an_immediate_recovery() {
        let at = Instant::now();
        let cal = Calibration { mount: [1., 0., 0., 0.], bias: [0.; 3], confirmed: true };
        let pair = |at| Sample {
            quat: Some(Timed { value: [1., 0., 0., 0.], at }),
            gyro: Some(Timed { value: [0.; 3], at }),
            accel: None,
        };
        let mut p = Processor::new(config("sflp"), cal);
        let mut recovery = M2ReadRecovery::default();
        let caps = Capabilities::default();
        let initial = recovery.update(&mut p, Ok(pair(at)), caps, at);
        let generation = initial.continuity;
        let failed = recovery.update(&mut p, Err(io::Error::from_raw_os_error(libc::EIO)), caps, at);
        assert_eq!(failed.continuity, generation);
        let after_window = at + M2_RETRY_WINDOW;
        let recovered = recovery.update(&mut p, Ok(pair(after_window)), caps, after_window);
        assert!(recovered.orientation(cal, after_window, false).is_some());
        assert_ne!(recovered.continuity, generation, "a late valid orientation cannot restore the current torque session");
    }

    fn vec<const N: usize>(v: &serde_json::Value) -> [f64; N] {
        std::array::from_fn(|i| v[i].as_f64().unwrap())
    }
    fn near(a: &[f64], b: &[f64]) {
        for (x, y) in a.iter().zip(b) {
            assert!((x - y).abs() < 1e-8, "{a:?} != {b:?}");
        }
    }
    fn config(mode: &str) -> I2cImuConfig {
        I2cImuConfig {
            model: "lsm6dsv16x".into(),
            dev: "/dev/i2c-2".into(),
            addr: 0x6b,
            fusion: mode.into(),
            lever_arm: [0.; 3],
            g_filter_k: 0.05,
            accel_trust_g: 0.3,
            m2_short_io_retry: false,
        }
    }
    #[test]
    fn shared_contract_vectors() {
        let fixtures: serde_json::Value =
            serde_json::from_str(include_str!("imu_contract_vectors.json")).unwrap();
        let now = Instant::now();
        for v in fixtures["transforms"].as_array().unwrap() {
            let cal = Calibration {
                mount: vec(&v["mount"]),
                bias: vec(&v["bias"]),
                confirmed: true,
            };
            let s = Sample {
                quat: Some(Timed {
                    value: vec(&v["quat"]),
                    at: now,
                }),
                gyro: Some(Timed {
                    value: vec(&v["gyro"]),
                    at: now,
                }),
                accel: None,
            };
            let b = body(s, cal, now).unwrap();
            near(&b.quat, &vec::<4>(&v["body_quat"]));
            near(&b.gyro, &vec::<3>(&v["body_gyro"]));
            near(&b.gravity, &vec::<3>(&v["gravity"]));
        }
    }
    #[test]
    fn timestamps_missing_stale_and_unconfirmed() {
        let now = Instant::now();
        let cal = Calibration {
            mount: [1., 0., 0., 0.],
            bias: [0.; 3],
            confirmed: true,
        };
        let mut s = Sample {
            quat: Some(Timed {
                value: [1., 0., 0., 0.],
                at: now,
            }),
            gyro: None,
            accel: None,
        };
        assert!(body(s, cal, now).is_none());
        s.gyro = Some(Timed {
            value: [0.; 3],
            at: now - Duration::from_millis(151),
        });
        assert!(body(s, cal, now).is_none());
        s.gyro.as_mut().unwrap().at = now;
        assert!(body(s, cal, now).is_some());
        assert!(body(s, cal, now + Duration::from_millis(151)).is_none());
        assert!(
            body(
                s,
                Calibration {
                    confirmed: false,
                    ..cal
                },
                now
            )
            .is_none()
        );
        assert!(!fresh(s.quat, now - Duration::from_millis(1)));
        let mut p = Processor::new(config("sflp"), cal);
        p.update(s);
        p.update(Sample {
            gyro: Some(Timed {
                value: [1.; 3],
                at: now + Duration::from_millis(200),
            }),
            ..Sample::default()
        });
        assert_eq!(p.sample.quat.unwrap().at, now);
    }
    #[test]
    fn calibration_model_isolation_and_legacy() {
        let old = serde_json::json!({"imu":{"mount":[1,0,0,0],"gyro_bias":[0,0,0]}});
        assert!(
            Calibration::from_profile(&old, "lsm6dsv16x")
                .unwrap()
                .confirmed
        );
        assert!(!Calibration::from_profile(&old, "bno085").unwrap().confirmed);
        let tagged = serde_json::json!({"imu":{"model":"bno085","frame":"wrong","mount":[1,0,0,0],"gyro_bias":[0,0,0]}});
        assert!(Calibration::from_profile(&tagged, "bno085").is_err());
    }
    #[test]
    fn complementary_uses_measured_tilt_and_si_units() {
        let fixtures: serde_json::Value =
            serde_json::from_str(include_str!("imu_contract_vectors.json")).unwrap();
        let v = &fixtures["comp"];
        let now = Instant::now();
        let cal = Calibration {
            mount: [1., 0., 0., 0.],
            bias: [0.; 3],
            confirmed: true,
        };
        let mut p = Processor::new(config("comp"), cal);
        assert!(p.sample.quat.is_none());
        p.update(Sample {
            gyro: Some(Timed {
                value: vec(&v["gyro"]),
                at: now,
            }),
            accel: Some(Timed {
                value: vec(&v["accel"]),
                at: now,
            }),
            quat: None,
        });
        near(&p.sample.quat.unwrap().value, &vec::<4>(&v["quat"]));
        near(
            &body(p.sample, cal, now).unwrap().gravity,
            &vec::<3>(&v["gravity"]),
        );
        let at = now + Duration::from_secs(1);
        p.update(Sample {
            gyro: Some(Timed { value: [0.; 3], at }),
            ..Sample::default()
        });
        assert_eq!(p.sample.quat.unwrap().at, now);
    }
    #[test]
    fn bad_model_or_fusion_is_rejected_before_io() {
        let mut c = config("game_rv");
        assert!(c.validate().is_err());
        c.model = "bno085".into();
        c.addr = 0x4b;
        assert!(c.validate().is_ok());
        c.fusion = "sflp".into();
        assert!(c.validate().is_err());
    }
    #[test]
    fn reader_failure_closes_and_does_not_report_ready() {
        let mut c = config("sflp");
        c.dev = "/dev/i2c-no-such-device".into();
        let reader = Reader::start(
            c,
            Calibration {
                mount: [1., 0., 0., 0.],
                bias: [0.; 3],
                confirmed: true,
            },
        )
        .unwrap();
        for _ in 0..50 {
            if reader.status().is_some_and(|s| s.error.is_some()) {
                break;
            }
            thread::sleep(Duration::from_millis(2));
        }
        assert!(!reader.ready());
        assert!(reader.status().unwrap().error.is_some());
        drop(reader);
    }
}
