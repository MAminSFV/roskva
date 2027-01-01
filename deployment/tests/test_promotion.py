# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run the release shell logic without a repository token or a registry."""
import base64
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deployment"))
import qualification
import rc_review
import versions
import runtime

BASE = tomllib.loads((ROOT / "Cargo.toml").read_text())["package"]["version"].split("-")[0]
SHA = "1" * 40
STUB = r"""#!/usr/bin/env bash
set -eu
tool=${0##*/}
echo "$tool $*" >> "$CALLS"
case "$tool $1" in
    'git status') ;;
    'git rev-parse') echo "${CHECKOUT_SHA:-$GITHUB_SHA}" ;;
    'gh api') echo "${TAG_SHA:-$GITHUB_SHA}" ;;
    'gh release') ;;
    'cosign sign-blob') touch SHA256SUMS.sigstore.json ;;
    'cosign verify-blob') ;;
    *) echo "Unexpected invocation" >&2; exit 2 ;;
esac
"""


@unittest.skipUnless(all(shutil.which(tool) for tool in ("bash", "jq", "openssl", "sha256sum")),
                     "requires Bash, jq, OpenSSL and sha256sum")
class PromotionChecks:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.calls = self.root / "commands"
        self.calls.touch()
        # Exercise both policies on every checkout, including after the next version bump.
        (self.root / "Cargo.toml").write_text(f'[package]\nversion = "{self.version}"\n')
        self.scripts = self.root / "deployment"
        self.scripts.mkdir()
        for name in ("promote.sh", "rc_review.py", "qualification.py", "runtime.py", "inventory.py",
                     "webdocs.py", "versions.py"):
            shutil.copy(ROOT / "deployment" / name, self.scripts)
        self.enterContext(patch.object(versions, "ROOT", self.root))
        for command in ("git", "gh", "docker", "cosign"):
            exe = self.root / command
            exe.write_text(STUB)
            exe.chmod(0o755)
        self.products = self.root / "inputs"
        self.campaigns = {}
        for arch in ("amd64", "arm64"):
            directory = self.root / "inputs" / f"verified-{arch}"
            directory.mkdir(parents=True)
            prefix = f"roskva-{self.version}-linux-{arch}"
            manifest = {"version": self.version, "arch": arch, "independent_rebuild": True, "revision": SHA,
                        "agent_sha256": hashlib.sha256(arch.encode()).hexdigest()}
            (directory / f"{prefix}-provenance.json").write_text(json.dumps(manifest))
            for name in (f"ros-lyrical-roskva-agent_{runtime.debian_version(self.version)}_{arch}.deb",
                         f"roskva-work-kit-{self.version}-linux-{arch}.zip",
                         f"{prefix}-runtime.spdx.json"):
                (directory / name).write_text(name)
            agent = self.root / "fixture"
            agent.write_bytes(arch.encode())
            agent.with_name("libroskva_profile.so").write_bytes(b"fixture profile")
            stage = self.root / f"stage-{arch}"
            runtime_manifest = runtime.stage(stage, agent, {
                "system": "linux", "revision": SHA, "arch": arch, "version": self.version,
                "distribution": "runtime", "ros_distro": "lyrical",
            })
            archive = directory / f"roskva-runtime-{self.version}-linux-{arch}.zip"
            runtime.archive(stage, archive, runtime_manifest, 1700000000)
            row, members, fingerprint = qualification.product(self.products, arch, SHA)
            hashes = "".join(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n"
                             for p in directory.iterdir())
            (directory / "SHA256SUMS").write_text(hashes)
            if "-rc." in self.version:
                continue
            campaign = self.root / f"campaign-{arch}"
            campaign.mkdir()
            self.campaigns[arch] = campaign
            (campaign / "manifest.json").write_text(json.dumps({
                "schema": 4, "core_sha256": runtime.digest(archive), "product_member_hashes": members,
                "os_release": {"ID": "ubuntu", "VERSION_ID": "26.04"},
                "host": {"system": "Linux", "machine": row["identity"]["cpu"], "node": "test-host-private"},
            }))
            (campaign / "plan.json").write_text(json.dumps({
                "classification": "representative-target", "rmw": "rmw_fastrtps_cpp", "repetitions": 3,
            }))
            cases = {f"r{i:02d}-{regime}-{mode}": {} for i in range(1, 4)
                     for regime in ("healthy", "saturated", "outage")
                     for mode in ("off", "graph", "selected", "callback")}
            for pid, name in enumerate(cases, 100):
                if not name.endswith("-callback"):
                    continue
                trial = campaign / name
                trial.mkdir()
                process = f"{pid}-{'a' * 32}"
                cases[name]["signals"] = {"timer_deadlines": {"process": process}}
                (trial / "case.json").write_text(json.dumps({"pids": {"wheel": pid}}))
                ready = {"event": "provider_ready", "process": process, "runtime": "rclpy",
                         "boundary": "ros2.callback.invoke", "kinds": ["subscription", "timer", "service"],
                         "profile": fingerprint}
                (trial / "wheel.log").write_text(
                    "roskva: rclpy callable capture active\n" + json.dumps(ready) + "\n[WARN] V5 completed\n")
            for key, filename in qualification.STAGES.items():
                (campaign / filename).write_text(json.dumps({
                    "baseline_status": "ordinary_passed" if key == "ordinary" else "pass",
                    "qualification_verdict": "pass", "measurement_complete": True, "budget_status": "scored",
                    "eligible_target": True, "cases": cases,
                    "ordinary_controls": {str(n): {"identity": row["identity"]} for n in range(3)},
                }))
        if "-rc." in self.version:
            self.receipt = rc_review.draft(self.products, SHA)
            self.receipt["ai_assisted_review"] = {name: "Reviewed in test fixture" for name in rc_review.SECTIONS}
            self.receipt["recommendation"] = "GO"
            return
        self.scorer = Mock()
        self.scorer.score_campaign.side_effect = lambda path, through: qualification.read(
            path / qualification.STAGES[through])
        with patch.dict(sys.modules, target_score=self.scorer):
            self.receipt = qualification.receipt(self.products, SHA, campaigns=self.campaigns)
        self.assertEqual(self.scorer.score_campaign.call_count, 6)
        self.private = self.root / "test-only.pem"
        subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout",
                        "-out", self.private], check=True)
        self.public = subprocess.check_output(["openssl", "pkey", "-in", self.private, "-pubout"], text=True)

    def run_script(self, cmd, **overrides):
        data = qualification.encode(self.receipt)
        env = dict(PATH=f"{self.root}:{Path(sys.executable).parent}:/usr/bin:/bin:/sbin", CALLS=str(self.calls),
                   GITHUB_ACTIONS="true", GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_SHA=SHA,
                   GITHUB_REPOSITORY="MAminSFV/roskva", GITHUB_ACTOR_ID="39574137",
                   GITHUB_ACTOR="MAminSFV", GITHUB_TRIGGERING_ACTOR="MAminSFV",
                   GITHUB_REF=f"refs/tags/v{self.version}", GITHUB_WORKFLOW_REF="example", GH_TOKEN="fake",
                   GITHUB_RUN_ID="1234", DOCKER_ACCEPTANCE="success")
        if "-rc." in self.version:
            env.update(RC_REVIEW=base64.b64encode(data).decode(),
                       RC_APPROVAL="approve " + hashlib.sha256(data).hexdigest())
        else:
            sig = subprocess.check_output(["openssl", "dgst", "-sha256", "-sign", self.private], input=data)
            env.update(TIMING_REVIEW_KEY=self.public, TIMING_RECEIPT=base64.b64encode(data).decode(),
                       TIMING_SIGNATURE=base64.b64encode(sig).decode())
        env.update(overrides)
        return subprocess.run(cmd, env=env, cwd=self.root, capture_output=True, text=True)

    def promote(self, **overrides):
        return self.run_script(["bash", self.scripts / "promote.sh"], **overrides)

    def preflight(self, **overrides):
        return self.run_script([sys.executable, self.scripts / "rc_review.py", "preflight"], **overrides)

    def refused(self, **overrides):
        self.assertNotEqual(self.promote(**overrides).returncode, 0)
        self.assertNotIn("gh release", self.calls.read_text())
        self.assertNotIn("docker ", self.calls.read_text())

    def test_tampered_runtime_sbom_stops_before_external_writes(self):
        sbom, = (self.products / "verified-arm64").glob("*-runtime.spdx.json")
        sbom.write_text("changed")
        self.refused()

    def test_wrong_release_tag_is_refused(self):
        self.refused(GITHUB_REF="refs/tags/v" + self.version + "-other")

    def test_local_invocation_or_moved_tag_is_refused(self):
        self.refused(GITHUB_ACTIONS="false")
        self.refused(CHECKOUT_SHA="2" * 40)
        self.refused(TAG_SHA="3" * 40)

    def test_docker_failure_stops_promotion(self):
        self.refused(DOCKER_ACCEPTANCE="failure")

    def test_review_for_another_revision_is_refused(self):
        self.receipt["revision"] = "2" * 40
        self.refused()

    def test_broader_claim_is_refused(self):
        self.receipt["scope"] = "all platforms"
        self.refused()

    def test_missing_independent_rebuild_is_refused(self):
        folder = self.products / "verified-amd64"
        record, = folder.glob("*-provenance.json")
        before = runtime.digest(record)
        record.write_text(json.dumps({**qualification.read(record), "independent_rebuild": False}))
        sums = folder / "SHA256SUMS"
        sums.write_text(sums.read_text().replace(before, runtime.digest(record)))
        self.refused()

    def test_another_rebuilt_package_set_is_refused(self):
        directory = self.products / "verified-amd64"
        package, = directory.glob("*.deb")
        old_hash = runtime.digest(package)
        package.write_text("other deb")
        sums = directory / "SHA256SUMS"
        sums.write_text(sums.read_text().replace(old_hash, runtime.digest(package)))
        self.refused()

    def test_both_architectures_and_verified_signatures_before_publication(self):
        preflight = self.preflight()
        self.assertEqual(preflight.returncode, 0, preflight.stderr)
        result = self.promote()
        self.assertEqual(result.returncode, 0, result.stderr)
        commands = self.calls.read_text()
        self.assertNotIn("docker ", commands)
        for phase in ("create", "edit"):
            command, = [c for c in commands.splitlines() if c.startswith(f"gh release {phase} ")]
            self.assertIn(f"v{self.version}", command.split())
            for flag in ("--prerelease", "--latest=false"):
                self.assertEqual(flag in command.split(), "-rc." in self.version)
        self.assertIn("cosign sign-blob", commands)
        self.assertLess(commands.index("cosign verify-blob"), commands.index("gh release edit"))
        assets = self.root / "assets"
        if "-rc." in self.version:
            expected = {"rc-review.json", "rc-approval.json"}
            self.assertIn("No production or timing guarantees", commands)
            self.assertNotIn("Timing covers", commands)
            approval = qualification.read(assets / "rc-approval.json")
            self.assertEqual(approval["review_sha256"], runtime.digest(assets / "rc-review.json"))
            self.assertEqual(approval["maintainer"], "MAminSFV")
        else:
            expected = {"qualification.json", "qualification.sig"}
            self.assertIn("Timing covers", commands)
            self.assertIn("--prerelease=false", commands)
        for arch in ("amd64", "arm64"):
            expected.update({
                f"ros-lyrical-roskva-agent_{runtime.debian_version(self.version)}_{arch}.deb",
                f"roskva-runtime-{self.version}-linux-{arch}.zip",
                f"roskva-work-kit-{self.version}-linux-{arch}.zip",
                f"roskva-{self.version}-linux-{arch}-provenance.json",
                f"roskva-{self.version}-linux-{arch}-runtime.spdx.json",
            })
        self.assertEqual({p.name for p in assets.iterdir()}, expected | {"SHA256SUMS", "SHA256SUMS.sigstore.json"})
        signed = (assets / "SHA256SUMS").read_text().splitlines()
        self.assertEqual(set(signed), {f"{runtime.digest(assets / name)}  ./{name}" for name in expected})
        public = (assets / ("rc-review.json" if "-rc." in self.version else "qualification.json")).read_text()
        self.assertNotIn("test-host-private", public)
        self.assertEqual(json.loads(public), self.receipt)


class StablePromotionTests(PromotionChecks, unittest.TestCase):
    version = BASE

    def test_stable_requires_independent_evidence_even_with_rc_approval(self):
        self.assertNotEqual(self.preflight(TIMING_RECEIPT="").returncode, 0)
        self.refused(TIMING_REVIEW_KEY="")
        self.refused(RC_REVIEW="anything", RC_APPROVAL="approve any")
        self.refused(TIMING_SIGNATURE="", RC_APPROVAL="approve any")

    def test_missing_review_stops_promotion(self):
        self.refused(TIMING_RECEIPT="")

    def test_forged_review_stops_promotion(self):
        self.refused(TIMING_SIGNATURE=base64.b64encode(b"untrusted").decode())

    def test_acquisition_and_review_bind_each_installed_adapter(self):
        with patch.object(sys, "path", [str(ROOT / "qualification/timing"), *sys.path]):
            from target_campaign import verified_members
        root = self.root / "stage-amd64"
        hashes = qualification.read(root / "manifest.json")["sha256"]
        acquired = verified_members(root, hashes)
        _, reviewed, _ = qualification.product(self.products, "amd64", SHA)
        self.assertEqual(acquired, reviewed)
        for prefix in ("libroskva_profile.so", "adapters/observer/", "adapters/shared/", "adapters/rclpy/", "roskva_cli/"):
            files = [k for k in hashes if k.startswith(prefix) and not k.endswith("__init__.py")]
            self.assertTrue(files, prefix)
            for name in files:
                self.assertIn(name, reviewed)
                path = root / name
                original = path.read_bytes()
                path.write_bytes(original + b"\n")
                with self.assertRaisesRegex(ValueError, "product differs"):
                    verified_members(root, hashes)
                path.write_bytes(original)
        (root / "adapters/unrecorded.py").write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "unpackaged"):
            verified_members(root, hashes)
        path = self.campaigns["amd64"] / "manifest.json"
        recorded = qualification.read(path)
        del recorded["product_member_hashes"][files[0]]
        path.write_text(json.dumps(recorded))
        with patch.dict(sys.modules, target_score=self.scorer), self.assertRaisesRegex(ValueError, "did not measure"):
            qualification.receipt(self.products, SHA, campaigns=self.campaigns)

    def test_unrelated_timing_capture_is_refused_before_replay(self):
        path = self.campaigns["amd64"] / "manifest.json"
        path.write_text(json.dumps({**qualification.read(path), "core_sha256": "1" * 64}))
        with patch.dict(sys.modules, target_score=self.scorer), self.assertRaisesRegex(ValueError, "did not measure"):
            qualification.receipt(self.products, SHA, campaigns=self.campaigns)

    def test_independent_replay_disagreement_is_refused(self):
        self.scorer.score_campaign.side_effect = None
        self.scorer.score_campaign.return_value = {"baseline_status": "ordinary_failed"}
        with patch.dict(sys.modules, target_score=self.scorer), self.assertRaisesRegex(ValueError, "replay failed"):
            qualification.receipt(self.products, SHA, campaigns=self.campaigns)

    def test_every_callback_requires_one_matching_launcher_fingerprint_and_process(self):
        path = self.campaigns["arm64"] / "r03-outage-callback" / "wheel.log"
        text = path.read_text()
        event = json.loads(text.splitlines()[1])
        for label, log in {
            "no readiness": "[WARN] V5 completed\n",
            "duplicate readiness": text + text,
            "another extension": text.replace(event["profile"]["extension_sha256"], "0" * 64),
            "another executor": text.replace(event["profile"]["executors_sha256"], "0" * 64),
            "same PID, another process": text.replace(event["process"], event["process"][:-1] + "b"),
            "timer disabled": text.replace('"timer"', '"other"'),
        }.items():
            with self.subTest(label), patch.dict(sys.modules, target_score=self.scorer), \
                    self.assertRaisesRegex(ValueError, "r03-outage-callback.*provider_ready"):
                path.write_text(log)
                qualification.receipt(self.products, SHA, campaigns=self.campaigns)

    def test_wrong_wheel_pid_is_refused_even_when_log_and_spans_match(self):
        path = self.campaigns["amd64"] / "r01-healthy-callback" / "case.json"
        path.write_text(json.dumps({"pids": {"wheel": 777}}))
        with patch.dict(sys.modules, target_score=self.scorer), self.assertRaisesRegex(ValueError, "provider_ready"):
            qualification.receipt(self.products, SHA, campaigns=self.campaigns)


class CandidatePromotionTests(PromotionChecks, unittest.TestCase):
    version = BASE + "-rc.1"

    def test_template_starts_blocked_and_cannot_overwrite_review(self):
        output = self.root / "draft.json"
        cmd = [sys.executable, self.scripts / "rc_review.py", "prepare", "--products", self.products,
               "--output", output]
        result = self.run_script(cmd)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.receipt = qualification.read(output)
        self.assertEqual(self.receipt["recommendation"], "NO-GO")
        self.assertNotEqual(self.run_script(cmd).returncode, 0)
        self.refused()

    def test_local_check_reports_exact_digest_and_rejects_changed_inputs(self):
        report = self.root / "review.json"
        report.write_bytes(qualification.encode(self.receipt))
        cmd = [sys.executable, self.scripts / "rc_review.py", "check", "--products", self.products, "--report", report]
        result = self.run_script(cmd)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(runtime.digest(report), result.stdout)
        kit, = (self.products / "verified-arm64").glob("*work-kit*.zip")
        kit.write_bytes(b"repacked")
        self.assertNotEqual(self.run_script(cmd).returncode, 0)
        self.assertNotIn("gh ", self.calls.read_text())

    def test_only_maintainer_can_dispatch_and_rerun(self):
        for key in ("GITHUB_ACTOR", "GITHUB_TRIGGERING_ACTOR", "GITHUB_ACTOR_ID",
                    "GITHUB_EVENT_NAME", "GITHUB_REPOSITORY"):
            with self.subTest(key):
                self.assertNotEqual(self.preflight(**{key: "other"}).returncode, 0)
                self.refused(**{key: "other"})

    def test_approval_is_explicit_and_bound_to_review(self):
        for fields in ({"RC_REVIEW": ""}, {"RC_APPROVAL": ""}, {"RC_APPROVAL": "approve"},
                       {"RC_REVIEW": "invalid!"}, {"TIMING_RECEIPT": "unrelated"},
                       {"TIMING_SIGNATURE": "unrelated"}):
            with self.subTest(fields):
                self.assertNotEqual(self.preflight(**fields).returncode, 0)
                self.refused(**fields)
        old = hashlib.sha256(qualification.encode(self.receipt)).hexdigest()
        self.receipt["ai_assisted_review"]["security"] = "Changes after approval"
        self.refused(RC_APPROVAL="approve " + old)

    def test_review_must_be_complete_and_unblocked(self):
        for fields in ({"blockers": ["unresolved"]}, {"recommendation": "NO-GO"}, {"unreviewed": True},
                       {"version": BASE}, {"targets": {}}, {"ai_assisted_review": {}},
                       {"ai_assisted_review": {**self.receipt["ai_assisted_review"], "security": "  "}}):
            with self.subTest(fields), patch.dict(self.receipt, fields):
                self.refused()

    def test_duplicate_review_fields_are_rejected(self):
        raw = b'{"recommendation":"NO-GO",' + qualification.encode(self.receipt)[1:]
        self.refused(RC_REVIEW=base64.b64encode(raw).decode(), RC_APPROVAL="approve " + hashlib.sha256(raw).hexdigest())

    def test_rc_checks_agent_against_rebuild_provenance(self):
        folder = self.products / "verified-arm64"
        record, = folder.glob("*-provenance.json")
        before = runtime.digest(record)
        record.write_text(json.dumps({**qualification.read(record), "agent_sha256": "0" * 64}))
        sums = folder / "SHA256SUMS"
        sums.write_text(sums.read_text().replace(before, runtime.digest(record)))
        self.refused()
