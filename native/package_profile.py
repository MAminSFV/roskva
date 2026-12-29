# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Bundle a qualified private provider, launcher, evidence and profile for deployment."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile

from launch_profile import digest, issue

# Preserve the parent provider, launcher and all license notices when changing middleware.
LINUX_COMPANION_FILES = ("lib/librclcpp.so", "launch_profile.py", "LICENSE", "NOTICE", "LICENSE.rclcpp", "NOTICE.rclcpp")


def verified_schedule(directory, runtime):
    """Replay both traced timer witnesses for the exact runtime being packaged."""
    sys.path.insert(0, str(Path(__file__).parent / "tests"))
    try:
        from handler_timing import DEADLINE_NS, LIMITS, check_schedule, compare, reset_bracket
    finally:
        sys.path.pop(0)
    limits = json.loads(LIMITS.read_bytes())
    members = []
    reference = None
    for executor in ("single-threaded", "multi-threaded"):
        for ordinary in (True, False):
            stem = ("stock-" if ordinary else "traced-") + executor
            path = directory / (stem + ".json")
            manifest = directory / (stem + ".manifest.json")
            report = json.loads(path.read_bytes())
            trial = json.loads(manifest.read_bytes())
            hashes = trial["hashes_before"]
            expected_mapping = {"container": True, "fixture": True, "stock": ordinary, "provider": not ordinary}
            if (report["verdict"] != "pass" or report["run_manifest"] != manifest.name or
                    report["executor"] != executor or trial["executor"] != executor or
                    report["ordinary_launch"] is not ordinary or trial["ordinary"] is not ordinary or
                    report["mapped_files_verified"] != expected_mapping or
                    (not ordinary and trial["runtime_profile"] != runtime) or
                    trial["schedule_deadline_ns"] != DEADLINE_NS or trial["limits"] != limits or
                    any(trial[k] != runtime[k] for k in ("host", "rmw", "rclcpp")) or
                    any(hashes[k] != runtime[k] for k in ("provider", "stock", "container")) or
                    report["hashes_after"] != hashes or report["unchanged_hashes_verified"] is not True):
                raise ValueError(f"{stem}: schedule evidence does not match the qualified runtime")
            inputs = (hashes["fixture"], hashes["agent"])
            if reference is not None and inputs != reference:
                raise ValueError("timer trials used different agents or fixtures")
            reference = inputs
            if ordinary:
                if report["spans"] or report["histogram_counts_by_kind"]:
                    raise ValueError("ordinary launch produced callback telemetry")
                reset_bracket(report["witness"], limits)
            else:
                witness, spans = report["witness"], report["spans"]
                if (compare(witness, spans, limits)["verdict"] != "pass" or
                        check_schedule(witness, spans, limits) != report["timer_schedule"]):
                    raise ValueError(f"{stem}: schedule replay failed")
            members.extend((path, manifest))
    return members


def package(output, provider, evidence, schedule_evidence=None):
    profile = issue(evidence)
    if digest(provider) != profile["runtime"]["provider"]:
        raise ValueError("provider differs from the binary exercised during qualification")
    if provider.name not in ("librclcpp.so", "librclcpp.dylib", "rclcpp.dll"):
        raise ValueError("provide the runtime library using its ordinary loader filename")
    schedule = []
    if schedule_evidence is not None:
        schedule = verified_schedule(schedule_evidence, profile["runtime"])
        profile["verified"]["timer_deadline"] = True
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        staged = Path(temp) / "qualified.zip"
        with ZipFile(staged, "w", compression=ZIP_DEFLATED) as archive:
            archive.write(provider.resolve(), f"lib/{provider.name}")
            archive.writestr("profile.json", json.dumps(profile, indent=2))
            archive.write(Path(__file__).with_name("launch_profile.py"), "launch_profile.py")
            archive.write(Path(__file__).with_name("README.md"), "README.md")
            root = Path(__file__).resolve().parents[1]
            for name in ("LICENSE", "NOTICE"):
                archive.write(root / name, name)
                upstream = name + ".rclcpp"
                archive.write(root / "adapters/rclcpp" / upstream, upstream)
            for path in evidence:
                report = json.loads(path.read_text())
                archive.write(path, f"evidence/{report['executor']}-{report['delivery']}.json")
            for path in schedule:
                archive.write(path, f"evidence/handler-timing/{path.name}")
        # Publish the entire bundle together.
        staged.replace(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--schedule-evidence", type=Path, help="handler matrix directory for deadline support")
    parser.add_argument("--agent", type=Path, help="run a fresh matrix before packaging")
    parser.add_argument("--stock-runtime", type=Path)
    parser.add_argument("evidence", type=Path, nargs=4)
    args = parser.parse_args()
    if args.agent or args.stock_runtime:
        if not (args.agent and args.stock_runtime and args.schedule_evidence):
            parser.error("a new matrix needs --agent, --stock-runtime and --schedule-evidence")
        with tempfile.TemporaryDirectory() as staging:
            candidate = Path(staging) / "candidate.zip"
            bundle = Path(staging) / "bundle"
            package(candidate, args.provider, args.evidence)
            with ZipFile(candidate) as archive:
                archive.extractall(bundle)
            driver = Path(__file__).parent / "tests/run_handler_matrix.py"
            subprocess.run([sys.executable, driver, "--check-schedule", "--agent", args.agent,
                            "--bundle", bundle, "--stock-runtime", args.stock_runtime,
                            "--out", args.schedule_evidence], check=True)
    package(args.output, args.provider, args.evidence, args.schedule_evidence)
