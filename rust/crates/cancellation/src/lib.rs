//! One invocation per CLI/engine process. Signal handlers only latch a flag.
use std::io;
use std::path::PathBuf;
use std::sync::OnceLock;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

static STOP: AtomicBool = AtomicBool::new(false);
static MARKER: OnceLock<PathBuf> = OnceLock::new();

/// Leave time for Actions to collect the journal before it escalates to SIGTERM.
pub fn timeout() -> io::Result<Option<Duration>> {
    match std::env::var("ANVIL_CANCEL_TIMEOUT_MS") {
        Ok(value) => value
            .parse::<u32>()
            .map(|ms| (ms != 0).then(|| Duration::from_millis(ms.into())))
            .map_err(|_| io::Error::other("ANVIL_CANCEL_TIMEOUT_MS must be an unsigned integer")),
        Err(std::env::VarError::NotPresent) => Ok((std::env::var("GITHUB_ACTIONS").as_deref()
            == Ok("true"))
        .then_some(Duration::from_secs(6))),
        Err(error) => Err(io::Error::other(error)),
    }
}

pub fn expired(marker: &std::path::Path) -> ! {
    // Never publish a complete summary for an unconfirmed request.
    let _ = std::fs::File::create_new(marker.with_extension("timeout"));
    std::process::exit(130)
}

/// Stop new work without aborting in-flight requests.
pub fn request() {
    STOP.store(true, Ordering::Relaxed);
}

pub fn requested() -> bool {
    if !STOP.load(Ordering::Relaxed) && MARKER.get().is_some_and(|path| path.exists()) {
        STOP.store(true, Ordering::Relaxed);
    }
    STOP.load(Ordering::Relaxed)
}

pub fn install() -> io::Result<()> {
    if let Some(path) = std::env::var_os("ANVIL_CANCEL_FILE") {
        let _ = MARKER.set(path.into());
    }
    #[cfg(unix)]
    {
        extern "C" fn interrupt(_: libc::c_int) {
            STOP.store(true, Ordering::Relaxed);
        }
        for signal in [libc::SIGINT, libc::SIGTERM] {
            // SAFETY: the process-lifetime handler only uses a lock-free atomic.
            if unsafe { libc::signal(signal, interrupt as *const () as libc::sighandler_t) }
                == libc::SIG_ERR
            {
                return Err(io::Error::last_os_error());
            }
        }
    }
    #[cfg(windows)]
    {
        use windows_sys::Win32::System::Console::{
            CTRL_BREAK_EVENT, CTRL_C_EVENT, SetConsoleCtrlHandler,
        };
        extern "system" fn interrupt(event: u32) -> i32 {
            if matches!(event, CTRL_C_EVENT | CTRL_BREAK_EVENT) {
                STOP.store(true, Ordering::Relaxed);
                return 1;
            }
            0
        }
        // SAFETY: the callback lives until process exit and owns no borrowed state.
        if unsafe { SetConsoleCtrlHandler(Some(interrupt), 1) } == 0 {
            let error = io::Error::last_os_error();
            // A detached process can still receive cancellation via its parent.
            if error.raw_os_error() != Some(6) {
                return Err(error);
            }
        }
    }
    if let (Some(marker), Some(limit)) = (MARKER.get(), timeout()?) {
        std::thread::spawn(move || {
            while !requested() {
                std::thread::sleep(Duration::from_millis(20));
            }
            std::thread::sleep(limit);
            expired(marker);
        });
    }
    Ok(())
}
