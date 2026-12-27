//! Lushanpi Lite UART1, expansion-board DE on GPIO20. No GPIO numbers from UAPI clients.
use std::fs::{self, File};
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, RawFd};
use std::path::Path;
use std::time::{Duration, Instant};

const WIFI_PS: &str = "/proc/net/rtl8189fs/wlan0/ps_info";
const MODEL: &[u8] = b"K230D CanMV Lushanpi Lite\0";
const UART: &str = "/sys/class/tty/ttyS1/device";
const TX_ENABLE: u32 = 20;

// GPIO character-device v1 ABI in the Lite 6.6 kernel.
#[repr(C)]
struct Request {
    offsets: [u32; 64],
    flags: u32,
    defaults: [u8; 64],
    consumer: [u8; 32],
    lines: u32,
    fd: i32,
}
const _: () = assert!(size_of::<Request>() == 364);
const GET_LINE: u32 = 0xc16cb403;
const SET_VALUES: u32 = 0xc040b409;
const SET_CONFIG: u32 = 0xc054b40a;
const GET_LSR: u32 = 0x5459;
const TEMT: i32 = 1;

// Each caller supplies the matching fixed-size kernel ABI object.
unsafe fn ioctl<T>(fd: RawFd, op: u32, arg: &mut T) -> io::Result<()> {
    loop {
        // SAFETY: arg is a live, writable object of the size specified by op.
        if unsafe { libc::ioctl(fd, op as _, arg as *mut T) } >= 0 {
            return Ok(());
        }
        let e = io::Error::last_os_error();
        if e.kind() != io::ErrorKind::Interrupted {
            return Err(e);
        }
    }
}

pub(crate) fn verify(port: &str) -> io::Result<()> {
    if port != "/dev/ttyS1"
        || fs::read("/proc/device-tree/model")? != MODEL
        || !fs::canonicalize(UART)?.ends_with("91401000.serial")
        || !fs::canonicalize("/sys/bus/gpio/devices/gpiochip0")?.ends_with("9140b000.gpio/gpiochip0")
    {
        return Err(io::Error::other("expected K230D Lite UART1 and GPIO bank 0"));
    }
    Ok(())
}

// The optional Lite driver owns GPIO20 while open. It provides the same
// direction ioctl for ordinary writes and handles short read requests
// atomically, including the transition back to receive.
struct Direction {
    line: File,
    kernel_turnaround: bool,
}

impl Direction {
    fn claim() -> io::Result<Self> {
        match File::options().write(true).open("/dev/easyduck-uart1") {
            Ok(line) => return Ok(Self { line, kernel_turnaround: true }),
            Err(e) if e.kind() == io::ErrorKind::NotFound => {}
            Err(e) => return Err(e),
        }
        let chip = File::open("/dev/gpiochip0")?;
        let mut req = Request {
            offsets: [0; 64], flags: 2, defaults: [0; 64],
            consumer: [0; 32], lines: 1, fd: -1,
        };
        req.offsets[0] = TX_ENABLE;
        req.consumer[..9].copy_from_slice(b"robotd-de");
        // SAFETY: Request matches gpiohandle_request. Claim atomically in receive mode.
        unsafe { ioctl(chip.as_raw_fd(), GET_LINE, &mut req)? };
        if req.fd < 0 {
            return Err(io::Error::other("GPIO20 request returned no handle"));
        }
        // SAFETY: successful GET_LINE returns a new, uniquely owned descriptor.
        Ok(Self { line: unsafe { File::from_raw_fd(req.fd) }, kernel_turnaround: false })
    }

    fn set(&self, sending: bool) -> io::Result<()> {
        let mut values = [0u8; 64];
        values[0] = u8::from(sending);
        // SAFETY: gpiohandle_data is 64 bytes.
        unsafe { ioctl(self.line.as_raw_fd(), SET_VALUES, &mut values) }
    }
}

impl Drop for Direction {
    fn drop(&mut self) {
        if self.kernel_turnaround {
            return; // Driver releases DE to receive and then input on close.
        }
        let _ = self.set(false);
        let mut cfg = [0u32; 21];
        cfg[0] = 1; // Input, expansion board pull-down selects receive.
        // SAFETY: gpiohandle_config consists of flags, 64 values and 4 padding words.
        if let Err(e) = unsafe { ioctl(self.line.as_raw_fd(), SET_CONFIG, &mut cfg) } {
            tracing::warn!(error=%e, "could not release GPIO20 to input");
        }
    }
}

fn ips_mode(info: &str) -> Option<&str> {
    info.lines().find_map(|s| s.trim().strip_prefix("IPS mode: "))
}

// Keep the unassociated SDIO card awake. Do not stop scans, touch LPS or change
// an administrator's non-default mode. The process that acquired DE owns the lease.
struct WifiAwake;

impl WifiAwake {
    fn acquire() -> io::Result<Option<Self>> {
        if !Path::new(WIFI_PS).try_exists()? {
            return Ok(None);
        }
        if ips_mode(&fs::read_to_string(WIFI_PS)?) != Some("Card Disable")
            || fs::read_to_string("/sys/module/8189fs/parameters/rtw_ips_mode")?.trim() != "1"
        {
            return Ok(None);
        }
        fs::write(WIFI_PS, b"2 0\n")?;
        let lease = Self;
        if ips_mode(&fs::read_to_string(WIFI_PS)?) != Some("NO IPS") {
            return Err(io::Error::other("RTL8189FS did not disable idle power saving"));
        }
        Ok(Some(lease))
    }
}

impl Drop for WifiAwake {
    fn drop(&mut self) {
        // Do not overwrite a new mode set by another process during our session.
        if let Ok(info) = fs::read_to_string(WIFI_PS) {
            if ips_mode(&info) != Some("NO IPS") {
                return;
            }
        }
        if let Err(e) = fs::write(WIFI_PS, b"2 1\n") {
            tracing::warn!(error=%e, "could not restore RTL8189FS idle power saving");
        }
    }
}

pub(crate) struct Board {
    de: Direction,
    _wifi: Option<WifiAwake>,
}

fn empty(fd: RawFd) -> io::Result<bool> {
    let mut status = 0i32;
    // SAFETY: TIOCSERGETLSR writes a single int.
    unsafe { ioctl(fd, GET_LSR, &mut status)? };
    Ok(status & TEMT != 0)
}

// The calling thread can be preempted between reading LSR and reading
// the clock. Check LSR once at the deadline before declaring a stuck UART.
// The return value reports whether the deadline sample was needed.
fn wait_empty(mut poll: impl FnMut() -> io::Result<bool>, expired: impl Fn() -> bool) -> io::Result<bool> {
    while !poll()? {
        if expired() {
            return if poll()? {
                Ok(true)
            } else {
                Err(io::Error::new(io::ErrorKind::TimedOut, "UART1 shift register busy"))
            };
        }
    }
    Ok(false)
}

fn send(fd: RawFd, bytes: &[u8]) -> io::Result<bool> {
    // One nonblocking write per frame. Never retransmit an incomplete command.
    // SAFETY: the slice is valid for the duration of write.
    let n = unsafe { libc::write(fd, bytes.as_ptr().cast(), bytes.len()) };
    if n < 0 {
        return Err(io::Error::last_os_error());
    }
    let start = Instant::now();
    let checked = wait_empty(|| empty(fd), || start.elapsed() >= Duration::from_millis(2))?;
    if n as usize != bytes.len() {
        return Err(io::Error::new(io::ErrorKind::WriteZero, "partial UART1 frame"));
    }
    Ok(checked)
}

fn with_direction(set: impl Fn(bool) -> io::Result<()>, write: impl FnOnce() -> io::Result<()>) -> io::Result<()> {
    set(true)?;
    let result = write();
    set(false)?;
    result
}

impl Board {
    pub(crate) fn open(tty: &serialport::TTYPort) -> io::Result<Self> {
        let fd = tty.as_raw_fd();
        let mut modem = 0i32;
        // SAFETY: TIOCMGET returns the modem flags as an int.
        unsafe { ioctl(fd, libc::TIOCMGET as u32, &mut modem)? };
        if modem & 0x8000 != 0 {
            return Err(io::Error::other("UART1 internal loopback enabled"));
        }
        if !empty(fd)? {
            return Err(io::Error::other("UART1 not idle"));
        }
        // SAFETY: descriptor is borrowed from this live TTYPort.
        let flags = unsafe { libc::fcntl(fd, libc::F_GETFL) };
        if flags < 0 || unsafe { libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK) } < 0 {
            return Err(io::Error::last_os_error());
        }
        let de = Direction::claim()?;
        let wifi = WifiAwake::acquire()?;
        Ok(Self { de, _wifi: wifi })
    }

    pub(crate) fn transmit(&self, tty: &serialport::TTYPort, frame: &[u8]) -> io::Result<()> {
        if self.de.kernel_turnaround && matches!((frame.len(), frame.get(4)), (8, Some(2)) | (23, Some(0x82))) {
            use std::io::Write;
            // Never retry a short write or fall back after a failed transmission.
            return match (&self.de.line).write(frame)? {
                n if n == frame.len() => Ok(()),
                _ => Err(io::Error::new(io::ErrorKind::WriteZero, "partial UART1 read request")),
            };
        }
        with_direction(|tx| self.de.set(tx), || send(tty.as_raw_fd(), frame).map(|_| ()))
    }

    // Exercise the real UART drain at the position frame length with the
    // expansion board held in receive mode. 0x55 cannot start an SCS packet.
    pub(crate) fn probe_drain(&self, tty: &serialport::TTYPort) -> io::Result<bool> {
        self.de.set(false)?;
        send(tty.as_raw_fd(), &[0x55; 8 + 3 * crate::NUM_JOINTS])
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::RefCell;

    #[test]
    fn receive_restored_even_on_transmit_failure() {
        for fail in [false, true] {
            let levels = RefCell::new(Vec::new());
            let result = with_direction(
                |on| { levels.borrow_mut().push(on); Ok(()) },
                || {
                    assert_eq!(*levels.borrow(), [true]);
                    if fail {Err(io::Error::other("timeout"))} else {Ok(())}
                });
            assert_eq!(result.is_err(), fail);
            assert_eq!(*levels.borrow(), [true, false]);
        }
    }

    #[test]
    fn drain_rechecks_after_preemption_without_retransmitting() {
        let mut samples = [false, true].into_iter();
        assert!(wait_empty(|| Ok(samples.next().unwrap()), || true).unwrap());
        let mut samples = [false, false, true].into_iter();
        assert_eq!(wait_empty(|| Ok(samples.next().unwrap()), || true).unwrap_err().kind(),
                   io::ErrorKind::TimedOut);
        assert_eq!(samples.len(), 1);
        let mut samples = [false, true].into_iter();
        assert!(!wait_empty(|| Ok(samples.next().unwrap()), || false).unwrap());
        let mut samples = [Ok(false), Err(io::Error::other("UART error"))].into_iter();
        assert!(wait_empty(|| samples.next().unwrap(), || true).is_err());
    }

    #[test]
    fn wrong_tty_is_rejected_before_gpio_access() {
        assert!(verify("/dev/ttyS0").is_err());
    }

    #[test]
    fn failed_direction_never_transmits() {
        assert!(with_direction(|_| Err(io::Error::other("busy")), || panic!()).is_err());
    }

    #[test]
    fn power_mode_ignores_other_fields() {
        assert_eq!(ips_mode(" LPS mode: MAX\n IPS mode: Card Disable\n"), Some("Card Disable"));
        assert_eq!(ips_mode(" IPS mode: NO IPS\n"), Some("NO IPS"));
        assert_eq!(ips_mode(" LPS mode: Card Disable\n"), None);
    }
}
