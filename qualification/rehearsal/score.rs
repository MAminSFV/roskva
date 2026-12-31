// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
//! Acceptance policy for the M5 observation trials. No publication or timing approval.
use roskva_profile::profile::{PresenceState, STALE_CODE};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    path::Path,
};

#[cfg(test)]
#[path = "tests.rs"]
mod tests;

const FAST: &str = "rmw_fastrtps_cpp";
const ZENOH: &str = "rmw_zenoh_cpp";
const RMWS: [&str; 3] = [FAST, "rmw_cyclonedds_cpp", ZENOH];
const UID: &str = "ros2-observation";
type Result<T> = std::result::Result<T, String>;

fn require(verified: bool, message: &str) -> Result<()> {
    if verified {
        Ok(())
    } else {
        Err(message.to_owned())
    }
}

fn read(root: &Path, path: &str) -> Result<Value> {
    let file = root.join(path);
    let bytes = fs::read(&file).map_err(|e| format!("{}: {e}", file.display()))?;
    serde_json::from_slice(&bytes).map_err(|e| format!("{}: {e}", file.display()))
}

fn hex(value: &str, n: usize) -> bool {
    value.len() == n
        && value
            .bytes()
            .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
}

fn text<'a>(data: &'a Value, field: &str) -> Result<&'a str> {
    data[field]
        .as_str()
        .filter(|s| !s.is_empty())
        .ok_or_else(|| format!("invalid {field}"))
}

fn count(data: &Value, field: &str) -> Result<u64> {
    data[field]
        .as_u64()
        .ok_or_else(|| format!("invalid {field}"))
}

fn number(data: &Value, field: &str) -> Result<f64> {
    data[field]
        .as_f64()
        .filter(|n| n.is_finite() && *n > 0.0)
        .ok_or_else(|| format!("invalid {field}"))
}

// Each pair specifies the panel and the number of independent queries made by
// its witness. Some negative controls deliberately return an empty result.
#[derive(Clone, Copy, PartialEq)]
enum Dashboard {
    Replay,
    Live,
    Nav2,
}

impl Dashboard {
    fn queries(self) -> &'static [(u64, usize)] {
        match self {
            Self::Replay => &[
                (6, 2),
                (7, 6),
                (18, 4),
                (19, 2),
                (20, 4),
                (21, 11),
                (22, 1),
                (23, 5),
                (25, 3),
                (26, 1),
                (28, 6),
            ],
            Self::Live => &[
                (6, 6),
                (7, 2),
                (12, 4),
                (15, 3),
                (18, 1),
                (20, 4),
                (21, 5),
                (22, 1),
                (23, 1),
            ],
            Self::Nav2 => &[(7, 1), (13, 1), (14, 1), (18, 1)],
        }
    }
}

fn planner_history(rows: &[Value], dashboard: Dashboard, scope: &str) -> Result<()> {
    use PresenceState::{Missing, Pending, Unknown, Visible};
    let planner = if dashboard == Dashboard::Live {
        format!("/{scope}/robot1/planner")
    } else {
        "/robot1/planner".to_owned()
    };
    require(
        rows.len() == 1 && rows[0]["metric"]["ros2_node"] == planner,
        "wrong planner history",
    )?;
    let samples = rows[0]["values"].as_array().ok_or("no timeline samples")?;
    let mut history = Vec::new();
    let mut previous = 0.;
    for sample in samples {
        let stamp = sample[0].as_f64().ok_or("invalid timeline timestamp")?;
        require(stamp > previous, "unordered timeline")?;
        previous = stamp;
        let state = sample[1]
            .as_str()
            .and_then(|s| s.parse::<i64>().ok())
            .ok_or("invalid timeline state")?;
        // A live export can miss the single pending poll. Replay is deterministic.
        if dashboard == Dashboard::Live && state == Pending as i64 {
            continue;
        }
        if history.last() != Some(&state) {
            history.push(state);
        }
    }
    let expected = match dashboard {
        Dashboard::Replay => &[
            Visible as i64,
            Pending as i64,
            Missing as i64,
            Unknown as i64,
            Visible as i64,
            STALE_CODE,
        ][..],
        _ => &[Visible as i64, Missing as i64, Visible as i64, STALE_CODE][..],
    };
    require(
        history == expected,
        "planner timeline disagrees with the incident",
    )
}

fn response_rows(rows: &[Value], panel: u64, scope: &str, instance: &str) -> Result<()> {
    for row in rows {
        if panel == 7 {
            require(
                row["stream"]["ros2_scope"] == scope
                    && row["values"].as_array().is_some_and(|v| !v.is_empty()),
                "missing or cross-scope logs",
            )?;
        } else {
            // Panel 28 aggregates log counts across streams and has no metric labels.
            if panel != 28 {
                require(
                    row["metric"]["ros2_scope"] == scope && row["metric"]["instance"] == instance,
                    "cross-scope metric or wrong agent instance",
                )?;
            }
            require(
                row["value"].as_array().is_some_and(|v| v.len() == 2)
                    || row["values"].as_array().is_some_and(|v| !v.is_empty()),
                "missing metric samples",
            )?;
        }
    }
    Ok(())
}

fn panels(report: &Value, dashboard: Dashboard, scope: &str) -> Result<()> {
    let required = dashboard.queries();
    let queries = report["queries"]
        .as_array()
        .ok_or("missing query evidence")?;
    let selector = |name: &str| format!(r#"ros2_scope=~"{}""#, name.replace('.', r"\\."));
    let primary = selector(scope);
    let instance = if dashboard == Dashboard::Live {
        scope
    } else {
        text(report, "instance")?
    };
    let control = if dashboard == Dashboard::Replay {
        let name = text(report, "control")?;
        require(
            name != scope && name == scope.replace('.', "X"),
            "wrong replay control",
        )?;
        Some(selector(name))
    } else {
        None
    };
    let mut controls = 0;
    let mut actual = BTreeMap::new();
    let mut populated = BTreeSet::new();
    for query in queries {
        let panel = count(query, "panel")?;
        let expression = text(&query["params"], "query")?;
        let rows = query["rows"].as_array().ok_or("missing query rows")?;
        require(
            query.get("error").is_none()
                && (expression.contains(&primary)
                    ^ control.as_ref().is_some_and(|c| expression.contains(c)))
                && !expression.contains("${"),
            "failed, unresolved or cross-scope dashboard query",
        )?;
        let selected = if expression.contains(&primary) {
            scope
        } else {
            controls += 1;
            text(report, "control")?
        };
        response_rows(rows, panel, selected, instance)?;
        if panel == 22 {
            require(selected == scope, "unexpected timeline control")?;
            planner_history(rows, dashboard, scope)?;
        }
        *actual.entry(panel).or_insert(0) += 1;
        if !rows.is_empty() {
            populated.insert(panel);
        }
    }
    require(
        controls == if control.is_some() { 6 } else { 0 }
            && actual == required.iter().copied().collect()
            && required.iter().all(|(panel, _)| {
                populated.contains(panel) != (dashboard == Dashboard::Nav2 && *panel == 18)
            }),
        "incomplete dashboard panel evidence",
    )
}

#[derive(Deserialize)]
struct Measurement {
    published: u64,
    received: u64,
    elapsed_ns: u64,
    otlp_bytes: u64,
    metric_batches: u64,
    samples: u64,
    peak_rss_bytes: u64,
    agent_peak_rss_bytes: u64,
    observer_peak_rss_bytes: u64,
}

impl Measurement {
    fn parse(row: &Value) -> Result<Self> {
        let m: Self = serde_json::from_value(row.clone()).map_err(|e| e.to_string())?;
        require(
            m.published == 80
                && m.received == m.published
                && m.samples == m.published
                && m.metric_batches >= 2
                && m.otlp_bytes > 0
                && m.elapsed_ns >= (m.published - 1) * 50_000_000,
            "incomplete matched workload",
        )?;
        let (a, b) = (m.agent_peak_rss_bytes, m.observer_peak_rss_bytes);
        require(
            a > 0
                && b > 0
                && a.max(b) <= m.peak_rss_bytes
                && a.checked_add(b).is_some_and(|sum| m.peak_rss_bytes <= sum),
            "inconsistent resident memory samples",
        )?;
        Ok(m)
    }
    fn bandwidth(&self) -> f64 {
        self.otlp_bytes as f64 * 1e9 / self.elapsed_ns as f64
    }
}

fn comparison(data: &Value) -> Result<Value> {
    let baseline = Measurement::parse(&data["explicit"])?;
    let profile = Measurement::parse(&data["profile"])?;
    let churn = &data["churn"];
    for field in ["cycles", "attachments", "detachments", "received"] {
        require(count(churn, field)? == 3, "incomplete wildcard churn")?;
    }
    require(churn["excluded_readers"] == 0, "excluded reader matched")?;
    Ok(json!({
        "explicit_otlp_bytes_per_s":baseline.bandwidth(), "profile_otlp_bytes_per_s":profile.bandwidth(),
        "explicit_peak_rss_bytes":baseline.peak_rss_bytes, "profile_peak_rss_bytes":profile.peak_rss_bytes,
        "otlp_ratio":profile.bandwidth()/baseline.bandwidth(),
        "rss_ratio":profile.peak_rss_bytes as f64 / baseline.peak_rss_bytes as f64
    }))
}

fn live(data: &Value, rmw: &str, dashboard: bool, scopes: &mut BTreeSet<String>) -> Result<()> {
    require(
        data["passed"] == true
            && data["rmw"] == rmw
            && data["domain"] == if dashboard { 64 } else { 63 },
        "live trial identity or result mismatch",
    )?;
    let trials = data["trials"].as_array().ok_or("no live trials")?;
    require(trials.len() == 2, "expected both log policies")?;
    let (matched, coverage) = if rmw == ZENOH {
        (json!([1, 2, 1]), json!([1, 1, 1]))
    } else {
        (json!([0, 1, 1]), json!([3, 2, 1]))
    };
    for (i, t) in trials.iter().enumerate() {
        let scope = text(t, "scope")?;
        require(scopes.insert(scope.to_owned()), "reused trial scope")?;
        require(
            t["logs"] == (i == 1)
                && t["visible"] == json!([1, 2, 1])
                && t["matched"] == matched
                && t["coverage"] == coverage
                && t["retired"] == true
                && t["receipts"] == 1,
            "unexpected reader lifetime or writer coverage",
        )?;
        let filtered = count(t, "filtered")?;
        require(
            if i == 0 {
                t["accepted"] == 0 && filtered == 0
            } else {
                t["accepted"] == 2 && filtered >= 3
            },
            "log policy evidence mismatch",
        )?;
    }
    let on = &trials[1];
    let phases = on["phases"].as_array().ok_or("missing node snapshots")?;
    let visible = PresenceState::Visible as i64;
    let missing = PresenceState::Missing as i64;
    require(phases.len() == 3, "expected three planner snapshots")?;
    for (p, (state, writers)) in phases
        .iter()
        .zip([(visible, 1), (missing, 0), (visible, 1)])
    {
        require(
            p["state"] == state && p["graph_nodes"] == 4 && p["plan_publishers"] == writers,
            "planner or plan writers disagree with stable graph",
        )?;
    }
    let times = &on["log_times"];
    let incident = [
        number(&phases[0], "poll")?,
        number(&phases[1], "receipt")?,
        number(&phases[1], "poll")?,
        number(times, "allowed-warning")? / 1e9,
        number(&phases[2], "poll")?,
        number(times, "allowed-error")? / 1e9,
    ];
    require(
        incident[0] < incident[1]
            && incident[1] <= incident[2]
            && incident[2..].windows(2).all(|w| w[0] < w[1]),
        "uncorrelated receipt, warning or recovery",
    )?;
    if dashboard {
        let g = &data["grafana"];
        require(
            g["passed"] == true
                && g["scope"] == on["scope"]
                && g["uid"] == UID
                && g["timeline"] == json!([visible, missing, visible, STALE_CODE])
                && g["graph_nodes"] == json!([4, 4, 4])
                && g["plan_publishers"] == json!([1, 0, 1])
                && g["scan_received"] == true
                && g["warning"] == true
                && number(g, "stale")? > incident[5],
            "incomplete Grafana incident",
        )?;
        panels(g, Dashboard::Live, text(on, "scope")?)?;
    }
    Ok(())
}

fn denial(data: &Value, variant: &str, domain: u64) -> Result<()> {
    require(
        data["strategy"] == "Enforce"
            && data["selection"] == "profile"
            && data["variant"] == variant
            && data["verdict"] == "pass"
            && data["middleware"] == FAST
            && data["domain"] == domain
            && data["direct_dds_control"]
                == json!({"public_reader":true,"private_reader":"RCLError"})
            && data["authorized_witness"] == json!({"public":30,"private":30})
            && data["observer_export"] == json!({"public_receipts":31,"private_receipts":0})
            && data["publisher_matched_readers"] == json!([2, 1])
            && data["profile_selected"] == 2
            && data["profile_policy_denied"] == 1
            && hex(text(data, "signed_permissions_sha256")?, 64),
        "missing signed reader denial or positive control",
    )?;
    for key in [
        "denied_topic_absent_from_otlp",
        "denied_name_absent_from_combined_local_output",
        "canaries_absent_from_wire_and_adapter_diagnostics",
        "profile_fresh",
        "profile_verified_reader_denials",
    ] {
        require(data[key] == true, key)?;
    }
    Ok(())
}

fn nav2(data: &Value) -> Result<()> {
    let spans = count(data, "timer_spans")?;
    require(
        data["passed"] == true
            && data["plans"] == 3
            && data["middleware"] == FAST
            && data["domain"] == 91
            && data["ros_distro"] == "lyrical"
            && text(data, "scope")?.starts_with("nav2-")
            && data["deadline_checks"] == spans
            && spans >= 16
            && data["injected_late"] == true
            && (1..=spans).contains(&count(data, "late_completions")?)
            && count(data, "max_boundary_error_ns")? <= 250_000
            && data["dashboard_uid"] == UID
            && count(data, "info_logs")? > 0
            && data["timer_panels"] == json!([13, 14]),
        "stock Nav2 acceptance incomplete",
    )?;
    panels(data, Dashboard::Nav2, text(data, "scope")?)
}

fn check_run(run: &Value, cpu: &str, revision: &str) -> Result<()> {
    let id = &run["candidate"];
    require(
        matches!(cpu, "amd64" | "arm64")
            && id["arch"] == cpu
            && id["system"] == "linux"
            && id["distribution"] == "runtime"
            && id["ros_distro"] == "lyrical"
            && id["version"] == env!("CARGO_PKG_VERSION")
            && (hex(revision, 40) || revision == "local-workspace")
            && id["revision"] == revision
            && run["schema"] == 1
            && run["completed"] == true,
        "incomplete or wrong candidate",
    )?;
    for key in [
        "agent_sha256",
        "zip_sha256",
        "deb_sha256",
        "library_sha256",
        "cargo_lock_sha256",
        "dashboard_sha256",
        "fixtures_sha256",
    ] {
        require(hex(text(id, key)?, 64), key)?;
    }
    for image in ["ros_image", "nav_image"] {
        require(
            text(id, image)?
                .strip_prefix("sha256:")
                .is_some_and(|id| hex(id, 64)),
            image,
        )?;
    }
    let steps = &run["steps"];
    for step in RMWS
        .into_iter()
        .chain(["backend", "install", "security", "nav2"])
    {
        let image = if step == "nav2" {
            "nav_image"
        } else {
            "ros_image"
        };
        require(
            steps[step]["exit"] == 0 && text(&steps[step], "image")? == text(id, image)?,
            step,
        )?;
    }
    Ok(())
}

pub fn host(cpu: &str, revision: &str, root: &Path) -> Result<Value> {
    let run = read(root, "run.json")?;
    check_run(&run, cpu, revision)?;
    let id = &run["candidate"];
    let evidence = |path: &str| -> Result<Value> {
        let data = read(root, path)?;
        require(
            data["agent_sha256"] == id["agent_sha256"],
            &format!("wrong agent in {path}"),
        )?;
        Ok(data)
    };
    let probe = evidence("backend/smoke.json")?;
    for key in ["graph", "warning", "dispatch"] {
        let field = if key == "dispatch" {
            "trace_ids"
        } else {
            "samples"
        };
        require(
            probe["observations"][key][field]
                .as_array()
                .is_some_and(|s| !s.is_empty()),
            key,
        )?;
    }
    let replay = evidence("backend/replay.json")?;
    let observations = &replay["observations"];
    require(
        observations["passed"] == true && observations["uid"] == UID,
        "dashboard replay failed",
    )?;
    panels(observations, Dashboard::Replay, text(&replay, "scope")?)?;
    let mut scopes = BTreeSet::new();
    live(&evidence("install/live.json")?, FAST, false, &mut scopes)?;
    let mut comparisons = BTreeMap::new();
    for rmw in RMWS {
        live(
            &evidence(&format!("{rmw}/live.json"))?,
            rmw,
            true,
            &mut scopes,
        )
        .map_err(|e| format!("{rmw}: {e}"))?;
        let load = evidence(&format!("{rmw}/load.json"))?;
        require(
            load["rmw"] == rmw && load["domain"] == 64,
            "wrong comparison target",
        )?;
        comparisons.insert(rmw, comparison(&load)?);
    }
    for (domain, variant) in (131..).zip(["literal", "wildcard", "default-deny"]) {
        denial(
            &evidence(&format!("security/{variant}.json"))?,
            variant,
            domain,
        )?;
    }
    nav2(&evidence("nav2/nav2.json")?)?;
    Ok(json!({"candidate":id,"comparisons":comparisons,"result":"host passed"}))
}

pub fn matrix(revision: &str, amd: &Path, arm: &Path) -> Result<Value> {
    let x = host("amd64", revision, amd)?;
    let a = host("arm64", revision, arm)?;
    for key in ["cargo_lock_sha256", "dashboard_sha256", "fixtures_sha256"] {
        require(
            x["candidate"][key] == a["candidate"][key],
            &format!("mixed matrix inputs for {key}"),
        )?;
    }
    require(
        x["candidate"]["agent_sha256"] != a["candidate"]["agent_sha256"],
        "reused agent across CPUs",
    )?;
    Ok(
        json!({"amd64":x,"arm64":a,"result":"observation rehearsal passed","release_approved":false}),
    )
}
