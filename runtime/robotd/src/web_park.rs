//! A web link loss may park an already powered robot. Only the loop has
//! fresh joint feedback and can confirm a completed sit.
use std::time::{Duration, Instant};

#[derive(Default)]
pub struct LinkLoss {
    active: bool,
}

impl LinkLoss {
    pub fn update(&mut self, lost: bool, powered: bool, pad_controls: bool, release_requested: bool) -> bool {
        self.active = powered && !pad_controls && !release_requested && (self.active || lost);
        self.active
    }
}

#[derive(Default)]
pub struct SitTimer {
    started: Option<Instant>,
    settled: Option<Instant>,
}

impl SitTimer {
    pub fn release(&mut self, now: Instant, available: bool, seated: bool) -> bool {
        let elapsed = now.duration_since(*self.started.get_or_insert(now));
        if !available || elapsed >= Duration::from_secs(6) {
            return true;
        }
        if elapsed < Duration::from_secs(2) || !seated {
            self.settled = None;
            return false;
        }
        now.duration_since(*self.settled.get_or_insert(now)) >= Duration::from_millis(500)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sit_must_settle_continuously_after_the_minimum_time() {
        let mut sit = SitTimer::default();
        let t = Instant::now();
        for (ms, seated) in [(0, true), (1999, true), (2000, true), (2499, false),
                             (2600, true), (3099, true)] {
            assert!(!sit.release(t + Duration::from_millis(ms), true, seated));
        }
        assert!(sit.release(t + Duration::from_millis(3100), true, true));
    }

    #[test]
    fn fault_and_deadline_do_not_wait_for_a_seat() {
        let t = Instant::now();
        assert!(SitTimer::default().release(t, false, false));
        let mut sit = SitTimer::default();
        assert!(!sit.release(t, true, false));
        assert!(!sit.release(t + Duration::from_millis(5999), true, false));
        assert!(sit.release(t + Duration::from_secs(6), true, true));
    }

    #[test]
    fn link_loss_never_arms_and_yields_to_pad_or_emergency_release() {
        let mut park = LinkLoss::default();
        assert!(!park.update(true, false, false, false));
        assert!(!park.update(false, true, false, false));
        assert!(park.update(true, true, false, false));
        assert!(park.update(false, true, false, false));
        assert!(!park.update(false, true, true, false));
        assert!(park.update(true, true, false, false));
        assert!(!park.update(false, true, false, true));
    }
}
