// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
//! Maintainer-only compiler. The operator stack loads the checked-in JSON.
mod nodes;
mod panels;
mod queries;
mod signals;
mod variables;

use serde_json::json;
use std::{env, fs, path::Path};

fn render() -> String {
    let mut grid = panels::Grid::default();
    nodes::summary(&mut grid);
    signals::domain_totals(&mut grid);
    nodes::add(&mut grid);
    signals::topics(&mut grid);
    signals::logs(&mut grid);
    signals::domain(&mut grid);
    signals::instrumented(&mut grid);
    let dashboard = json!({
        "uid":"ros2-observation","title":"Roskva · ROS 2 observation",
        "tags":["ros2"],"schemaVersion":40,"version":5,"timezone":"browser",
        "time":{"from":"now-15m","to":"now"},"refresh":"5s","graphTooltip":1,
        "templating":variables::controls(),"panels":grid.finish()
    });
    serde_json::to_string_pretty(&dashboard).unwrap() + "\n"
}

fn main() -> std::io::Result<()> {
    let path =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("deployment/grafana/dashboards/ros2.json");
    let content = render();
    match env::args().nth(1).as_deref() {
        Some("--write") => fs::write(path, content),
        Some("--check") if fs::read_to_string(path)?.replace("\r\n", "\n") == content => Ok(()),
        Some("--check") => Err(std::io::Error::other(
            "Dashboard drift. Run just dashboard-json",
        )),
        _ => Err(std::io::Error::other("Expected --write or --check")),
    }
}
