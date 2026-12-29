use super::*;
use aws_sdk_costexplorer::types::{
    DateInterval, Dimension, DimensionValues, Expression, Granularity, GroupDefinition,
    GroupDefinitionType,
};
use chrono::{Datelike, Months, Utc};
use rust_decimal::{Decimal, prelude::ToPrimitive};

fn filter(key: Dimension, value: &str) -> Expression {
    Expression::builder()
        .dimensions(DimensionValues::builder().key(key).values(value).build())
        .build()
}

type Monthly = BTreeMap<String, BTreeMap<String, Decimal>>;
fn period(months: u32) -> (String, String) {
    let end = Utc::now().date_naive().with_day(1).unwrap();
    ((end - Months::new(months)).to_string(), end.to_string())
}
async fn collect(
    session: &RegionalSession,
    dates: &(String, String),
    region: Option<&str>,
) -> RunResult<Monthly> {
    let client = session.client_in("us-east-1", aws_sdk_costexplorer::Client::new);
    let key = if region.is_some() {
        "USAGE_TYPE"
    } else {
        "LINKED_ACCOUNT"
    };
    let mut query = client
        .get_cost_and_usage()
        .time_period(
            DateInterval::builder()
                .start(&dates.0)
                .end(&dates.1)
                .build()?,
        )
        .granularity(Granularity::Monthly)
        .metrics("UnblendedCost")
        .group_by(
            GroupDefinition::builder()
                .r#type(GroupDefinitionType::Dimension)
                .key(key)
                .build(),
        );
    if let Some(region) = region {
        query = query.filter(
            Expression::builder()
                .and(filter(Dimension::Service, "AWS CloudTrail"))
                .and(filter(Dimension::Region, region))
                .build(),
        );
    }
    let mut monthly = Monthly::new();
    loop {
        let page = query
            .clone()
            .send()
            .await
            .map_err(|error| service_error("GetCostAndUsage", error))?;
        for period in page.results_by_time() {
            let Some(month) = period
                .time_period()
                .and_then(|period| period.start().get(..7))
            else {
                continue;
            };
            let costs = monthly.entry(month.into()).or_default();
            for group in period.groups() {
                let Some(key) = group.keys().first() else {
                    continue;
                };
                let amount = group
                    .metrics()
                    .and_then(|metrics| metrics.get("UnblendedCost"))
                    .and_then(|metric| metric.amount())
                    .and_then(|amount| amount.parse().ok())
                    .unwrap_or(Decimal::ZERO);
                *costs.entry(key.clone()).or_default() += amount;
            }
        }
        let Some(token) = page.next_page_token().filter(|text| !text.is_empty()) else {
            break;
        };
        query = query.next_page_token(token);
    }
    Ok(monthly)
}
fn currency(amount: Decimal) -> f64 {
    amount.round_dp(2).to_f64().unwrap_or_default()
}
fn cents(amount: f64) -> f64 {
    format!("{amount:.2}").parse().expect("formatted float")
}

pub(in crate::providers::aws) async fn trails(
    call: &Invocation,
    session: &RegionalSession,
) -> RunResult<TaskResult> {
    let include = call
        .metadata
        .get("include_cost")
        .unwrap_or(&Value::Bool(true))
        .as_bool()
        .ok_or("list_non_org_cloudtrail metadata.include_cost must be a boolean")?;
    let page = session
        .client(aws_sdk_cloudtrail::Client::new)
        .describe_trails()
        .include_shadow_trails(false)
        .send()
        .await
        .map_err(|error| service_error("DescribeTrails", error))?;
    let region = &call.region;
    let mut trails:Vec<_>=page.trail_list().iter().filter(|trail|trail.is_organization_trail()!=Some(true) && trail.home_region().is_none_or(|home_region|home_region==region)).map(|trail|json!({
        "trail_name":trail.name(),"trail_arn":trail.trail_arn(),"home_region":region,"is_multi_region":trail.is_multi_region_trail().unwrap_or(false),"estimated_monthly_cost_usd":null
    })).collect();
    let mut data = json!({"cost_month":null,"region_monthly_cost_usd":null,"region_cost_by_usage_type":null,"cost_error":null,"trail_count":trails.len()});
    let mut action = format!(
        "Found {} non-organization CloudTrail trail(s) in account {} region {region}",
        trails.len(),
        call.execution_target_id
    );
    if include && !trails.is_empty() {
        let dates = period(1);
        let month = &dates.0[..7];
        data["cost_month"] = json!(month);
        match collect(session, &dates, Some(region)).await {
            Err(error) => {
                data["cost_error"] = json!(format!("Cost Explorer unavailable: {error}"));
                anvil_task_contract::log(
                    "WARNING",
                    format_args!(
                        "Cost Explorer unavailable: {error} (account {}, region={region})",
                        call.execution_target_id
                    ),
                );
            }
            Ok(monthly) => {
                let mut usage = BTreeMap::<&str, f64>::new();
                for costs in monthly.values() {
                    for (key, cost) in costs {
                        *usage.entry(key).or_default() += cost.to_f64().unwrap_or_default();
                    }
                }
                let total = cents(usage.values().sum());
                let share = cents(total / trails.len() as f64);
                for amount in usage.values_mut() {
                    *amount = cents(*amount);
                }
                for trail in &mut trails {
                    trail["estimated_monthly_cost_usd"] = json!(share);
                }
                data["region_monthly_cost_usd"] = json!(total);
                data["region_cost_by_usage_type"] = json!(usage);
                action += &format!("; CloudTrail cost in region for {month}: ${total:.2}");
            }
        }
    }
    for trail in &trails {
        anvil_task_contract::log(
            "INFO",
            format_args!(
                "Non-org trail {} in account {} ({}), region={region}",
                trail["trail_name"], call.execution_target_name, call.execution_target_id
            ),
        );
    }
    data["trails"] = Value::Array(trails);
    done(call, data, action)
}
fn score(values: &[Decimal], avg: Decimal) -> (i32, i32, &'static str) {
    let Some(&last) = values.last() else {
        return (50, 0, "unknown");
    };
    let base = if avg.is_zero() {
        100
    } else {
        [
            (5, 95),
            (10, 85),
            (15, 75),
            (25, 60),
            (50, 45),
            (100, 30),
            (250, 15),
        ]
        .into_iter()
        .find(|(lim, _)| avg < Decimal::from(*lim))
        .map_or(0, |(_, score)| score)
    };
    let (adjustment, trend) = if last >= avg {
        (
            0,
            if last == avg {
                "at_average"
            } else {
                "above_average"
            },
        )
    } else if values.len() > 1 && values.windows(2).all(|pair| pair[1] < pair[0]) {
        (25, "decreasing")
    } else if last.is_zero() {
        (20, "below_average")
    } else if avg.is_zero() || last / avg <= Decimal::new(50, 2) {
        (15, "below_average")
    } else if last / avg <= Decimal::new(75, 2) {
        (10, "below_average")
    } else {
        (5, "below_average")
    };
    ((base + adjustment).min(100), adjustment, trend)
}
pub(in crate::providers::aws) async fn run(
    call: &Invocation,
    session: &RegionalSession,
) -> RunResult<TaskResult> {
    let accounts = accounts(call)?;
    let monthly = collect(session, &period(3), None).await;
    if let Err(error) = &monthly {
        anvil_task_contract::log(
            "WARNING",
            format_args!("Cost Explorer unavailable: {error}"),
        );
    }
    let mut signals = json!({});
    for account in accounts {
        let id = account["account_id"].as_str().unwrap();
        signals[id] = match &monthly {
            Err(error) => {
                json!({"avg_monthly_cost_3m":null,"total_cost_3m":null,"monthly_costs":[],"cost_score":50,"cost_score_adjustment":0,"cost_trend":"unknown","warnings":[format!("Cost Explorer unavailable: {error}")]})
            }
            Ok(months) => {
                let values: Vec<_> = months
                    .values()
                    .map(|monthly_costs| monthly_costs.get(id).copied().unwrap_or_default())
                    .collect();
                let period_count = values.len();
                let total = values.iter().sum::<Decimal>();
                let avg = total / Decimal::from(period_count.max(1));
                let (score, adjustment, trend) = score(&values, avg);
                let costs: Vec<_> = months
                    .keys()
                    .zip(values)
                    .map(|(month, cost)| json!({"month":month,"cost":currency(cost)}))
                    .collect();
                let warnings:Vec<_>=(period_count<3).then(||format!("Cost Explorer returned {period_count} of 3 expected monthly periods for account {id}")).into_iter().collect();
                json!({"avg_monthly_cost_3m":currency(avg),"total_cost_3m":currency(total),"monthly_costs":costs,"cost_score":score,"cost_score_adjustment":adjustment,"cost_trend":trend,"warnings":warnings})
            }
        };
    }
    done(
        call,
        json!({"signals_by_account":signals}),
        format!(
            "Collected cost signals for {} AWS account(s)",
            accounts.len()
        ),
    )
}
