# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Guard hosted runner usage and the path from acceptance to publication."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from ruamel.yaml import YAML


ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"


def commands(job):
    return "\n".join(step.get("run", "") for step in job["steps"])


class WorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflows = {p.stem: YAML(typ="safe", pure=True).load(p)
                         for p in WORKFLOWS.glob("*.y*ml")}
        cls.ci = cls.workflows["ci"]
        cls.fast = cls.ci["jobs"]["check"]

    @unittest.skipUnless((ROOT / ".git").exists(), "requires a repository checkout")
    def test_private_material_and_new_evidence_stay_untracked(self):
        paths = ["verification/evidence/local-amd64/noble-deployment/manifest.json",
                 "verification/evidence/run/README.md", "results/run/report.json",
                 "backup/roskva-apt-recovery.tar.gpg", "openpgp-revocs.d/key.rev",
                 "private-keys-v1.d/key.key", "local/.pypirc", "local/.env", "local/id_ed25519"]
        result = subprocess.run(["git", "-c", "core.excludesFile=/dev/null", "check-ignore",
                                 "--no-index", "--stdin"], cwd=ROOT, text=True, check=True,
                                input="\n".join([*paths, "docs/releasing.md", ".env.example"]) + "\n",
                                capture_output=True)
        self.assertEqual(result.stdout.splitlines(), paths)

    def test_only_one_push_or_pr_job_and_no_tag_or_docs_only_builds(self):
        for name, workflow in self.workflows.items():
            with self.subTest(name=name):
                events = workflow["on"]
                if name not in ("ci", "apt-health"):
                    self.assertLessEqual(set(events), {"workflow_dispatch", "workflow_call"})
        self.assertEqual(set(self.ci["on"]), {"push", "pull_request"})
        for event, branches in (("push", ["**"]), ("pull_request", ["main"])):
            rule = self.ci["on"][event]
            self.assertEqual(rule["branches"], branches)
            self.assertNotIn("tags", rule)
            self.assertEqual(set(rule["paths-ignore"]), {"*.md", "docs/**/*.md"})
        self.assertTrue(self.ci["concurrency"]["cancel-in-progress"])
        self.assertIn("github.ref", self.ci["concurrency"]["group"])
        self.assertEqual(list(self.ci["jobs"]), ["check"])
        self.assertNotIn("strategy", self.fast)
        self.assertEqual(self.fast["runs-on"], "ubuntu-24.04")
        self.assertNotIn("docker", commands(self.fast))
        self.assertNotIn("just release", commands(self.fast))
        self.assertTrue(all(scope == "read" for scope in self.ci["permissions"].values()))

    def test_daily_apt_monitor_is_read_only_and_never_publishes(self):
        workflow = self.workflows["apt-health"]
        self.assertEqual(set(workflow["on"]), {"schedule", "workflow_dispatch"})
        self.assertEqual(workflow["on"]["schedule"], [{"cron": "37 7 * * *"}])
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        job, = workflow["jobs"].values()
        self.assertEqual(job["runs-on"], "ubuntu-24.04")
        self.assertLessEqual(job["timeout-minutes"], 5)
        self.assertNotIn("permissions", job)
        self.assertNotIn("strategy", job)
        checkout, monitor = job["steps"]
        self.assertRegex(checkout["uses"], r"^actions/checkout@[0-9a-f]{40}$")
        self.assertIs(checkout["with"]["persist-credentials"], False)
        self.assertEqual(monitor["run"], "python3 deployment/apt/monitor.py")
        self.assertFalse(monitor.get("continue-on-error"))

    def test_lint_tests_smoke_and_coverage_routing(self):
        steps = self.fast["steps"]
        for command, event in (("just test", "push"), ("just coverage", "pull_request"),
                               ("just smoke", "pull_request")):
            step, = [s for s in steps if command in s.get("run", "").splitlines()]
            self.assertIn(f"github.event_name == '{event}'", step["if"])
        self.assertIn("just lint", commands(self.fast))
        self.assertIn("actionlint", commands(self.fast))
        self.assertFalse(any(s.get("uses", "").startswith("actions/upload-artifact@") for s in steps))
        self.assertFalse(any(s.get("continue-on-error") for s in steps))
        script = (ROOT / "tests/coverage.sh").read_text()
        self.assertIn("tests/coverage_summary.py", script)
        self.assertIn("GITHUB_STEP_SUMMARY", script)

    def test_coverage_requires_three_valid_reports_without_artifact_storage(self):
        with tempfile.TemporaryDirectory() as tmp:
            def summarize():
                return subprocess.run(["python3", ROOT / "tests/coverage_summary.py", tmp],
                                      cwd=ROOT, capture_output=True, text=True)

            sample = "SF:src/main.rs\nLF:4\nLH:3\nend_of_record\n"
            for name in ("rust", "python"):
                (Path(tmp) / f"{name}.lcov").write_text(sample)
            self.assertNotEqual(summarize().returncode, 0)
            recorder = Path(tmp) / "recorder.lcov"
            for bad in ("", sample.replace("LH:3", "LH:5"), sample.replace("LH:3", "LH:0"),
                        sample.replace("LF:4", "LF:bad"), sample.replace("end_of_record", "")):
                recorder.write_text(bad)
                self.assertNotEqual(summarize().returncode, 0)
            recorder.write_text(sample)
            result = summarize()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("src/main.rs", result.stdout)
            self.assertIn("75.0%", result.stdout)

    def test_push_deduplication_requires_exact_sha_and_succeeds_on_api_error(self):
        route, = [s for s in self.fast["steps"] if s.get("id") == "route"]
        self.assertIn("github.ref_name != 'main'", route["if"])
        self.assertIn("github.event_name == 'push'", route["if"])
        with tempfile.TemporaryDirectory() as tmp:
            tool = Path(tmp) / "gh"
            tool.write_text('#!/bin/sh\necho "$ANSWER"\nexit "$STATUS"\n')
            tool.chmod(0o755)
            out = Path(tmp) / "out"
            for answer, status, expected in (("abc", "0", "covered=true"), ("abcd", "0", ""),
                                              ("", "0", ""), ("abc", "1", "")):
                with self.subTest(answer=answer, status=status):
                    out.write_text("")
                    env = dict(PATH=tmp + os.pathsep + os.defpath, GITHUB_SHA="abc", GITHUB_OUTPUT=str(out),
                               GITHUB_REPOSITORY="acct/repo", GITHUB_REPOSITORY_OWNER="acct",
                               GITHUB_REF_NAME="codex/work", ANSWER=answer, STATUS=status)
                    subprocess.run(["bash", "-euo", "pipefail", "-c", route["run"]],
                                   env=env, check=True, capture_output=True)
                    self.assertEqual(out.read_text().strip(), expected)

    def test_full_acceptance_keeps_both_cpus_and_all_ros_phases(self):
        for name in ("verify", "amd64-userlands", "docker-dropin"):
            self.assertEqual(set(self.workflows[name]["on"]), {"workflow_dispatch", "workflow_call"})
        jobs = self.workflows["verify"]["jobs"]
        self.assertEqual(jobs["docker"]["uses"], "./.github/workflows/docker-dropin.yml")
        self.assertEqual(jobs["userland"]["uses"], "./.github/workflows/amd64-userlands.yml")
        backend = commands(jobs["lgtm"])
        self.assertIn("deployment/live_check.py", backend)
        self.assertIn("qualification/lgtm/dashboard_promql.py", backend)
        self.assertIn("qualification/lgtm/profile_dashboard.py", backend)
        self.assertIn("results/profile-dashboard.json", backend)
        self.assertIn("native/ci-linux.sh", commands(jobs["lyrical-linux"]))
        self.assertEqual({entry["arch"] for entry in jobs["lyrical-linux"]["strategy"]["matrix"]["include"]},
                         {"amd64", "arm64"})
        docker = self.workflows["docker-dropin"]["jobs"]["accept"]
        self.assertFalse(docker["strategy"]["fail-fast"])
        self.assertEqual({row["cpu"]: row["runner"] for row in docker["strategy"]["matrix"]["include"]},
                         {"amd64": "ubuntu-24.04", "arm64": "ubuntu-24.04-arm"})
        trials = [s for s in docker["steps"] if "qualification/docker/accept.sh" in s.get("run", "")]
        self.assertEqual([s["env"]["RMW_IMPLEMENTATION"] for s in trials],
                         ["rmw_fastrtps_cpp", "rmw_cyclonedds_cpp", "rmw_zenoh_cpp"])
        for step in trials:
            self.assertIn("!cancelled()", step["if"])
            self.assertIn("steps.seal.outcome == 'success'", step["if"])
            self.assertFalse(step.get("continue-on-error"))
        limits = json.loads((ROOT / "native/tests/dispatch-timing-limits.json").read_bytes())
        self.assertEqual(limits, {"max_error_ns": 250000, "max_clock_uncertainty_ns": 25000})

    def test_storage_is_bounded_and_docker_inputs_are_opt_in(self):
        docker = self.workflows["docker-dropin"]
        dispatch = docker["on"]["workflow_dispatch"]
        self.assertIs(dispatch["inputs"]["retain_inputs"]["default"], False)
        self.assertTrue(docker["on"]["workflow_call"]["inputs"]["from_verify"]["required"])
        steps = docker["jobs"]["accept"]["steps"]
        self.assertFalse(any(s.get("uses", "").startswith("actions/download-artifact@") for s in steps))
        export, = [s for s in steps if s.get("with", {}).get("name", "").startswith("docker-inputs-")]
        self.assertEqual(export["if"], "inputs.retain_inputs")
        self.assertEqual(export["with"]["retention-days"], 1)
        reports, = [s for s in steps if s.get("with", {}).get("name", "").startswith("dropin-")]
        self.assertEqual(reports["if"], "always()")
        self.assertEqual(reports["with"]["path"].splitlines(), ["results/", "!results/*/python/product/"])
        for name, workflow in self.workflows.items():
            for job in workflow["jobs"].values():
                for step in job.get("steps", []):
                    if step.get("uses", "").startswith("actions/upload-artifact@"):
                        days = step["with"]["retention-days"]
                        self.assertIn(days, range(1, 4), name)

    @unittest.skipUnless(shutil.which("sha256sum"), "requires sha256sum")
    def test_docker_trials_isolate_results_preserve_failures_and_check_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "qualification/docker").mkdir(parents=True)
            (root / "qualification/docker/run.sh").write_text(
                'echo "$1 $3" >> phases\n[[ "$1" != "$FAIL" ]]\n')
            for name in ("curl", "docker"):
                tool = root / name
                tool.write_text('#!/bin/bash\necho "$*" >> "$LOG"\n'
                                'if [[ "$*" == *Architecture* ]]; then echo "$CPU"; fi\n')
                tool.chmod(0o755)
            inputs = root / "dropin"
            inputs.mkdir()
            (inputs / "runtime.tar.gz").write_bytes(b"")
            (inputs / "SHA256SUMS").write_text(
                "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855  runtime.tar.gz\n")

            def trial(cpu, rmw, fail=""):
                env = dict(os.environ, CPU=cpu, RMW_IMPLEMENTATION=rmw, FAIL=fail,
                           PATH=tmp + os.pathsep + os.environ["PATH"], LOG=str(root / "log"), RUNNER_TEMP=tmp)
                return subprocess.run(["bash", ROOT / "qualification/docker/accept.sh"],
                                      env=env, cwd=root, capture_output=True, text=True)

            self.assertNotEqual(trial("amd64", "rmw_fastrtps_cpp", "qualify").returncode, 0)
            self.assertNotEqual(trial("arm64", "rmw_cyclonedds_cpp", "python").returncode, 0)
            zenoh = trial("arm64", "rmw_zenoh_cpp")
            self.assertEqual(zenoh.returncode, 0, zenoh.stderr)
            phases = (root / "phases").read_text().splitlines()
            self.assertEqual(phases, [
                f"{phase} results/rmw_{rmw}_cpp"
                for rmw, order in (("fastrtps", "python qualify lgtm"),
                                   ("cyclonedds", "python cold qualify cpp lgtm"),
                                   ("zenoh", "python zenoh-driver qualify cpp lgtm"))
                for phase in order.split()])
            self.assertEqual((root / "log").read_text().count("down -v"), 3)
            (inputs / "runtime.tar.gz").write_bytes(b"changed")
            (root / "results/rmw_zenoh_cpp").rename(root / "previous")
            self.assertNotEqual(trial("amd64", "rmw_zenoh_cpp").returncode, 0)
            self.assertEqual((root / "phases").read_text().splitlines(), phases)

    def test_arm64_rustup_is_isolated_before_the_first_host_build(self):
        for workflow, name in (("native-build", "build"), ("verify", "portable")):
            with self.subTest(workflow=workflow):
                steps = self.workflows[workflow]["jobs"][name]["steps"]
                first = next(i for i, step in enumerate(steps)
                             if step.get("run", "").startswith(("cargo ", "rustc ", "just ")))
                setup, = [s for s in steps[:first] if s.get("run") == "bash deployment/ci-rust-arm64.sh"]
                self.assertEqual(setup["if"], "runner.arch == 'ARM64'")

    @unittest.skipUnless(shutil.which("sha256sum"), "requires sha256sum")
    def test_arm64_bootstrap_verifies_installer_and_ignores_stale_runner_state(self):
        with tempfile.TemporaryDirectory() as temp:
            tools = Path(temp)
            runner = tools / "runner temp"
            runner.mkdir()
            for name in ("bash", "chmod", "cp", "mkdir", "mktemp", "sha256sum"):
                (tools / name).symlink_to(shutil.which(name))
            curl = tools / "curl"
            curl.write_text('#!/bin/sh\nwhile [ "$#" -gt 1 ]; do\n'
                            '  case "$1" in -o|--output) exec cp "$HOME/fixture" "$2" ;; esac\n'
                            '  shift\ndone\nexit 1\n')
            curl.chmod(0o755)
            fixture = tools / "fixture"
            fixture.write_text(r'''#!/bin/sh
set -eu
bin="$RUSTUP_HOME/toolchains/pinned/bin"
case "${0##*/}" in
    rustc) echo "${bin%/bin}" ;;
    rustup)
        test "$1 $2" = "toolchain install"
        mkdir -p "$bin"
        for tool in cargo rustc cargo-clippy cargo-fmt; do
            if [ "$tool" != "${MISSING:-}" ]; then cp "$0" "$bin/$tool"; fi
        done ;;
    *)
        printf "%s\n" "$RUSTUP_HOME" "$CARGO_HOME" "$*" > "$HOME/call"
        mkdir -p "$CARGO_HOME/bin"
        for tool in rustup rustc; do cp "$0" "$CARGO_HOME/bin/$tool"; done ;;
esac
''')
            # Substitute only the digest, so the real checksum gate runs offline.
            script = (ROOT / "deployment/ci-rust-arm64.sh").read_text()
            script, count = re.subn(r"\b[0-9a-f]{64}\b", hashlib.sha256(fixture.read_bytes()).hexdigest(), script)
            self.assertEqual(count, 1)
            output, path, call = tools / "env", tools / "path", tools / "call"
            env = dict(PATH=temp, HOME=temp, RUNNER_TEMP=str(runner), GITHUB_ENV=str(output), GITHUB_PATH=str(path))
            for _ in range(2):
                output.write_text("")
                path.write_text("")
                result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                homes = dict(line.split("=", 1) for line in output.read_text().splitlines())
                rustup, cargo, args = call.read_text().splitlines()
                self.assertEqual(rustup, homes["RUSTUP_HOME"])
                self.assertNotEqual(cargo, homes["CARGO_HOME"])
                self.assertEqual(homes["RUSTUP_AUTO_INSTALL"], "0")
                self.assertIn("-y", args.split())
                self.assertIn("--no-modify-path", args.split())
                self.assertIn("--default-toolchain none", args)
                self.assertEqual(path.read_text().strip(), f"{rustup}/toolchains/pinned/bin")
                for key in ("RUSTUP_HOME", "CARGO_HOME"):
                    self.assertNotEqual(homes[key], env.get(key))
                    home = Path(homes[key]).resolve()
                    self.assertIn(runner.resolve(), home.parents)
                    home.mkdir(exist_ok=True)
                    (home / "stale").touch(exist_ok=False)
                env.update(homes)
                call.unlink()
            path.write_text("")
            result = subprocess.run(["bash", "-c", script], env=dict(env, MISSING="cargo-clippy"), capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(path.read_text(), "")
            call.unlink()
            fixture.write_text(fixture.read_text() + "# changed\n")
            result = subprocess.run(["bash", "-c", script], env=env, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(call.exists())

    def test_release_step_requires_matching_cargo_tag(self):
        step, = [s for s in self.workflows["release"]["jobs"]["preflight"]["steps"]
                 if "versions.py tag" in s.get("run", "")]
        tag = subprocess.check_output(["python3", "deployment/versions.py", "tag"], cwd=ROOT, text=True).strip()
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary"
            for ref, expected in ((tag + "-other", 1), (tag, 0)):
                env = dict(os.environ, GITHUB_REF_TYPE="tag", GITHUB_REF_NAME=ref, GITHUB_STEP_SUMMARY=str(summary))
                result = subprocess.run(["bash", "-ec", step["run"]], cwd=ROOT, env=env, capture_output=True)
                self.assertEqual(result.returncode, expected, result.stderr)
            self.assertIn(tag, summary.read_text())
        checks = commands(self.workflows["verify"]["jobs"]["lyrical-linux"])
        self.assertIn("versions.py debian", checks)
        self.assertIn("versions.py cargo", checks)
        self.assertIn("cmp target/release/libroskva_profile.so /usr/lib/roskva/libroskva_profile.so", checks)
        for fixture in ("profile_preview.py", "profile_live.py"):
            run = checks.index("qualification/" + fixture)
            self.assertLess(checks.index("versions.py debian"), run)
            self.assertLess(run, checks.index("apt-get remove"))

    def test_publishing_requires_manual_tag_full_acceptance_and_version_specific_review(self):
        release = self.workflows["release"]
        self.assertEqual(list(release["on"]), ["workflow_dispatch"])
        self.assertIs(release["on"]["workflow_dispatch"]["inputs"]["publish"]["default"], False)
        jobs = release["jobs"]
        self.assertEqual(jobs["acceptance"]["uses"], "./.github/workflows/verify.yml")
        self.assertEqual(jobs["build"]["uses"], "./.github/workflows/native-build.yml")
        build = self.workflows["native-build"]["jobs"]["build"]
        self.assertEqual(set(self.workflows["native-build"]["on"]), {"workflow_call"})
        self.assertIn("just verify", commands(build))
        self.assertIn("just release", commands(build))
        evidence, upload = [s for s in build["steps"] if s.get("uses", "").startswith("actions/upload-artifact@")]
        build_code = commands(build)
        self.assertLess(build_code.index("sha256sum --check SHA256SUMS"), build_code.index("just rehearsal-image"))
        self.assertLess(build_code.index("just rehearsal-image"), build_code.index("just rehearse "))
        self.assertIn('just rehearse dist/release/${{ matrix.arch }} results/rehearsal "$GITHUB_SHA"', build_code)
        self.assertEqual(evidence["with"]["name"], "rehearsal-${{ matrix.arch }}")
        self.assertEqual(evidence["with"]["path"], "results/rehearsal/**/*.json")
        self.assertEqual(evidence["with"]["retention-days"], 3)
        checks = self.workflows["native-build"]["jobs"]["rehearsal"]
        self.assertEqual(checks["needs"], "build")
        self.assertEqual([s["with"] for s in checks["steps"]
                          if s.get("uses", "").startswith("actions/download-artifact@")],
                         [{"pattern": "rehearsal-*", "path": "results"}, {"pattern": "verified-*", "path": "inputs"}])
        verify = commands(checks)
        self.assertIn("for cpu in amd64 arm64", verify)
        self.assertLess(verify.index('qualification/run.py rehearsal "inputs/verified-$cpu" "results/rehearsal-$cpu" '
                                     '--revision "$GITHUB_SHA" --verify-transfer "$cpu"'),
                        verify.index('just score-rehearsal "$GITHUB_SHA" results/rehearsal-amd64 results/rehearsal-arm64'))
        self.assertGreater(upload["with"]["compression-level"], 0)
        prefix = "dist/release/${{ matrix.arch }}/"
        expected = {"roskva-runtime-*.zip", "roskva-work-kit-*.zip", "ros-lyrical-roskva-agent_*.deb",
                    "*-runtime.spdx.json", "*-provenance.json", "SHA256SUMS"}
        self.assertEqual(set(upload["with"]["path"].splitlines()), {prefix + pattern for pattern in expected})
        self.assertNotIn("buildx", commands(build))
        self.assertEqual(jobs["promote"]["permissions"], {"contents": "write", "id-token": "write"})
        for job in ("acceptance", "promote"):
            self.assertIn("inputs.publish && github.ref_type == 'tag'", jobs[job]["if"])
        promote = jobs["promote"]
        self.assertEqual(set(promote["needs"]), {"acceptance", "build"})
        self.assertIn("needs.build.result == 'success'", promote["if"])
        self.assertIn("needs.acceptance.result == 'success'", promote["if"])
        self.assertEqual(promote["environment"], "release")
        publish, = [s for s in promote["steps"] if s.get("run") == "bash deployment/promote.sh"]
        self.assertEqual(jobs["build"]["needs"], "preflight")
        self.assertEqual(jobs["acceptance"]["needs"], "build")
        preflight, = [s for s in jobs["preflight"]["steps"] if s.get("run") == "python3 deployment/rc_review.py preflight"]
        self.assertEqual(preflight["if"], "${{ inputs.publish }}")
        self.assertEqual(publish["env"]["TIMING_REVIEW_KEY"], "${{ vars.TIMING_REVIEW_KEY }}")
        self.assertNotIn("TIMING_REVIEW_KEY", preflight["env"])
        for field in ("TIMING_RECEIPT", "TIMING_SIGNATURE", "RC_REVIEW", "RC_APPROVAL"):
            self.assertIn(field.lower(), release["on"]["workflow_dispatch"]["inputs"])
            for step in (preflight, publish):
                self.assertEqual(step["env"][field], "${{ inputs." + field.lower() + " }}")
