//! Terminal capabilities for the stderr display. Restore the Windows console mode on exit.
use std::env;

pub(crate) struct Terminal {
    #[cfg(windows)]
    original: Option<u32>,
}

impl Terminal {
    pub fn size(&self) -> (usize, usize) {
        let (cols, rows) = dimensions().unwrap_or((80, 25));
        let value = |name, fallback| {
            env::var(name)
                .ok()
                .and_then(|text| text.parse::<usize>().ok())
                .filter(|&dimension| dimension > 0)
                .unwrap_or(fallback)
        };
        (
            value("COLUMNS", cols).min(4096),
            value("LINES", rows).min(4096),
        )
    }
}

#[cfg(unix)]
fn dimensions() -> Option<(usize, usize)> {
    // SAFETY: TIOCGWINSZ writes one winsize into the supplied buffer on success.
    unsafe {
        let mut size: libc::winsize = std::mem::zeroed();
        (libc::ioctl(libc::STDERR_FILENO, libc::TIOCGWINSZ, &mut size) == 0
            && size.ws_col > 0
            && size.ws_row > 0)
            .then_some((size.ws_col as usize, size.ws_row as usize))
    }
}

#[cfg(not(any(unix, windows)))]
fn dimensions() -> Option<(usize, usize)> {
    None
}

#[cfg(not(windows))]
impl Terminal {
    pub fn open() -> Self {
        Self {}
    }
}

#[cfg(windows)]
use windows_sys::Win32::System::Console::{
    CONSOLE_SCREEN_BUFFER_INFO, ENABLE_VIRTUAL_TERMINAL_PROCESSING, GetConsoleMode,
    GetConsoleScreenBufferInfo, GetStdHandle, STD_ERROR_HANDLE, SetConsoleMode,
};

#[cfg(windows)]
fn dimensions() -> Option<(usize, usize)> {
    // SAFETY: the API fills a valid stack buffer and reports failure for redirected handles.
    unsafe {
        let mut info: CONSOLE_SCREEN_BUFFER_INFO = std::mem::zeroed();
        if GetConsoleScreenBufferInfo(GetStdHandle(STD_ERROR_HANDLE), &mut info) == 0 {
            return None;
        }
        let rect = info.srWindow;
        Some((
            (rect.Right - rect.Left + 1) as usize,
            (rect.Bottom - rect.Top + 1) as usize,
        ))
    }
}

#[cfg(windows)]
impl Terminal {
    pub fn open() -> Self {
        // SAFETY: the handle is borrowed from the process. Both calls check for failure.
        unsafe {
            let handle = GetStdHandle(STD_ERROR_HANDLE);
            let mut mode = 0;
            let changed = GetConsoleMode(handle, &mut mode) != 0
                && mode & ENABLE_VIRTUAL_TERMINAL_PROCESSING == 0
                && SetConsoleMode(handle, mode | ENABLE_VIRTUAL_TERMINAL_PROCESSING) != 0;
            Self {
                original: changed.then_some(mode),
            }
        }
    }
}

#[cfg(windows)]
impl Drop for Terminal {
    fn drop(&mut self) {
        if let Some(mode) = self.original {
            // SAFETY: restore only a mode previously read from this console.
            unsafe {
                SetConsoleMode(GetStdHandle(STD_ERROR_HANDLE), mode);
            }
        }
    }
}
