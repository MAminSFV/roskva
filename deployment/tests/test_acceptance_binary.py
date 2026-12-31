# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Ensure every ROS job consumes the same verified release as promotion."""
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from ruamel.yaml import YAML

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deployment"))
import acceptance
from runtime import AGENT, digest, version


class AcceptanceBinaryTests(unittest.TestCase):
    def test_release_and_standalone_matrix_feed_every_consumer(self):
        flows = {p.stem: YAML(typ="safe", pure=True).load(p)["jobs"]
                 for p in (ROOT / ".github/workflows").glob("*.yml")}
        verify = flows["verify"]
        release = flows["release"]
        self.assertEqual(release["build"]["uses"], verify["build"]["uses"])
        self.assertEqual(release["acceptance"]["needs"], "build")
        self.assertIs(release["acceptance"]["with"]["from_release"], True)
        self.assertIn("!inputs.from_release", verify["build"]["if"])
        for name in ("docker", "userland", "portable", "lgtm", "lyrical-linux"):
            self.assertEqual(verify[name]["needs"], "build")
            self.assertIn("needs.build.result == 'success'", verify[name]["if"])
            self.assertIn("inputs.from_release", verify[name]["if"])
        for name in ("docker", "userland"):
            self.assertIs(verify[name]["with"]["from_verify"], True)
        jobs = [verify[n] for n in ("portable", "lyrical-linux", "lgtm")]
        jobs.extend((flows["docker-dropin"]["accept"], flows["amd64-userlands"]["install"]))
        for job in jobs:
            uses, = [step for step in job["steps"] if step.get("uses") == "./.github/actions/release-input"]
            self.assertIn("arch", uses["with"])
            code = "\n".join(step.get("run", "") for step in job["steps"])
            for cmd in ("cargo build", "just build", "deployment/build_deb.py", "target/debug"):
                self.assertNotIn(cmd, code)
            if "verification/package.py" in code or "qualification/docker/build.sh" in code:
                self.assertIn("deployment/acceptance.py check-kit", code)
        action = YAML(typ="safe", pure=True).load(ROOT / ".github/actions/release-input/action.yml")
        download, = [s for s in action["runs"]["steps"] if "download-artifact" in s.get("uses", "")]
        self.assertEqual(download["with"]["name"], "verified-${{ inputs.arch }}")
        self.assertNotIn("run-id", download["with"])
        self.assertIn("deployment/acceptance.py stage", action["runs"]["steps"][-1]["run"])
        self.assertIn("cmp ", str(verify["lyrical-linux"]["steps"]))

    def test_stage_checks_provenance_and_refuses_substitutions(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            folder = root / "verified-amd64"
            folder.mkdir()
            agent = root / "agent"
            revision = "a" * 40
            release = folder / f"roskva-runtime-{version()}-linux-amd64.zip"
            with ZipFile(release, "w") as archive:
                archive.writestr(AGENT, b"release")
                archive.writestr(acceptance.LIBRARY, b"native")
            record = folder / f"roskva-{version()}-linux-amd64-provenance.json"
            hashed = sha256(b"release").hexdigest()
            target = {"agent_sha256": hashed, "packages": {release.name: digest(release)}}
            provenance = dict(version=version(), arch="amd64", revision=revision,
                              independent_rebuild=True, agent_sha256=hashed,
                              cargo_lock_sha256=digest(ROOT / "Cargo.lock"), inputs=acceptance.IMAGES)
            sums = folder / "SHA256SUMS"
            (folder / f"roskva-{version()}-linux-amd64-runtime.spdx.json").write_text("{}")

            def seal(**edits):
                record.write_text(json.dumps({**provenance, **edits}))
                sums.write_text("".join(f"{digest(f)}  {f.name}\n" for f in sorted(folder.iterdir()) if f != sums))

            members = {acceptance.LIBRARY: sha256(b"native").hexdigest()}
            library = root / acceptance.LIBRARY
            with patch.object(acceptance, "product", return_value=(target, members, {})), \
                    patch.object(acceptance, "validate_binary") as validate:
                for edit in ({"arch": "arm64"}, {"revision": "b"*40}, {"agent_sha256": "c"*64},
                             {"independent_rebuild": False}, {"inputs": {}}, {"cargo_lock_sha256": "f"*64}):
                    seal(**edit)
                    with self.assertRaises(ValueError):
                        acceptance.stage(root, "amd64", revision, agent)
                    self.assertFalse(agent.exists())
                seal()
                record.write_bytes(record.read_bytes() + b" ")
                with self.assertRaises(ValueError):
                    acceptance.stage(root, "amd64", revision, agent)
                seal()
                with patch.dict(members, {acceptance.LIBRARY: hashed}):
                    with self.assertRaisesRegex(ValueError, "libroskva_profile"):
                        acceptance.stage(root, "amd64", revision, agent)
                self.assertFalse(agent.exists() or library.exists())
                validate.assert_not_called()
                validate.side_effect = ValueError("incompatible ABI")
                with self.assertRaisesRegex(ValueError, "incompatible ABI"):
                    acceptance.stage(root, "amd64", revision, agent)
                self.assertFalse(agent.exists() or library.exists())
                validate.side_effect = None
                acceptance.stage(root, "amd64", revision, agent)
                self.assertEqual(agent.read_bytes(), b"release")
                self.assertEqual(library.read_bytes(), b"native")

    def test_kit_rejects_a_rebuilt_agent_even_with_an_updated_manifest(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "candidate.zip"
            agent = Path(temp) / AGENT
            agent.write_bytes(b"approved")
            for payload in (b"approved", b"rebuilt"):
                with ZipFile(path, "w") as z:
                    z.writestr(AGENT, payload)
                    z.writestr("manifest.json", json.dumps({"arch": "x86_64", "distribution": "qualification-kit",
                               "sha256": {AGENT: sha256(payload).hexdigest()}}))
                if payload == b"approved":
                    acceptance.check_kit(path, "amd64", {AGENT: digest(agent)})
                    with self.assertRaisesRegex(ValueError, "roskva_cli"):
                        acceptance.check_kit(path, "amd64", {AGENT: digest(agent), "roskva_cli/main.py": "0"*64})
                else:
                    with self.assertRaises(ValueError):
                        acceptance.check_kit(path, "amd64", {AGENT: digest(agent)})
