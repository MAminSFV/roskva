// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
//! Offline scorer. Keep the operator binary and its published crate independent of qualification.
#[path = "../../qualification/rehearsal/score.rs"]
mod score;

use std::{env, path::Path, process::ExitCode};

fn main() -> ExitCode {
    let args: Vec<_> = env::args().skip(1).collect();
    let result = match args.as_slice() {
        [revision, amd, arm] => score::matrix(revision, Path::new(amd), Path::new(arm)),
        [flag, cpu, revision, folder] if flag == "--cpu" => {
            score::host(cpu, revision, Path::new(folder))
        }
        _ => Err("expected REVISION AMD64_DIR ARM64_DIR or --cpu CPU REVISION DIR".into()),
    };
    match result {
        Ok(report) => {
            println!("{}", serde_json::to_string_pretty(&report).unwrap());
            ExitCode::SUCCESS
        }
        Err(message) => {
            eprintln!("M5 incomplete: {message}");
            ExitCode::FAILURE
        }
    }
}
