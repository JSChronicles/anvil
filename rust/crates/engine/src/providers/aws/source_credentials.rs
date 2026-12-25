use std::time::{Duration, SystemTime};

use aws_credential_types::{
    Credentials,
    provider::{ProvideCredentials, future},
};
use tokio::sync::Mutex;

/// One source profile per target. AssumeRoleProvider bypasses the SDK identity
/// cache for its source, so concurrent accounts would otherwise repeat SSO.
#[derive(Debug)]
pub(super) struct SourceCredentials<P> {
    provider: P,
    cached: Mutex<Option<Credentials>>,
}

impl<P> SourceCredentials<P> {
    pub(super) fn new(provider: P) -> Self {
        Self {
            provider,
            cached: Mutex::new(None),
        }
    }
}

impl<P: ProvideCredentials> ProvideCredentials for SourceCredentials<P> {
    fn provide_credentials<'a>(&'a self) -> future::ProvideCredentials<'a>
    where
        Self: 'a,
    {
        future::ProvideCredentials::new(async {
            // Hold the lock during refresh so only one worker contacts SSO.
            let mut cached = self.cached.lock().await;
            if let Some(credentials) = cached.as_ref()
                && let Some(expiry) = credentials.expiry()
                && expiry > SystemTime::now() + Duration::from_secs(300)
            {
                return Ok(credentials.clone());
            }
            let credentials = self.provider.provide_credentials().await?;
            *cached = credentials.expiry().map(|_| credentials.clone());
            Ok(credentials)
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use aws_credential_types::provider::error::CredentialsError;
    use std::sync::atomic::{AtomicUsize, Ordering};

    #[derive(Debug, Default)]
    struct Profile(AtomicUsize);

    impl ProvideCredentials for Profile {
        fn provide_credentials<'a>(&'a self) -> future::ProvideCredentials<'a>
        where
            Self: 'a,
        {
            future::ProvideCredentials::new(async {
                let call = self.0.fetch_add(1, Ordering::Relaxed);
                tokio::task::yield_now().await;
                if call == 1 {
                    return Err(CredentialsError::provider_error("refresh failed"));
                }
                let lifetime = if call == 0 { 60 } else { 3600 };
                Ok(Credentials::new(
                    format!("key-{call}"),
                    "test",
                    None,
                    Some(SystemTime::now() + Duration::from_secs(lifetime)),
                    "test",
                ))
            })
        }
    }

    #[tokio::test(flavor = "current_thread")]
    async fn refreshes_early_retries_errors_and_shares_one_refresh() {
        let source = SourceCredentials::new(Profile::default());
        let first = source.provide_credentials().await.unwrap();
        assert_eq!(first.access_key_id(), "key-0");
        assert!(source.provide_credentials().await.is_err());
        let (left, right) =
            tokio::join!(source.provide_credentials(), source.provide_credentials());
        assert_eq!(left.unwrap().access_key_id(), "key-2");
        assert_eq!(right.unwrap().access_key_id(), "key-2");
        assert_eq!(source.provider.0.load(Ordering::Relaxed), 3);
    }
}
