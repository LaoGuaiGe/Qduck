struct FailingPowerIo {
    inner:FakeIo, fail_arm:bool, fail_write:bool, arm_attempts:usize, write_attempts:usize,
}
impl RobotIo for FailingPowerIo {
    fn read(&mut self)->duck_control::io::Result<duck_control::Sensors>{self.inner.read()}
    fn set_gain(&mut self,kp:u16)->duck_control::io::Result<()>{self.inner.set_gain(kp)}
    fn set_joint_gain(&mut self,j:usize,kp:u16)->duck_control::io::Result<()>{self.inner.set_joint_gain(j,kp)}
    fn slow_sensors(&mut self)->duck_control::io::Result<duck_control::SlowSensors>{self.inner.slow_sensors()}
    fn set_torque(&mut self,on:bool)->duck_control::io::Result<()> {
        if on {self.arm_attempts+=1;}
        if on && self.fail_arm {
            self.inner.set_torque(false)?;
            return Err(duck_control::io::IoError::Bus("simulated verified arm failure".into()));
        }
        self.inner.set_torque(on)
    }
    fn write(&mut self,t:&duck_control::JointTargets)->duck_control::io::Result<()> {
        self.write_attempts+=1;
        if self.fail_write {
            // Match the SCS driver's fail-closed behavior, then test the service's reaction.
            self.inner.set_torque(false)?;
            return Err(duck_control::io::IoError::Bus("simulated output failure".into()));
        }
        self.inner.write(t)
    }
}
#[tokio::test]
async fn motor_output_failure_disables_request_and_never_rearms_itself() {
    let io=FailingPowerIo{inner:FakeIo::at(DEFAULT_POSITION).frozen(),fail_arm:false,fail_write:true,arm_attempts:0,write_attempts:0};
    let state=Arc::new(RobotState::new(&Params::default(),false,false));
    let intents=Arc::new(Intents::new());intents.set_enabled(true);intents.request_init(Some(Duration::from_millis(20)));
    let (tx,rx)=std::sync::mpsc::channel();let s=state.clone();let requests=intents.clone();
    let handle=tokio::spawn(async move {
        let mut io=io;control_loop_probe_with(&mut io,s,requests,Duration::from_millis(2)).await;
        tx.send((io.arm_attempts,io.write_attempts,io.inner.torque)).unwrap();
    });
    for _ in 0..200 {
        if state.ticks.load(Ordering::Relaxed)>=15 {break;}
        tokio::time::sleep(Duration::from_millis(2)).await;
    }
    state.shutdown.store(true,Ordering::Relaxed);handle.await.unwrap();
    assert_eq!(rx.recv().unwrap(),(1,1,Some(false)));
    assert!(!intents.snapshot().enabled);assert!(!state.homed.load(Ordering::Relaxed));
}
#[tokio::test]
async fn arm_failure_clears_enable_and_leaves_no_target_writes() {
    let io=FailingPowerIo{inner:FakeIo::at(DEFAULT_POSITION).frozen(),fail_arm:true,fail_write:false,arm_attempts:0,write_attempts:0};
    let state=Arc::new(RobotState::new(&Params::default(),false,false));
    let intents=Arc::new(Intents::new());intents.set_enabled(true);intents.request_init(None);
    let (tx,rx)=std::sync::mpsc::channel();let s=state.clone();let requests=intents.clone();
    let handle=tokio::spawn(async move {
        let mut io=io;control_loop_probe_with(&mut io,s,requests,Duration::from_millis(2)).await;
        tx.send((io.arm_attempts,io.write_attempts,io.inner.torque)).unwrap();
    });
    for _ in 0..200 {
        if state.ticks.load(Ordering::Relaxed)>=15 {break;}
        tokio::time::sleep(Duration::from_millis(2)).await;
    }
    state.shutdown.store(true,Ordering::Relaxed);handle.await.unwrap();
    assert_eq!(rx.recv().unwrap(),(1,0,Some(false)));assert!(!intents.snapshot().enabled);
}

#[tokio::test(start_paused = true)]
async fn m2_feedback_loss_reports_reason_even_without_a_new_joint_frame() {
    struct LostFeedback {
        inner: FakeIo,
        lost: bool,
        torque: Arc<std::sync::Mutex<Vec<bool>>>,
    }
    impl RobotIo for LostFeedback {
        fn read(&mut self) -> duck_control::io::Result<duck_control::Sensors> {
            if self.lost {
                return Err(duck_control::io::IoError::Simulated);
            }
            self.inner.read()
        }
        fn write(&mut self, targets: &duck_control::JointTargets) -> duck_control::io::Result<()> {
            self.inner.write(targets)
        }
        fn set_gain(&mut self, kp: u16) -> duck_control::io::Result<()> {
            self.inner.set_gain(kp)
        }
        fn set_joint_gain(&mut self, joint: usize, kp: u16) -> duck_control::io::Result<()> {
            self.inner.set_joint_gain(joint, kp)
        }
        fn slow_sensors(&mut self) -> duck_control::io::Result<duck_control::SlowSensors> {
            self.inner.slow_sensors()
        }
        fn set_torque(&mut self, on: bool) -> duck_control::io::Result<()> {
            self.lost |= on;
            self.torque.lock().unwrap().push(on);
            self.inner.set_torque(on)
        }
    }

    let mut params = Params::default();
    params.control.strict_feedback = true;
    params.policy.enabled = false;
    let state = Arc::new(RobotState::new(&params, false, false));
    let intents = Arc::new(Intents::new());
    intents.request_init(None);
    let torque = Arc::new(std::sync::Mutex::new(Vec::new()));
    let io = LostFeedback {
        inner: FakeIo::at(DEFAULT_POSITION),
        lost: false,
        torque: torque.clone(),
    };
    let worker = tokio::spawn(control_loop(
        io, state.clone(), intents.clone(), params, Duration::from_millis(20), Arc::new(|| {}),
    ));
    tokio::time::timeout(Duration::from_secs(1), async {
        while !torque.lock().unwrap().ends_with(&[true, false]) {
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
    }).await.unwrap();
    let response = dispatch(&state, &intents, proto::Id::Number(1), &proto::Call::RobotHealth);
    let health = serde_json::to_value(response).unwrap();
    let reason = health["result"]["torque_off_reason"].as_str().unwrap();
    assert!(reason.starts_with("m2:feedback:"), "{reason}");
    state.shutdown.store(true, Ordering::Relaxed);
    worker.await.unwrap();
    assert_eq!(&*torque.lock().unwrap(), &[true, false]);
}

#[test]
fn k230d_only_skips_one_late_tick_before_two_periods() {
    let period = Duration::from_millis(20);
    for (ms, allowed) in [(19, false), (20, true), (39, true), (40, false), (60, false)] {
        let elapsed = Duration::from_millis(ms);
        assert_eq!(skip_late_tick(elapsed, period, false), allowed);
        assert!(!skip_late_tick(elapsed, period, true));
    }
}

#[test]
fn k230d_pose_timing_handles_early_exit_without_enabling_output() {
    let state = RobotState::new(&Params::default(), false, false);
    for (stage, output) in [("output", None), ("transmit", Some(Duration::from_micros(40)))] {
        let tick = Instant::now();
        drop(PoseTick {
            state: &state, tick, stage, output, before: None,
            read: Duration::from_micros(10),
            enter: Duration::from_micros(20),
            request: Duration::from_micros(30),
        });
        let pose = state.last_pose.load_full().unwrap();
        assert_eq!((pose.read_us, pose.enter_us, pose.request_us), (10, 20, 30));
        assert_eq!(pose.output_us, output.map(|d| d.as_micros() as u64));
        assert_eq!(pose.stage, stage);
        assert!(pose.cpu_us.is_none());
        assert!(state.last_overrun.load().is_none());
    }
}
