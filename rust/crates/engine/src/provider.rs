mod cleanup;
mod iam_cleanup;
mod identity_cleanup;
mod inline_policies;
mod inventory;
mod lambda_inventory;
mod organization;
mod reporting;
mod sso_policies;
mod stacks;
mod trail_cleanup;
use std::cell::{OnceCell, RefCell};
use std::collections::{BTreeMap, HashSet};
use std::rc::Rc;

use anvil_task_contract::{Invocation, ProtocolResult as RunResult, TaskResult};
use aws_config::{
    BehaviorVersion, Region, SdkConfig, identity::IdentityCache, sts::AssumeRoleProvider,
};
use aws_credential_types::provider::SharedCredentialsProvider;
use aws_sdk_sts::error::{DisplayErrorContext, ProvideErrorMetadata, SdkError};
use serde::Deserialize;
use serde_json::json;
use tokio::sync::OnceCell as AsyncOnceCell;

const DEFAULT_REGION: &str = "us-east-1";
const DEFAULT_ORGANIZATION_ROLE: &str = "OrganizationAccountAccessRole";
const DEFAULT_ROLE_SESSION: &str = "org-account-access-role";

#[derive(Clone, Copy, Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum AwsMode {
    Organization,
    Accounts,
}

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AwsOptions {
    pub profile: Option<String>,
    pub role_name: Option<String>,
    pub role_session_name: Option<String>,
    pub external_id: Option<String>,
}

impl AwsOptions {
    fn worker_session(
        &self,
        access: Access,
        bootstrap_region: &str,
        partition: &str,
    ) -> anvil_task_contract::AwsSession {
        anvil_task_contract::AwsSession {
            profile: self.profile.clone(),
            access_strategy: access.as_str().to_owned(),
            role_name: self.role_name.clone().or_else(|| {
                matches!(access, Access::AssumeRole).then(|| DEFAULT_ORGANIZATION_ROLE.to_owned())
            }),
            role_session_name: self.role_session_name.clone().or_else(|| {
                matches!(access, Access::AssumeRole).then(|| DEFAULT_ROLE_SESSION.to_owned())
            }),
            external_id: self.external_id.clone(),
            bootstrap_region: Some(bootstrap_region.to_owned()),
            partition: Some(partition.to_owned()),
        }
    }

    pub fn validate(&self) -> RunResult<()> {
        for (name, value) in [("profile", &self.profile), ("role_name", &self.role_name)] {
            if value
                .as_deref()
                .is_some_and(|value| value.trim().is_empty())
            {
                return Err(format!("AWS provider option {name} must not be empty").into());
            }
        }
        if self.role_session_name.as_deref().is_some_and(|value| {
            !(2..=64).contains(&value.len())
                || !value
                    .bytes()
                    .all(|byte| byte.is_ascii_alphanumeric() || b"_+=,.@-".contains(&byte))
        }) {
            return Err("AWS role_session_name must contain 2–64 valid STS characters".into());
        }
        if self.external_id.as_deref().is_some_and(|value| {
            !(2..=1224).contains(&value.len())
                || !value
                    .bytes()
                    .all(|byte| byte.is_ascii_alphanumeric() || b"_+=,.@:/-".contains(&byte))
        }) {
            return Err("AWS external_id must contain 2–1224 valid STS characters".into());
        }
        Ok(())
    }
}

pub fn is_account_id(value: &str) -> bool {
    value.len() == 12 && value.bytes().all(|byte| byte.is_ascii_digit())
}

pub fn is_management_alias(value: &str) -> bool {
    value.eq_ignore_ascii_case("management") || value.eq_ignore_ascii_case("payer")
}

pub fn is_region_selector(value: &str) -> bool {
    value == "all" || value.contains(['*', '?', '['])
}

pub fn default_regions() -> Vec<String> {
    vec![DEFAULT_REGION.to_owned()]
}

#[derive(Clone, Copy)]
pub enum Access {
    BaseSession,
    DirectProfile,
    AssumeRole,
}

impl Access {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::BaseSession => "base_session",
            Self::DirectProfile => "direct_profile",
            Self::AssumeRole => "assume_role",
        }
    }
}

#[derive(Clone)]
pub struct Account {
    pub id: String,
    pub name: String,
    pub is_management: bool,
    pub access: Access,
}

pub struct AwsPlan {
    base: SdkConfig,
    partition: String,
    pub organization_key: Option<String>,
    pub accounts: Vec<Account>,
    pub configured_account: Option<Account>,
    pub regions: Vec<String>,
}

pub struct AwsIdentity {
    base: SdkConfig,
    caller_id: String,
    partition: String,
}

struct OrganizationDiscovery {
    accounts: BTreeMap<String, String>,
    regions: BTreeMap<String, bool>,
}

#[derive(Default)]
pub struct OrganizationDiscoveryCache {
    entries: RefCell<BTreeMap<String, Rc<AsyncOnceCell<OrganizationDiscovery>>>>,
}

pub struct AwsRuntime {
    trail_snapshot: trail_cleanup::Snapshot,
    config: SdkConfig,
}

pub struct RegionalSession {
    trail_snapshot: trail_cleanup::Snapshot,
    config: SdkConfig,
    ec2: OnceCell<aws_sdk_ec2::Client>,
}

impl AwsIdentity {
    pub async fn authenticate(options: &AwsOptions, regions: &[String]) -> RunResult<Self> {
        let bootstrap = regions
            .iter()
            .find(|region| !is_region_selector(region))
            .map_or(DEFAULT_REGION, String::as_str);
        let mut loader = aws_config::defaults(BehaviorVersion::latest())
            .region(Region::new(bootstrap.to_owned()));
        if let Some(profile) = &options.profile {
            let credentials = aws_config::profile::ProfileFileCredentialsProvider::builder()
                .profile_name(profile)
                .build();
            loader = loader
                .profile_name(profile)
                .credentials_provider(credentials);
        }
        let base = loader.load().await;
        let caller = caller_identity(&base).await?;
        let caller_id = caller
            .account()
            .ok_or("STS did not return the account ID")?
            .to_owned();
        let partition = caller
            .arn()
            .and_then(|arn| arn.split(':').nth(1))
            .filter(|part| !part.is_empty())
            .ok_or("STS did not return a partition in the caller ARN")?
            .to_owned();
        Ok(Self {
            base,
            caller_id,
            partition,
        })
    }

    pub async fn plan(
        self,
        mode: AwsMode,
        options: &AwsOptions,
        include: Option<&[String]>,
        exclude: Option<&[String]>,
        regions: &[String],
        cache: &OrganizationDiscoveryCache,
    ) -> RunResult<AwsPlan> {
        let Self {
            base,
            caller_id,
            partition,
        } = self;
        let (accounts, configured_account, regions, organization_key) = match mode {
            AwsMode::Organization => {
                let client = aws_sdk_organizations::Client::new(&base);
                let description = client
                    .describe_organization()
                    .send()
                    .await
                    .map_err(|error| {
                        format!(
                            "Organizations DescribeOrganization: {}",
                            DisplayErrorContext(error)
                        )
                    })?;
                let organization = description
                    .organization()
                    .ok_or("AWS did not return an organization")?;
                let management = organization
                    .master_account_id()
                    .ok_or("AWS did not return the organization management account ID")?;
                let organization_id = organization
                    .id()
                    .ok_or("AWS did not return an organization ID")?;
                let organization_key = format!("{partition}:{organization_id}");
                let entry = Rc::clone(
                    cache
                        .entries
                        .borrow_mut()
                        .entry(organization_key.clone())
                        .or_default(),
                );
                let discovery = entry
                    .get_or_try_init(|| async {
                        let discovery: RunResult<_> = Ok(OrganizationDiscovery {
                            accounts: discover_accounts(&client).await?,
                            regions: discover_regions(&base).await?,
                        });
                        discovery
                    })
                    .await?;
                (
                    filter_accounts(
                        &discovery.accounts,
                        include,
                        exclude,
                        management,
                        &caller_id,
                    ),
                    discovery
                        .accounts
                        .get(management)
                        .map(|name| organization_account(management, name, management, &caller_id)),
                    resolve_regions(regions, &discovery.regions)?,
                    Some(organization_key),
                )
            }
            AwsMode::Accounts => {
                let access = if options.role_name.is_some() {
                    Access::AssumeRole
                } else {
                    Access::DirectProfile
                };
                let mut seen = HashSet::new();
                let accounts: Vec<_> = include
                    .unwrap_or_default()
                    .iter()
                    .filter(|id| seen.insert(id.as_str()))
                    .map(|id| Account {
                        id: id.clone(),
                        name: id.clone(),
                        is_management: false,
                        access,
                    })
                    .collect();
                let configured_account = (accounts.len() == 1).then(|| accounts[0].clone());
                (accounts, configured_account, regions.to_vec(), None)
            }
        };
        Ok(AwsPlan {
            base,
            partition,
            organization_key,
            accounts,
            configured_account,
            regions,
        })
    }
}

impl AwsPlan {
    pub fn worker_session(
        &self,
        account: &Account,
        options: &AwsOptions,
    ) -> anvil_task_contract::AwsSession {
        options.worker_session(account.access, &self.regions[0], &self.partition)
    }

    pub async fn open_account(
        &self,
        account: &Account,
        options: &AwsOptions,
    ) -> RunResult<AwsRuntime> {
        let bootstrap = self.regions.first().ok_or("no effective AWS regions")?;
        let mut config = self
            .base
            .clone()
            .into_builder()
            .region(Region::new(bootstrap.clone()))
            .build();
        if matches!(account.access, Access::AssumeRole) {
            let role = options
                .role_name
                .as_deref()
                .unwrap_or(DEFAULT_ORGANIZATION_ROLE);
            let role_arn = format!("arn:{}:iam::{}:role/{role}", self.partition, account.id);
            let mut builder = AssumeRoleProvider::builder(role_arn)
                .configure(&config)
                .session_name(
                    options
                        .role_session_name
                        .as_deref()
                        .unwrap_or(DEFAULT_ROLE_SESSION),
                );
            if let Some(external_id) = &options.external_id {
                builder = builder.external_id(external_id);
            }
            config = config
                .into_builder()
                .credentials_provider(SharedCredentialsProvider::new(builder.build().await))
                .identity_cache(IdentityCache::lazy().build())
                .build();
        }
        let caller = caller_identity(&config).await?;
        if caller.account() != Some(&account.id) {
            return Err(format!(
                "execution credentials do not match selected account {}",
                account.id
            )
            .into());
        }
        Ok(AwsRuntime {
            config,
            trail_snapshot: Default::default(),
        })
    }
}

impl AwsRuntime {
    pub fn open_region(&self, region: &str) -> RegionalSession {
        let config = self
            .config
            .clone()
            .into_builder()
            .region(Region::new(region.to_owned()))
            .build();
        RegionalSession {
            config,
            ec2: OnceCell::new(),
            trail_snapshot: self.trail_snapshot.clone(),
        }
    }
}

#[derive(Debug)]
pub(crate) struct CallerIdentityError {
    pub code: Option<String>,
    pub service_message: Option<String>,
    detail: String,
}

impl std::fmt::Display for CallerIdentityError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(formatter, "STS GetCallerIdentity: {}", self.detail)
    }
}

impl std::error::Error for CallerIdentityError {}

async fn caller_identity(
    config: &SdkConfig,
) -> RunResult<aws_sdk_sts::operation::get_caller_identity::GetCallerIdentityOutput> {
    aws_sdk_sts::Client::new(config)
        .get_caller_identity()
        .send()
        .await
        .map_err(|error| {
            let service = error.as_service_error();
            CallerIdentityError {
                code: service.and_then(|error| error.code()).map(str::to_owned),
                service_message: service.and_then(|error| error.message()).map(str::to_owned),
                detail: DisplayErrorContext(error).to_string(),
            }
            .into()
        })
}

async fn discover_regions(config: &SdkConfig) -> RunResult<BTreeMap<String, bool>> {
    let client = aws_sdk_account::Client::new(config);
    let mut pages = client.list_regions().into_paginator().send();
    let mut regions = BTreeMap::new();
    while let Some(page) = pages.next().await {
        let page =
            page.map_err(|error| format!("Account ListRegions: {}", DisplayErrorContext(error)))?;
        for region in page.regions() {
            if let (Some(name), Some(status)) = (region.region_name(), region.region_opt_status()) {
                regions.insert(
                    name.to_owned(),
                    matches!(status.as_str(), "ENABLED" | "ENABLED_BY_DEFAULT"),
                );
            }
        }
    }
    Ok(regions)
}

fn resolve_regions(
    configured: &[String],
    available: &BTreeMap<String, bool>,
) -> RunResult<Vec<String>> {
    select_regions("AWS", configured, available)
}

pub(crate) fn select_regions(
    provider: &str,
    configured: &[String],
    available: &BTreeMap<String, bool>,
) -> RunResult<Vec<String>> {
    let mut effective = Vec::new();
    let mut seen = HashSet::new();
    for selector in configured {
        let selected: Vec<_> = if selector == "all" {
            available.keys().collect()
        } else if is_region_selector(selector) {
            let matcher = globset::GlobBuilder::new(selector)
                .backslash_escape(false)
                .build()?
                .compile_matcher();
            let matches: Vec<_> = available
                .keys()
                .filter(|region| matcher.is_match(region))
                .collect();
            if matches.is_empty() {
                return Err(format!(
                    "{provider} region selector {selector:?} matched no known regions"
                )
                .into());
            }
            matches
        } else {
            vec![selector]
        };
        for region in selected {
            if seen.insert(region) {
                if available.get(region) == Some(&true) {
                    effective.push(region.clone());
                } else if selector != "all" {
                    anvil_task_contract::log(
                        "WARNING",
                        format_args!(
                            "{provider} region {region:?} is unavailable and will be skipped"
                        ),
                    );
                }
            }
        }
    }
    if effective.is_empty() {
        return Err(format!("no effective {provider} regions remain after validation").into());
    }
    Ok(effective)
}

async fn discover_accounts(
    client: &aws_sdk_organizations::Client,
) -> RunResult<BTreeMap<String, String>> {
    let mut pages = client.list_accounts().into_paginator().send();
    let mut discovered = BTreeMap::new();
    while let Some(page) = pages.next().await {
        let page = page.map_err(|error| {
            format!("Organizations ListAccounts: {}", DisplayErrorContext(error))
        })?;
        for account in page.accounts().iter().filter(|account| active(account)) {
            if let Some(id) = account.id().filter(|id| is_account_id(id)) {
                discovered.insert(id.to_owned(), account.name().unwrap_or(id).to_owned());
            }
        }
    }
    Ok(discovered)
}

fn filter_accounts(
    discovered: &BTreeMap<String, String>,
    include: Option<&[String]>,
    exclude: Option<&[String]>,
    management: &str,
    caller: &str,
) -> Vec<Account> {
    let matches = |filter: &[String], id: &str| {
        filter.iter().any(|item| {
            if is_management_alias(item) {
                management == id
            } else {
                item == id
            }
        })
    };
    for filter in include
        .iter()
        .chain(exclude.iter())
        .flat_map(|values| values.iter())
    {
        let id = if is_management_alias(filter) {
            management
        } else {
            filter
        };
        if !discovered.contains_key(id) {
            anvil_task_contract::log(
                "WARNING",
                format_args!("AWS account filter {filter:?} matched no active account"),
            );
        }
    }
    discovered
        .iter()
        .filter(|(id, _)| {
            include.is_none_or(|list| matches(list, id))
                && exclude.is_none_or(|list| !matches(list, id))
        })
        .map(|(id, name)| organization_account(id, name, management, caller))
        .collect()
}

fn organization_account(id: &str, name: &str, management: &str, caller: &str) -> Account {
    Account {
        is_management: id == management,
        access: if id == caller {
            Access::BaseSession
        } else {
            Access::AssumeRole
        },
        id: id.to_owned(),
        name: name.to_owned(),
    }
}

fn active(account: &aws_sdk_organizations::types::Account) -> bool {
    if let Some(state) = account.state() {
        return state.as_str() == "ACTIVE";
    }
    #[allow(deprecated)]
    account
        .status()
        .is_some_and(|status| status.as_str() == "ACTIVE")
}

fn service_error<E: ProvideErrorMetadata>(operation: &str, error: SdkError<E>) -> String {
    if let Some(service) = error.as_service_error() {
        return format!(
            "An error occurred ({}) when calling the {operation} operation: {}",
            service.code().unwrap_or("Unknown"),
            service.message().unwrap_or("Unknown")
        );
    }
    format!("IAM {operation}: {error}")
}

pub async fn run_native_task(
    invocation: &Invocation,
    session: &RegionalSession,
) -> RunResult<TaskResult> {
    if session.config.region().map(Region::as_ref) != Some(invocation.region.as_str()) {
        return Err("regional SDK configuration does not match the task".into());
    }
    match invocation.task_name.as_str() {
        "noop" => Ok(TaskResult::success(
            invocation,
            json!({
                "message": "noop",
                "execution_target_id": invocation.execution_target_id,
                "dry_run": invocation.dry_run,
            }),
        )),
        "count_vpc" => count_vpc(invocation, session).await,
        "get_aws_inline_policies" => inline_policies::run(invocation, session).await,
        "get_aws_sso_inline_policies" => sso_policies::run(invocation, session).await,
        "get_organization_structure" => organization::run(invocation, session).await,
        "count_subnets_with_timings" => inventory::subnets(invocation, session).await,
        "compare_asg_to_cluster_instances" => inventory::compare(invocation, session).await,
        "detect_deprecated_lambda_runtimes" | "list_lambdas_by_runtime" => {
            lambda_inventory::run(invocation, session).await
        }
        "remove_iam_user" | "remove_iam_role" => iam_cleanup::remove(invocation, session).await,
        "set_iam_account_alias" => iam_cleanup::alias(invocation, session).await,
        "remove_cloudformation_stack" => stacks::run(invocation, session).await,
        "remove_idc_user" | "remove_missing_group_assignments" => {
            identity_cleanup::run(invocation, session).await
        }
        "remove_non_org_cloudtrail" => trail_cleanup::run(invocation, session).await,
        _ => reporting::run(invocation, session).await,
    }
}

async fn count_vpc(invocation: &Invocation, session: &RegionalSession) -> RunResult<TaskResult> {
    let client = session
        .ec2
        .get_or_init(|| aws_sdk_ec2::Client::new(&session.config));
    let mut pages = client.describe_vpcs().into_paginator().send();
    let mut vpc_ids = Vec::new();
    while let Some(page) = pages.next().await {
        let page = page.map_err(|error| {
            format!(
                "EC2 DescribeVpcs in {}: {}",
                invocation.region,
                DisplayErrorContext(error)
            )
        })?;
        vpc_ids.extend(
            page.vpcs()
                .iter()
                .filter_map(|vpc| vpc.vpc_id().filter(|id| !id.is_empty()).map(str::to_owned)),
        );
    }
    let count = vpc_ids.len();
    let mut result = TaskResult::success(
        invocation,
        json!({"region": invocation.region, "vpc_count": count, "vpc_ids": vpc_ids}),
    );
    result.actions.push(format!(
        "Counted {count} VPC(s) in account {} region {}",
        invocation.execution_target_id, invocation.region
    ));
    Ok(result)
}
