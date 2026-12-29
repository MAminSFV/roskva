# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Check the four controlled shutdowns against the prediction frozen before launch."""
import argparse
import json
from pathlib import Path


def audit(root):
    def read(where):
        return json.loads((root / where).read_bytes())

    plan = read("plan.json")
    expected = {"loop": (0, "clean"), "constructor": (1, "invalid_context_waitset")}
    pairs = {(site, mode) for site in expected for mode in ("stock", "automatic")}
    if len(plan["case_order"]) != 4 or {tuple(pair) for pair in plan["case_order"]} != pairs:
        raise ValueError("trial is missing a planned mode or location")
    reports = {}
    for site, mode in plan["case_order"]:
        case = Path(site + "-" + mode)
        entered, resumed = read(case / "at-location.json"), read(case / "release.json")
        claimed, shutdown = read(case / "verdict.json"), read(case / "shutdown.json")
        command, witness = read(case / "command.json"), read(case / "wheel-witness.json")
        log = (root / case / "wheel.log").read_text()
        rc, disposition = expected[site]
        checks = {
            "application": witness["reply"] == 42 and witness["published_tick"] == 71 and 71 in witness["observed_feedback"],
            "same_wheel": entered["pid"] == resumed["pid"] == witness["wheel_pid"],
            "location": entered["statement"] == plan["sites"][site] and entered["context_ok"] and not resumed["context_ok"]
                        and entered["monotonic_ns"] < resumed["monotonic_ns"],
            "launcher": ("--strict" in command) == (mode == "automatic") and "--profile" not in command,
            "shutdown": shutdown == {"signal": "SIGTERM", "sent_to_running_process": True, "exit_code": rc, "forced": False},
            "prediction": claimed["controlled"] and claimed["outcome"] == plan["prediction"][site] == disposition,
            "traceback": ("RCLError: failed to initialize wait set" in log) == (site == "constructor"),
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
