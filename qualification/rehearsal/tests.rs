// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
//! Synthetic witnesses exercise the offline release gate without ROS or Docker.
use super::*;
use std::path::PathBuf;

const REVISION: &str = "0123456789abcdef0123456789abcdef01234567";

fn queries(dashboard: Dashboard, scope: &str) -> Vec<Value> {
    let mut queries = Vec::new();
    for &(id, n) in dashboard.queries() {
        for _ in 0..n {
            let selected = if dashboard == Dashboard::Replay && queries.len() < 6 {
                "labX1"
            } else {
                scope
            };
            let instance = if dashboard == Dashboard::Live {
                scope
            } else {
                "agent"
            };
            let mut labels = json!({"ros2_scope":selected,"instance":instance});
            let rows = match id {
                18 if dashboard == Dashboard::Nav2 => json!([]),
                7 => json!([{"stream":{"ros2_scope":selected},"values":[["123","line"]]}]),
                22 => {
                    let states = if dashboard == Dashboard::Live {
                        labels["ros2_node"] = json!(format!("/{scope}/robot1/planner"));
                        vec![2, 3, 4, 2, 5]
                    } else {
                        labels["ros2_node"] = json!("/robot1/planner");
                        vec![2, 3, 4, 0, 2, 5]
                    };
                    let values: Vec<_> = states
                        .iter()
                        .enumerate()
                        .map(|(i, state)| (i + 1, state.to_string()))
                        .collect();
                    json!([{"metric":labels,"values":values}])
                }
                _ => json!([{"metric":labels,"value":[1,"1"]}]),
            };
            let expr = format!(r#"ros2_scope=~"{}""#, selected.replace('.', r"\\."));
            queries.push(json!({"panel":id,"rows":rows,"params":{"query":expr}}));
        }
    }
    queries
}

fn incident(rmw: &str, domain: u64) -> Value {
    let prefix = format!("{rmw}-{domain}");
    let mut off = json!({"scope":prefix,"logs":false,"retired":true,"receipts":1,
        "visible":[1,2,1],"matched":[0,1,1],"coverage":[3,2,1],"accepted":0,"filtered":0});
    if rmw == ZENOH {
        off["matched"] = json!([1, 2, 1]);
        off["coverage"] = json!([1, 1, 1]);
    }
    let mut on = off.clone();
    on["scope"] = json!(format!("{prefix}-on"));
    on["logs"] = json!(true);
    on["accepted"] = json!(2);
    on["filtered"] = json!(3);
    on["log_times"] =
        json!({"allowed-warning":4_000_000_000_u64,"allowed-error":6_000_000_000_u64});
    on["phases"] = json!([
        {"poll":1,"graph_nodes":4,"state":2,"plan_publishers":1},
        {"poll":3,"graph_nodes":4,"state":4,"plan_publishers":0,"receipt":2},
        {"poll":5,"graph_nodes":4,"state":2,"plan_publishers":1}
    ]);
    json!({"passed":true,"rmw":rmw,"domain":domain,"trials":[off,on],
        "grafana":{"passed":true,"uid":UID,"scope":on["scope"],"timeline":[2,4,2,5],
        "graph_nodes":[4,4,4],"plan_publishers":[1,0,1],"scan_received":true,"warning":true,
        "stale":10,"queries":queries(Dashboard::Live, on["scope"].as_str().unwrap())}})
}

fn workload(rmw: &str) -> Value {
    let baseline = json!({"published":80,"received":80,"samples":80,"elapsed_ns":4_000_000_000_u64,
        "metric_batches":2,"otlp_bytes":100,"peak_rss_bytes":80,
        "agent_peak_rss_bytes":50,"observer_peak_rss_bytes":50});
    let mut profile = baseline.clone();
    profile["elapsed_ns"] = json!(5_000_000_000_u64);
    profile["otlp_bytes"] = json!(250);
    profile["peak_rss_bytes"] = json!(100);
    json!({"rmw":rmw,"domain":64,"explicit":baseline,"profile":profile,
        "churn":{"cycles":3,"attachments":3,"detachments":3,"received":3,"excluded_readers":0}})
}

fn enforcement(variant: &str, domain: u64) -> Value {
    json!({"strategy":"Enforce","selection":"profile","verdict":"pass","middleware":FAST,
        "variant":variant,"domain":domain,"signed_permissions_sha256":"e".repeat(64),
        "direct_dds_control":{"public_reader":true,"private_reader":"RCLError"},
        "authorized_witness":{"public":30,"private":30},"observer_export":{"public_receipts":31,"private_receipts":0},
        "publisher_matched_readers":[2,1],"profile_selected":2,"profile_policy_denied":1,
        "denied_topic_absent_from_otlp":true,"denied_name_absent_from_combined_local_output":true,
        "canaries_absent_from_wire_and_adapter_diagnostics":true,"profile_fresh":true,
        "profile_verified_reader_denials":true})
}

fn pilot() -> Value {
    json!({"passed":true,"plans":3,"middleware":FAST,"domain":91,"ros_distro":"lyrical","scope":"nav2-123456ab",
        "timer_spans":16,"deadline_checks":16,"late_completions":1,"injected_late":true,"max_boundary_error_ns":250_000,
        "dashboard_uid":UID,"instance":"agent","info_logs":1,"timer_panels":[13,14],"queries":queries(Dashboard::Nav2, "nav2-123456ab")})
}

struct Evidence(PathBuf);

impl Drop for Evidence {
    fn drop(&mut self) {
        fs::remove_dir_all(&self.0).unwrap();
    }
}

fn write(root: &Path, path: &str, data: &Value) {
    let file = root.join(path);
    fs::create_dir_all(file.parent().unwrap()).unwrap();
    fs::write(file, serde_json::to_vec(data).unwrap()).unwrap();
}

fn evidence(cpu: &str, digest: &str) -> Evidence {
    let path = std::env::temp_dir().join(format!("roskva-test-{:016x}", getrandom::u64().unwrap()));
    fs::create_dir(&path).unwrap();
    let dir = Evidence(path);
    let agent = digest.repeat(64);
    let image = format!("sha256:{agent}");
    let mut run = json!({"schema":1,"completed":true,"candidate":{
        "version":env!("CARGO_PKG_VERSION"),"revision":REVISION,"arch":cpu,"system":"linux","distribution":"runtime","ros_distro":"lyrical",
        "ros_image":image,"nav_image":image,"agent_sha256":agent,"library_sha256":agent,"deb_sha256":agent,
        "zip_sha256":agent,"cargo_lock_sha256":"c".repeat(64),"dashboard_sha256":"d".repeat(64),
        "fixtures_sha256":"e".repeat(64)}});
    for phase in RMWS
        .into_iter()
        .chain(["backend", "install", "security", "nav2"])
    {
        run["steps"][phase] = json!({"image":image,"exit":0});
    }
    write(&dir.0, "run.json", &run);
    let save = |path: &str, mut data: Value| {
        data["agent_sha256"] = json!(agent);
        write(&dir.0, path, &data);
    };
    save(
        "backend/smoke.json",
        json!({"observations":{"graph":{"samples":[1]},"warning":{"samples":[1]},"dispatch":{"trace_ids":["id"]}}}),
    );
    save(
        "backend/replay.json",
        json!({"scope":"lab.1","observations":{"control":"labX1","instance":"agent","passed":true,"uid":UID,"queries":queries(Dashboard::Replay, "lab.1")}}),
    );
    save("install/live.json", incident(FAST, 63));
    for rmw in RMWS {
        save(&format!("{rmw}/live.json"), incident(rmw, 64));
        save(&format!("{rmw}/load.json"), workload(rmw));
    }
    for (domain, variant) in (131..).zip(["literal", "wildcard", "default-deny"]) {
        save(
            &format!("security/{variant}.json"),
            enforcement(variant, domain),
        );
    }
    save("nav2/nav2.json", pilot());
    dir
}

#[test]
fn matrix_binds_candidates_to_distinct_cpus_and_common_inputs() {
    let amd = evidence("amd64", "a");
    let arm = evidence("arm64", "b");
    let score = || matrix(REVISION, &amd.0, &arm.0);
    let result = score().unwrap();
    assert_eq!(result["release_approved"], false);
    for cpu in ["amd64", "arm64"] {
        for rmw in RMWS {
            let row = &result[cpu]["comparisons"][rmw];
            assert_eq!(row["otlp_ratio"], 2.0);
            assert_eq!(row["rss_ratio"], 1.25);
        }
    }
    assert!(matrix(REVISION, &arm.0, &amd.0).is_err());
    assert!(matrix("local-workspace", &amd.0, &arm.0).is_err());
    assert!(matrix(REVISION, &amd.0, &evidence("arm64", "a").0).is_err());
    let original = read(&arm.0, "run.json").unwrap();
    for (path, value) in [
        ("/candidate/dashboard_sha256", json!("a".repeat(64))),
        ("/candidate/zip_sha256", json!("incomplete")),
        ("/candidate/distribution", json!("fixture")),
        ("/candidate/nav_image", json!("unlocked")),
        ("/steps/install/exit", json!(1)),
        ("/steps/nav2/image", json!("unknown")),
        ("/completed", json!(false)),
    ] {
        let mut run = original.clone();
        *run.pointer_mut(path).unwrap() = value;
        write(&arm.0, "run.json", &run);
        assert!(score().is_err(), "{path}");
    }
    write(&arm.0, "run.json", &original);
    write(
        &arm.0,
        "nav2/nav2.json",
        &read(&amd.0, "nav2/nav2.json").unwrap(),
    );
    assert!(score().unwrap_err().contains("wrong agent"));
    fs::remove_file(arm.0.join("backend/replay.json")).unwrap();
    assert!(score().unwrap_err().contains("replay.json"));
}

fn rejects(data: Value, check: impl Fn(&Value) -> Result<()>, changes: &[(&str, Value)]) {
    check(&data).unwrap();
    for (path, value) in changes {
        let mut bad = data.clone();
        *bad.pointer_mut(path).unwrap() = value.clone();
        assert!(check(&bad).is_err(), "{path}");
    }
}

#[test]
fn live_requires_distinct_scopes_log_policy_and_ordered_recovery() {
    let trial = incident(FAST, 64);
    let mut scopes = BTreeSet::new();
    live(&trial, FAST, true, &mut scopes).unwrap();
    assert!(live(&trial, FAST, true, &mut scopes).is_err());
    rejects(
        trial,
        |d| live(d, FAST, true, &mut BTreeSet::new()),
        &[
            ("/trials/0/accepted", json!(1)),
            ("/trials/1/filtered", json!(2)),
            ("/trials/1/matched", json!([1, 2, 1])),
            ("/trials/1/retired", json!(false)),
            ("/trials/1/phases/1/state", json!(2)),
            ("/trials/1/phases/2/plan_publishers", json!(0)),
            ("/trials/1/phases/1/receipt", json!(5)),
            ("/grafana/timeline", json!([2, 4, 2])),
            ("/grafana/scope", json!("other")),
            ("/grafana/stale", json!(5)),
            ("/grafana/queries/0", json!({"error":"timeout"})),
            ("/grafana/queries/0/params/query", json!("${scope}")),
            ("/grafana/queries/1/panel", json!(7)),
            ("/grafana/queries/0/params/query", json!("wrong scope")),
            ("/grafana/queries/26/rows", json!([])),
            (
                "/grafana/queries/0/rows/0/metric/ros2_scope",
                json!("sibling"),
            ),
            ("/grafana/queries/0/rows/0/metric/instance", json!("other")),
            (
                "/grafana/queries/6/rows/0/stream/ros2_scope",
                json!("other"),
            ),
            ("/grafana/queries/6/rows/0/values", json!([])),
            ("/grafana/queries/25/rows/0/values/2/1", json!("2")),
            ("/grafana/queries/25/rows/0/values/4/1", json!("4")),
            ("/grafana/queries/25/rows/0/values/2/0", json!(1)),
            (
                "/grafana/queries/25/rows/0/metric/ros2_node",
                json!("/other"),
            ),
        ],
    );
}

#[test]
fn load_requires_matched_receipts_churn_and_valid_simultaneous_peaks() {
    rejects(
        workload(FAST),
        |d| comparison(d).map(drop),
        &[
            ("/explicit/received", json!(79)),
            ("/profile/samples", json!(0)),
            ("/profile/metric_batches", json!(1)),
            ("/profile/elapsed_ns", json!(0)),
            ("/profile/elapsed_ns", json!(3_949_999_999_u64)),
            ("/profile/otlp_bytes", json!(-1)),
            ("/profile/peak_rss_bytes", json!(101)),
            ("/profile/agent_peak_rss_bytes", json!(u64::MAX)),
            ("/explicit/peak_rss_bytes", json!(49)),
            ("/churn/detachments", json!(2)),
            ("/churn/excluded_readers", json!(1)),
        ],
    );
}

#[test]
fn denial_requires_controls_and_no_leakage() {
    rejects(
        enforcement("literal", 131),
        |d| denial(d, "literal", 131),
        &[
            ("/variant", json!("wildcard")),
            ("/strategy", json!("Permissive")),
            ("/authorized_witness/private", json!(0)),
            ("/direct_dds_control/private_reader", json!(true)),
            ("/observer_export/private_receipts", json!(1)),
            (
                "/canaries_absent_from_wire_and_adapter_diagnostics",
                json!(false),
            ),
        ],
    );
}

#[test]
fn nav2_requires_the_original_deadline_witnesses_and_dashboard() {
    rejects(
        pilot(),
        nav2,
        &[
            ("/plans", json!(2)),
            ("/injected_late", json!(false)),
            ("/max_boundary_error_ns", json!(250_001)),
            ("/late_completions", json!(0)),
            ("/deadline_checks", json!(15)),
            ("/info_logs", json!(0)),
            ("/queries/0/rows", json!(null)),
            ("/queries/3/rows", json!([{}])),
            ("/queries/1/rows", json!([])),
        ],
    );
}
