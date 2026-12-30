# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Require the shutdown fault in the control and a clean exit in the normal example."""
import argparse
import hashlib
import json
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[1]


def audit(root):
    def read(where):
        return json.loads((root / where).read_bytes())

    plan = read("plan.json")
    entries = {"shipped": SOURCE / "examples/wheel-controller/controller.py",
               "reference": SOURCE / "qualification/ros_userland_shutdown_reference.py"}
    hashes = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in entries.items()}
    if plan["wheel_sha256"] != hashes["shipped"] or plan["reference_sha256"] != hashes["reference"]:
        raise ValueError("shutdown fixture differs from the reviewed source")
    sites = {"loop": "while executor.context.ok():", "constructor": "wait_set = _rclpy.WaitSet("}
    cases = {(fixture, site, mode) for fixture in entries for site in sites for mode in ("stock", "automatic")}
    if (plan["sites"] != sites or len(plan["case_order"]) != len(cases)
            or {tuple(case) for case in plan["case_order"]} != cases):
        raise ValueError("trial is missing a planned fixture, mode or location")
    reports = {}
    for fixture, site, mode in plan["case_order"]:
        case = Path(f"{fixture}-{site}-{mode}")
        entered, resumed = read(case / "at-location.json"), read(case / "release.json")
        claimed, shutdown = read(case / "verdict.json"), read(case / "shutdown.json")
        command, witness = read(case / "command.json"), read(case / "wheel-witness.json")
        log = (root / case / "wheel.log").read_text()
        probe = command[command.index("--probe") + 1:] if "--probe" in command else []
        fault = fixture == "reference" and site == "constructor"
        rc, disposition = (1, "invalid_context_waitset") if fault else (0, "clean")
        checks = {
            "fixture": entered["entry_sha256"] == hashes[fixture] and probe[:2] == [fixture, site],
            "application": witness["reply"] == 42 and witness["published_tick"] == 71 and 71 in witness["observed_feedback"],
            "same_wheel": entered["pid"] == resumed["pid"] == witness["wheel_pid"],
            "location": entered["statement"] == plan["sites"][site] and entered["context_ok"] and not resumed["context_ok"]
                        and entered["monotonic_ns"] < resumed["monotonic_ns"],
            "launcher": ("--strict" in command) == (mode == "automatic") and "--profile" not in command,
            "shutdown": shutdown == {"signal": "SIGTERM", "sent_to_running_process": True, "exit_code": rc, "forced": False},
            "prediction": claimed["controlled"] and claimed["outcome"] == plan["prediction"][fixture][site] == disposition,
            "traceback": ("RCLError: failed to initialize wait set" in log) == fault,
        }
        if mode == "automatic":
            routes = read(case / "packet-counts.json")
            checks["callback_export"] = all(routes.get("/v1/" + signal, 0) > 0 for signal in ("traces", "metrics"))
        reports[str(case)] = checks
    return {"checks": reports, "verdict": "pass" if all(all(v.values()) for v in reports.values()) else "fail"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = audit(args.trial)
    with args.out.open("x") as target:
        target.write(json.dumps(result, indent=2) + "\n")
    print(result["verdict"])
    raise SystemExit(int(result["verdict"] != "pass"))
