//! One measurement context per concurrent AWS target. SDK credential futures
//! can outlive the current poll, so the provider holds its own shared counter.
use aws_credential_types::provider::{ProvideCredentials, SharedCredentialsProvider, future};
use serde_json::{Value, json};
use std::sync::{
    Arc,
    atomic::{AtomicUsize, Ordering},
};

#[derive(Debug, Default)]
pub(crate) struct Counters {
    refreshes: AtomicUsize,
    active: AtomicUsize,
    peak: AtomicUsize,
}
tokio::task_local! { pub(crate) static CURRENT: Arc<Counters>; }

pub(crate) struct Active(Arc<Counters>);
impl Drop for Active {
    fn drop(&mut self) {
        self.0.active.fetch_sub(1, Ordering::Relaxed);
    }
}

pub(crate) fn enter() -> Option<Active> {
    CURRENT
        .try_with(|counter| {
            let active = counter.active.fetch_add(1, Ordering::Relaxed) + 1;
            counter.peak.fetch_max(active, Ordering::Relaxed);
            Active(counter.clone())
        })
        .ok()
}

#[derive(Debug)]
struct CountedRole<Provider> {
    provider: Provider,
    counters: Arc<Counters>,
    loaded: std::sync::atomic::AtomicBool,
}

impl<Provider: ProvideCredentials> ProvideCredentials for CountedRole<Provider> {
    fn provide_credentials<'a>(&'a self) -> future::ProvideCredentials<'a>
    where
        Self: 'a,
    {
        future::ProvideCredentials::new(async {
            let credentials = self.provider.provide_credentials().await?;
            if self.loaded.swap(true, Ordering::Relaxed) {
                self.counters.refreshes.fetch_add(1, Ordering::Relaxed);
            }
            Ok(credentials)
        })
    }
}

pub(crate) fn role(provider: impl ProvideCredentials + 'static) -> SharedCredentialsProvider {
    match CURRENT.try_with(Arc::clone) {
        Ok(counters) => SharedCredentialsProvider::new(CountedRole {
            provider,
            counters,
            loaded: Default::default(),
        }),
        Err(_) => SharedCredentialsProvider::new(provider),
    }
}

pub(crate) fn window(start: &str, end: &str) -> f64 {
    let parse = chrono::DateTime::parse_from_rfc3339;
    match (parse(start), parse(end)) {
        (Ok(first), Ok(last)) => (last - first).to_std().unwrap_or_default().as_secs_f64(),
        _ => 0.0,
    }
}

#[derive(Default)]
pub(crate) struct Phases {
    pub prepare: f64,
    pub resolve_tasks: f64,
    pub auth: f64,
    pub discovery: f64,
    pub resolved: usize,
    pub submitted: usize,
    pub execution: f64,
}

impl Phases {
    pub fn finish(
        &self,
        target: &mut Value,
        workers: usize,
        regions: usize,
        requests: usize,
        counters: &Counters,
    ) {
        let rows = target["entities"]
            .as_array()
            .map(Vec::as_slice)
            .unwrap_or_default();
        let start = rows
            .iter()
            .filter_map(|row| row["started_at"].as_str())
            .min();
        let end = rows.iter().filter_map(|row| row["ended_at"].as_str()).max();
        let seconds = start
            .zip(end)
            .map_or(0.0, |(first, last)| window(first, last));
        let durations = rows
            .iter()
            .filter_map(|row| row["duration_seconds"].as_f64());
        let total = durations.clone().sum::<f64>();
        let longest = durations.fold(0.0, f64::max);
        let utilization = if seconds > 0.0 {
            total / (workers as f64 * seconds)
        } else {
            0.0
        };
        target["benchmark"] = json!({
            "prepare_target_seconds":self.prepare+self.auth,
            "resolve_tasks_seconds":self.resolve_tasks,
            "authentication_seconds":self.auth,
            "resolve_execution_targets_seconds":self.discovery,
            "resolved_execution_target_count":self.resolved,
            "entity_execution_seconds":self.execution,
            "submitted_entity_count":self.submitted,
            "completed_entity_count":rows.len(),
            "max_workers":workers,"max_parallel_regions":regions,
            "entity_region_limit":workers.saturating_mul(regions),
            "peak_active_coordinates":counters.peak.load(Ordering::Relaxed),
            "entity_execution_window_seconds":seconds,
            "sum_entity_duration_seconds":total,
            "max_entity_duration_seconds":longest,
            "worker_utilization":utilization,
            "assume_role_refresh_count":counters.refreshes.load(Ordering::Relaxed),
            "worker_requests":requests
        });
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use aws_credential_types::Credentials;

    #[tokio::test]
    async fn counts_successful_reloads_and_isolates_measurements() {
        let counters = Arc::new(Counters::default());
        let credentials = CURRENT
            .scope(counters.clone(), async {
                let _first = enter();
                let _second = enter();
                role(Credentials::new("fixture", "fixture", None, None, "test"))
            })
            .await;
        assert!(enter().is_none());
        assert_eq!(counters.active.load(Ordering::Relaxed), 0);
        assert_eq!(counters.peak.load(Ordering::Relaxed), 2);
        credentials.provide_credentials().await.unwrap();
        assert_eq!(counters.refreshes.load(Ordering::Relaxed), 0);
        credentials.provide_credentials().await.unwrap();
        assert_eq!(counters.refreshes.load(Ordering::Relaxed), 1);
    }

    #[test]
    fn uses_the_full_entity_window_including_overlapping_work() {
        let mut target = json!({"entities":[
            {"started_at":"2026-01-01T00:00:01Z","ended_at":"2026-01-01T00:00:04Z","duration_seconds":3.0},
            {"started_at":"2026-01-01T00:00:00Z","ended_at":"2026-01-01T00:00:03Z","duration_seconds":3.0}
        ]});
        Phases::default().finish(&mut target, 2, 4, 0, &Counters::default());
        assert_eq!(target["benchmark"]["worker_utilization"], 0.75);
        assert_eq!(target["benchmark"]["entity_region_limit"], 8);
        let mut empty = json!({"entities":[]});
        Phases::default().finish(&mut empty, 2, 4, 0, &Counters::default());
        assert_eq!(empty["benchmark"]["worker_utilization"], 0.0);
    }
}
