//! Provider policy for the standalone scheduler. Credentials stay in the engine.
#[cfg(test)]
mod log_tests;
pub(crate) mod native_cloud;
pub(crate) mod regions;
use crate::workflow::Scope;
use std::collections::BTreeMap;

use anvil_task_contract::{Invocation, ProtocolResult, TaskResult};
use serde::Deserialize;
use serde_json::{Value, json};

use regions::{is_region_selector, select_regions};

/// Log configured target names only. Credentials and SDK errors stay out of these events.
pub(crate) struct ProviderLog<'a> {
    pub provider: &'a str,
    pub target: &'a str,
}

impl std::fmt::Display for ProviderLog<'_> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "target={} provider={}", self.target, self.provider)
    }
}

impl ProviderLog<'_> {
    pub fn auth_start(&self) {
        anvil_task_contract::log("INFO", format_args!("Running auth check for {self}"));
    }

    pub fn auth_end(&self, success: bool, deferred: bool) {
        let (level, outcome) = if !success {
            ("ERROR", "failed")
        } else if deferred {
            ("INFO", "deferred")
        } else {
            ("INFO", "passed")
        };
        anvil_task_contract::log(level, format_args!("Auth check {outcome} for {self}"));
    }

    pub fn discovery_start(&self) {
        anvil_task_contract::log("INFO", format_args!("Starting discovery for {self}"));
    }

    pub fn candidates(&self, count: usize) {
        anvil_task_contract::log(
            "INFO",
            format_args!("Discovery candidates for {self} count={count}"),
        );
    }

    pub fn discovery_end(&self, selected: Option<usize>) {
        match selected {
            Some(count) => anvil_task_contract::log(
                "INFO",
                format_args!("Discovery complete for {self} selected={count}"),
            ),
            None => anvil_task_contract::log("ERROR", format_args!("Discovery failed for {self}")),
        }
    }
}

#[derive(Deserialize)]
pub(crate) struct ScopedTarget {
    pub id: String,
    pub name: String,
    #[serde(rename = "type")]
    pub kind: String,
    pub regions: Vec<String>,
    pub metadata: serde_json::Map<String, Value>,
}

#[derive(Deserialize)]
pub struct Cloud {
    name: String,
    provider: Provider,
    include: Option<Vec<String>>,
    exclude: Option<Vec<String>>,
    #[serde(default)]
    regions: Vec<String>,
    #[serde(skip)]
    discover: bool,
    #[serde(skip)]
    organization_tasks: bool,
}
#[derive(Deserialize)]
struct Provider {
    name: String,
    mode: String,
    #[serde(default)]
    options: Value,
}

// The build script supplies only names and source paths. These references
// enforce the same signatures for every discovered implementation.
macro_rules! universal {
    ($(($module:ident,$name:literal,$file:literal),)*) => {
        $(#[path=$file] mod $module;)*
        fn universal_scope(name:&str)->Option<Scope> {
            match name {
                $($name => Some($module::TASK_SCOPE),)*
                _ => None,
            }
        }
        pub(crate) fn is_universal(name:&str)->bool {
            universal_scope(name).is_some()
        }
        pub(crate) fn universal_task(call:&Invocation)->TaskResult {
            match call.task_name.as_str() {
                $($name => $module::run(call),)*
                _ => TaskResult::failure(call,"unknown universal task".into()),
            }
        }
    }
}

/// Provider tasks own their scope and optional preflight checks.
pub(crate) struct TaskSpec {
    pub scope: Scope,
    pub validate: fn(&Value, &Value) -> ProtocolResult<()>,
    pub target_kind: Option<&'static str>,
}

impl TaskSpec {
    pub const fn new(scope: Scope) -> Self {
        Self {
            scope,
            validate: |_, _| Ok(()),
            target_kind: None,
        }
    }
}

macro_rules! scoped_tasks {
    ($(($module:ident,$name:literal,$file:literal),)*) => {
        $(#[path=$file] mod $module;)*
        #[cfg(test)]
        #[allow(dead_code)] // AWS has a dedicated scheduler fixture.
        pub(super) const TASK_NAMES:&[&str]=&[$($name),*];
        pub(crate) fn task_spec(name:&str)->Option<crate::providers::TaskSpec> {
            match name {
                $($name => Some($module::SPEC),)*
                _ => None,
            }
        }
        pub(super) async fn dispatch(call:&anvil_task_contract::Invocation, session:&Handle)
            -> anvil_task_contract::ProtocolResult<anvil_task_contract::TaskResult> {
            match call.task_name.as_str() {
                $($name => $module::run(call,session).await,)*
                _ => Err(format!("unknown {} task {}",call.provider,call.task_name).into()),
            }
        }
    }
}

type Policy = (&'static [&'static str], &'static str);

trait Driver {
    #[cfg(test)]
    fn offline(_endpoint: &str) -> Option<(&'static str, Self)>
    where
        Self: Sized,
    {
        None
    }

    const MODES: &'static [&'static str];
    const ALLOW_EMPTY: bool = false;
    const DEFERRED_AUTH: bool = false;
    const AUTH_MESSAGE: &'static str = "Authenticated successfully.";

    fn configure(
        plan: &mut Cloud,
        target: &Value,
        include: Option<&[String]>,
        exclude: Option<&[String]>,
    ) -> ProtocolResult<Policy>;
    fn check_filters(_plan: &Cloud) -> ProtocolResult<()> {
        Ok(())
    }
    async fn open(plan: &Cloud) -> ProtocolResult<Self>
    where
        Self: Sized;
    async fn prepared(_settings: &Value) -> ProtocolResult<Self>
    where
        Self: Sized,
    {
        Err("provider has no native adapter for prepared settings".into())
    }
    async fn operation(
        &self,
        _operation: &str,
        _project_id: Option<&str>,
    ) -> ProtocolResult<Value> {
        Err("unsupported native cloud provider operation".into())
    }
    // Some providers need to retain a filtered selection for subsequent tasks.
    async fn select(
        &mut self,
        _plan: &Cloud,
        _log: Option<&ProviderLog<'_>>,
    ) -> ProtocolResult<()> {
        Ok(())
    }
    async fn targets(&self, plan: &Cloud) -> ProtocolResult<Vec<ScopedTarget>>;
    async fn auth(plan: &Cloud) -> Value
    where
        Self: Sized,
    {
        let checked = async {
            let mut session = Self::open(plan).await?;
            session.select(plan, None).await
        }
        .await;
        let error = checked.err().map(|error| error.to_string());
        json!({"target":plan.name,"source":"native","status":if error.is_some() {"error"} else {"success"},
            "message":error.unwrap_or_else(||Self::AUTH_MESSAGE.into())})
    }
}

macro_rules! clouds {
    ($(($module:ident,$variant:ident,$name:literal,$file:literal,[$($tasks:tt)*]),)*) => {
        $(mod $module {
            include!($file);
            scoped_tasks!($($tasks)*);
        })*
        // Pytest supplies one loopback server for SDKs with configurable endpoints.
        // All invocations go through the same typed dispatch as a standalone run.
        #[cfg(test)]
        #[tokio::test]
        #[ignore = "run by the offline pytest fixture"]
        async fn offline_parity() {
            let port=std::env::var("ANVIL_TEST_PORT").unwrap().parse::<u16>().unwrap();
            let url=format!("http://127.0.0.1:{port}");
            $(
                if let Some((kind,session))=<$module::Handle as Driver>::offline(&url) {
                    for name in $module::TASK_NAMES {
                        let mut call=native_cloud::tests::invocation($name,name,kind);
                        call.dry_run=true;
                        call.metadata.insert("users".into(),json!(["fixture-user"]));
                        eprintln!("ANVIL_TASK {}/{}", $name, name);
                        let result=$module::dispatch(&call,&session).await.unwrap();
                        println!("ANVIL_CASE {}",json!({"call":call,"response":result}));
                    }
                }
            )*
        }
        #[cfg(test)]
        #[tokio::test]
        #[ignore = "captured by the discovery parity tests"]
        async fn provider_log_parity() {
            $(log_tests::exercise($name).await;)*
        }
        pub enum Runtime {
            $($variant($module::Handle),)*
        }
        pub(crate) fn is_cloud(name:&str)->bool {
            [$($name),*].contains(&name)
        }
        pub(crate) fn scope(provider:&str,task:&str)->Option<Scope> {
            if let Some(scope) = universal_scope(task) {return Some(scope);}
            match provider {
                "aws"=>aws::task_spec(task).map(|spec|spec.scope),
                $($name=>$module::task_spec(task).map(|spec|spec.scope),)*
                _=>None,
            }
        }
        impl Runtime {
            pub(crate) async fn prepared(provider:&str, settings:&Value)->ProtocolResult<Self> {
                if settings["provider"] != provider {
                    return Err("native cloud settings do not match the provider".into());
                }
                match provider {
                    $($name => Ok(Self::$variant(<$module::Handle as Driver>::prepared(settings).await?)),)*
                    _ => Err("unknown provider".into()),
                }
            }
            async fn operation(&self,operation:&str,project_id:Option<&str>)->ProtocolResult<Value>{
                match self {
                    $(Self::$variant(session)=> Driver::operation(session,operation,project_id).await,)*
                }
            }
            pub async fn task(&self,call:&Invocation)->TaskResult {
                match self {
                    $(Self::$variant(session)=>$module::dispatch(call,session).await,)*
                }.unwrap_or_else(|error|TaskResult::failure(call,error.to_string()))
            }
        }
        impl Cloud {
            fn configure(&mut self,target:&Value,include:Option<&[String]>,exclude:Option<&[String]>) -> ProtocolResult<(Policy,bool)> {
                match self.provider.name.as_str() {
                    $($name if $module::Handle::MODES.contains(&self.provider.mode.as_str()) =>
                        {
                            let policy=<$module::Handle as Driver>::configure(self,target,include,exclude)?;
                            for task in target["tasks"].as_array().into_iter().flatten() {
                                if let Some(spec)=$module::task_spec(task["name"].as_str().unwrap_or_default()) {
                                    (spec.validate)(target,task)?;
                                }
                            }
                            Ok((policy, $module::Handle::ALLOW_EMPTY))
                        },)*
                    _ => Err("unsupported native cloud provider mode".into()),
                }
            }
            fn check_filters(&self)->ProtocolResult<()> {
                match self.provider.name.as_str() {
                    $($name => <$module::Handle as Driver>::check_filters(self),)*
                    _=>Err("unknown provider".into()),
                }
            }
            pub async fn auth(&self)->Value {
                let log = self.diagnostics();
                log.auth_start();
                let result = match self.provider.name.as_str() {
                    $($name => <$module::Handle as Driver>::auth(self).await,)*
                    _=>json!({"status":"error","message":"unknown provider"}),
                };
                log.auth_end(result["status"] == "success", result["source"] == "deferred");
                result
            }
            pub async fn resolve(&self)->ProtocolResult<(Runtime,Vec<ScopedTarget>)> {
                match self.provider.name.as_str() {
                    $($name => {
                        let (session,targets) = self.resolve_with::<$module::Handle>().await?;
                        Ok((Runtime::$variant(session),targets))
                    },)*
                    _=>Err("unknown provider".into()),
                }
            }
        }
    }
}

include!(concat!(env!("OUT_DIR"), "/providers.rs"));

impl Cloud {
    fn diagnostics(&self) -> ProviderLog<'_> {
        ProviderLog {
            provider: &self.provider.name,
            target: &self.name,
        }
    }

    async fn resolve_with<D: Driver>(&self) -> ProtocolResult<(D, Vec<ScopedTarget>)> {
        let log = self.diagnostics();
        log.auth_start();
        let session = D::open(self).await;
        log.auth_end(session.is_ok(), D::DEFERRED_AUTH);
        let mut session = session?;
        log.discovery_start();
        let targets = async {
            session.select(self, Some(&log)).await?;
            session.targets(self).await
        }
        .await;
        log.discovery_end(targets.as_ref().ok().map(Vec::len));
        Ok((session, targets?))
    }

    pub fn parse(
        target: &Value,
        include: Option<&[String]>,
        exclude: Option<&[String]>,
    ) -> ProtocolResult<Self> {
        let mut plan: Self = serde_json::from_value(target.clone())?;
        let ((allowed, default), allow_empty) = plan.configure(target, include, exclude)?;
        let options = &plan.provider.options;
        if let Some(map) = options.as_object() {
            for (key, value) in map {
                if !allowed.contains(&key.as_str())
                    || value.as_str().is_none_or(|text| text.trim().is_empty())
                {
                    return Err(
                        format!("invalid {} provider option {key}", plan.provider.name).into(),
                    );
                }
            }
        }
        if plan.regions.is_empty() {
            plan.regions.push(default.into());
        }
        if plan.regions.len() > 1 && plan.regions.iter().any(|region| region == "all") {
            return Err("all must be the only region selector".into());
        }
        if plan.discover {
            if let Some(ids) = include {
                plan.include = Some(ids.to_vec());
            }
            if let Some(ids) = exclude {
                plan.exclude = Some(ids.to_vec());
            }
        } else if let Some(ids) = plan.include.as_mut() {
            if exclude.is_some() {
                return Err("explicit targets do not support --exclude".into());
            }
            if let Some(filter) = include {
                ids.retain(|id| filter.contains(id));
                if ids.is_empty() && !allow_empty {
                    return Err("no configured target matches --include".into());
                }
            }
        }
        if plan.include.is_some() && plan.exclude.is_some() {
            return Err("include and exclude are mutually exclusive".into());
        }
        plan.check_filters()?;
        Ok(plan)
    }

    async fn locations(
        &self,
        azure: bool,
        list: impl AsyncFnOnce() -> ProtocolResult<Vec<Value>>,
        regions: impl AsyncFn(&str) -> ProtocolResult<Vec<Value>>,
    ) -> ProtocolResult<Vec<ScopedTarget>> {
        let mut ids = BTreeMap::new();
        if self.discover {
            let rows = list().await?;
            for row in rows {
                if let Some(id) = row[if azure { "subscriptionId" } else { "projectId" }]
                    .as_str()
                    .filter(|id| !id.is_empty())
                {
                    let name = if azure {
                        row["displayName"].as_str().unwrap_or(id)
                    } else {
                        id
                    };
                    ids.insert(id.to_owned(), name.to_owned());
                }
            }
            self.diagnostics().candidates(ids.len());
            for id in self.include.iter().chain(self.exclude.iter()).flatten() {
                if !ids.contains_key(id) {
                    return Err(format!("unknown {} target {id}", self.provider.name).into());
                }
            }
        }
        let selected = self
            .include
            .clone()
            .unwrap_or_else(|| ids.keys().cloned().collect());
        let mut targets = Vec::new();
        for id in selected {
            if self.exclude.as_ref().is_some_and(|list| list.contains(&id)) {
                continue;
            }
            let regions = if self.regions.iter().any(|region| is_region_selector(region)) {
                let rows = regions(&id).await?;
                let available = rows
                    .iter()
                    .filter_map(|row| {
                        Some((
                            row["name"].as_str()?.to_owned(),
                            azure || row["status"] == "UP",
                        ))
                    })
                    .collect();
                select_regions(&self.provider.name, &self.regions, &available)?
            } else {
                self.regions.clone()
            };
            targets.push(ScopedTarget {
                name: ids.remove(&id).unwrap_or_else(|| id.clone()),
                kind: if azure { "subscription" } else { "project" }.into(),
                metadata: serde_json::Map::from_iter([(
                    if azure {
                        "subscription_id"
                    } else {
                        "project_id"
                    }
                    .into(),
                    json!(id),
                )]),
                id,
                regions,
            });
        }
        Ok(targets)
    }
}
