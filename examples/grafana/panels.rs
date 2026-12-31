// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
//! Grafana schema and layout primitives. Signal-specific behavior is in the
//! view modules, with no dependency on grid coordinates.
use serde_json::{Value, json};

pub const OBSERVER: &str = "{{ros2_scope}} · {{instance}}";
pub const TOPIC: &str = "{{ros2_topic}} · {{ros2_scope}} · {{instance}}";

pub fn mimir() -> Value {
    json!({"type":"prometheus","uid":"mimir"})
}

#[derive(Default)]
pub struct Grid {
    y: u32,
    panels: Vec<Value>,
}

impl Grid {
    pub fn row<const N: usize>(&mut self, height: u32, panels: [(u32, Value); N]) {
        let mut x = 0;
        for (w, mut panel) in panels {
            panel["gridPos"] = json!({"x":x, "y":self.y, "w":w, "h":height});
            self.panels.push(panel);
            x += w;
        }
        assert_eq!(x, 24);
        self.y += height;
    }

    pub fn finish(self) -> Vec<Value> {
        self.panels
    }
}

pub fn target(expr: &str, legend: &str, instant: bool) -> Value {
    json!({"refId":"A","expr":expr,"legendFormat":legend,"instant":instant,"range":!instant})
}

pub fn panel(id: u32, title: &str, kind: &str, description: &str, targets: Value) -> Value {
    json!({"id":id,"title":title,"type":kind,"description":description,
        "datasource":mimir(),"targets":targets,
        "fieldConfig":{"defaults":{"unit":"short"},"overrides":[]}})
}

pub fn history(
    id: u32,
    title: &str,
    description: &str,
    expr: &str,
    legend: &str,
    unit: &str,
) -> Value {
    let mut p = panel(
        id,
        title,
        "timeseries",
        description,
        json!([target(expr, legend, false)]),
    );
    p["fieldConfig"]["defaults"]["unit"] = json!(unit);
    p["options"] = json!({"tooltip":{"mode":"multi","sort":"desc"}});
    p
}

pub fn stat(
    id: u32,
    title: &str,
    description: &str,
    query: Value,
    unit: &str,
    empty: &str,
) -> Value {
    let mut p = panel(id, title, "stat", description, json!([query]));
    p["options"] = json!({"reduceOptions":{"calcs":["lastNotNull"],"values":false,"fields":""},
        "graphMode":"none","colorMode":"value"});
    p["fieldConfig"]["defaults"] = json!({"unit":unit,"noValue":empty,
        "color":{"mode":"fixed","fixedColor":"blue"}});
    p
}

pub fn warn_positive(mut p: Value, color: &str) -> Value {
    let defaults = &mut p["fieldConfig"]["defaults"];
    defaults["color"] = json!({"mode":"thresholds"});
    defaults["thresholds"] = json!({"mode":"absolute","steps":[
        {"value":null,"color":"blue"},{"value":1e-15,"color":color}]});
    p
}

pub fn mappings(values: &[(i64, &str, &str)]) -> Value {
    let mut options = json!({});
    for (i, (code, text, color)) in values.iter().enumerate() {
        options[code.to_string()] = json!({"index":i, "text":text, "color":color});
    }
    json!([{"type":"value","options":options}])
}

pub fn mapped(mut p: Value, values: &[(i64, &str, &str)]) -> Value {
    p["fieldConfig"]["defaults"]["mappings"] = mappings(values);
    p
}
