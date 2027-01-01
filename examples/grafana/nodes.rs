// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
use crate::{panels::*, queries as q};
use roskva_profile::profile::{PresenceState::*, STALE_CODE};
use serde_json::{Value, json};

const STATES: &[(i64, &str, &str)] = &[
    (Unknown as i64, "Unknown", "gray"),
    (Waiting as i64, "Waiting", "blue"),
    (Visible as i64, "Visible", "green"),
    (Pending as i64, "Pending", "orange"),
    (Missing as i64, "Missing", "red"),
    (STALE_CODE, "Stale", "purple"),
];

pub fn summary(grid: &mut Grid) {
    let health = stat(
        18,
        "Observer data",
        "At the end of the selected time range. A failed graph poll breaks the absence streak. Stale after three intervals, even if the agent also stopped.",
        target(&q::health(), OBSERVER, true),
        "short",
        "No recent profile",
    );
    let age = stat(
        19,
        "Last poll age",
        "Includes unsuccessful graph polls. Check this before interpreting counts.",
        target(&q::age(), OBSERVER, true),
        "s",
        "No recent poll",
    );
    let missing = stat(
        20,
        "Missing nodes",
        "Only the current selection on a fresh, available graph. Waiting and pending names are excluded.",
        target(&q::missing(), OBSERVER, true),
        "short",
        "No current rows",
    );
    let deferred = stat(
        27,
        "Deferred nodes",
        "Matched names outside the admission budget at the latest valid poll. Scope-wide, independent of display filters.",
        target(&q::deferred(), OBSERVER, true),
        "short",
        "No current poll",
    );
    grid.row(
        3,
        [
            (
                7,
                mapped(
                    health,
                    &[
                        (0, "Observer data stale", "purple"),
                        (1, "Graph unavailable", "orange"),
                        (2, "Fresh", "green"),
                    ],
                ),
            ),
            (5, age),
            (6, warn_positive(missing, "red")),
            (6, warn_positive(deferred, "orange")),
        ],
    );
}

fn table() -> Value {
    let mut p = panel(
        21,
        "Selected nodes",
        "table",
        "Click a name to focus its timeline. Instances count visible participants with this name. Last seen is local time. A dash means no observation. A missing name alone cannot establish a crash.",
        json!([
            {"refId":"A","expr":q::presence(),"instant":true,"range":false,"format":"table"},
            {"refId":"B","expr":q::instances(),"instant":true,"range":false,"format":"table"},
            {"refId":"C","expr":q::seen_ms(),"instant":true,"range":false,"format":"table"}
        ]),
    );
    // Merge on all shared identity fields, including agent and scope. Joining
    // only on node would silently combine rows for different runs or robots.
    p["transformations"] = json!([
        {"id":"merge","options":{}},
        {"id":"organize","options":{
            "excludeByName":{"Time":true,"job":true,"__name__":true},
            "indexByName":{"ros2_node":0,"Value #A":1,"Value #B":2,"Value #C":3,"ros2_scope":4,"robot_id":5,"instance":6},
            "renameByName":{"ros2_node":"Node","Value #A":"State","Value #B":"Instances","Value #C":"Last seen",
                "ros2_scope":"Scope","robot_id":"Robot","instance":"Agent"}
        }}
    ]);
    let focus = "/d/ros2-observation/roskva-c2b7-ros-2-observation?${__url_time_range}&${scope:queryparam}&${namespace:queryparam}&var-node=${__value.raw:percentencode}&${topic:queryparam}&${logger:queryparam}&${severity:queryparam}";
    p["fieldConfig"] = json!({"defaults":{"noValue":"—","custom":{"filterable":true}},
    "overrides":[
        {"matcher":{"id":"byName","options":"Node"},"properties":[
            {"id":"custom.width","value":300},{"id":"links","value":[{"title":"Focus this node","url":focus}]}]},
        {"matcher":{"id":"byName","options":"State"},"properties":[
            {"id":"custom.width","value":120},{"id":"mappings","value":mappings(STATES)},
            {"id":"custom.cellOptions","value":{"type":"color-text"}}]},
        {"matcher":{"id":"byName","options":"Instances"},"properties":[{"id":"custom.width","value":110}]},
        {"matcher":{"id":"byName","options":"Last seen"},"properties":[
            {"id":"custom.width","value":215},{"id":"unit","value":"dateTimeAsLocal"}]}
    ]});
    p["options"] =
        json!({"showHeader":true,"cellHeight":"sm","sortBy":[{"displayName":"State","desc":true}]});
    p
}

fn timeline() -> Value {
    let mut data = target(
        &q::presence(),
        "{{ros2_scope}} · {{instance}} · {{ros2_node}}",
        false,
    );
    data["interval"] = json!("1s");
    let mut empty = target(&q::no_history(), "Selection", false);
    empty["refId"] = json!("B");
    let mut p = panel(
        22,
        "Node presence",
        "state-timeline",
        "Drag over a transition to zoom every panel. Pending is one valid absence, Missing is two. A return to Visible means rediscovery. Gaps mean no samples. Zoom in for short transitions.",
        json!([data, empty]),
    );
    p["maxDataPoints"] = json!(1500);
    let mut bands = STATES.to_vec();
    bands.push((-1, "No node samples in range", "gray"));
    p["fieldConfig"]["defaults"] = json!({"mappings":mappings(&bands),
        "color":{"mode":"fixed","fixedColor":"gray"},
        "custom":{"fillOpacity":85,"lineWidth":0,"spanNulls":false}});
    p["options"] = json!({"mergeValues":true,"rowHeight":0.85,"showValue":"auto","alignValue":"center","pageSize":8,
        "legend":{"showLegend":true,"placement":"bottom","displayMode":"list"},"tooltip":{"mode":"single"}});
    p
}

pub fn add(grid: &mut Grid) {
    grid.row(6, [(24, table())]);
    grid.row(8, [(24, timeline())]);
}
