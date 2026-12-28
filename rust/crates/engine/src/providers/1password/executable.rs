use std::{env, path::PathBuf};

// An implicit working-directory lookup must never receive a service token.
pub(super) fn find() -> Option<PathBuf> {
    env::split_paths(&env::var_os("PATH")?)
        .filter(|dir| dir.is_absolute())
        .map(|dir| dir.join(format!("op{}", env::consts::EXE_SUFFIX)))
        .find(|path| path.is_file())
}
