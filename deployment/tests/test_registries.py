# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Inspect the distributable Cargo archive and wheels built with fixture executables."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from hatchling.builders.wheel import WheelBuilder

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from deployment import inventory, runtime, versions


class RegistryTests(unittest.TestCase):
    def test_cargo_install_target_matches_release_agent(self):
        metadata = subprocess.check_output(
            ["cargo", "metadata", "--format-version=1", "--offline", "--locked", "--no-deps"], cwd=ROOT)
        package, = json.loads(metadata)["packages"]
        self.assertEqual(package["name"], "roskva")
        self.assertEqual(package["version"], versions.version())
        self.assertEqual(package["repository"], "https://github.com/MAminSFV/roskva")
        binaries = [t["name"] for t in package["targets"] if "bin" in t["kind"]]
        self.assertEqual(binaries, [inventory.AGENT])
        scripts = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["scripts"]
        self.assertEqual(scripts["roskva"], "roskva:main")
        self.assertTrue(set(binaries).isdisjoint(scripts))
        library, = [t for t in package["targets"] if "cdylib" in t["kind"]]
        self.assertEqual(library["name"], "roskva_profile")
        self.assertIn("rlib", library["crate_types"])

    def test_crate_contains_only_agent_and_its_test_inputs(self):
        subprocess.run(["cargo", "package", "--no-verify", "--offline", "--locked", "--allow-dirty",
                        "--target-dir", self.work], cwd=ROOT, check=True)
        crate = f"roskva-{versions.version()}"
        expected = {"LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.txt", "Cargo.toml", "Cargo.toml.orig", "Cargo.lock", "src/README.md",
                    "protocol/v1.ndjson", "tests/export_pipeline.rs"}
        expected.update(path.relative_to(ROOT).as_posix() for path in (ROOT / "src").rglob("*.rs"))
        with tarfile.open(self.work / "package" / f"{crate}.crate") as archive:
            members = [name for name in archive.getnames() if name != f"{crate}/.cargo_vcs_info.json"]
            self.assertCountEqual(members, [f"{crate}/{name}" for name in expected])
            manifest = tomllib.load(archive.extractfile(f"{crate}/Cargo.toml"))
            self.assertEqual(manifest["package"]["name"], "roskva")
            self.assertEqual(manifest["bin"], [{"name": "roskva-agent", "path": "src/main.rs"}])
            for name in ("Cargo.lock", *inventory.LICENSE_FILES):
                with self.subTest(file=name):
                    self.assertEqual(archive.extractfile(f"{crate}/{name}").read(), (ROOT / name).read_bytes())

    def test_no_implicit_registry_upload(self):
        package = tomllib.loads((ROOT / "Cargo.toml").read_text())["package"]
        self.assertEqual(package["publish"], ["crates-io"])
        for path in (ROOT / ".github/workflows").iterdir():
            if path.suffix in (".yml", ".yaml"):
                self.assertNotRegex(path.read_text(), r"cargo\s+publish|twine\s+upload|pypa/gh-action-pypi-publish")

    def test_build_and_repair_normalize_directory_permissions(self):
        # Simulate the directories that both wheel tools put into the archive.
        for name in ("python", "auditwheel"):
            tool = self.work / name
            tool.write_text('#!/bin/sh\nmkdir "$OUT/${0##*/}"\n')
            tool.chmod(0o755)
        for mask in (0o002, 0o077):
            out = self.work / str(mask)
            out.mkdir()
            env = {**os.environ, "PATH": f"{self.work}:{os.environ['PATH']}", "OUT": str(out)}
            subprocess.run(["bash", ROOT / "deployment/python/build.sh"], env=env, check=True,
                           cwd=self.work, umask=mask)
            for name in ("python", "auditwheel"):
                self.assertEqual((out / name).stat().st_mode & 0o777, 0o755)

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)

    def build(self, machine):
        with patch("platform.system", return_value="Linux"), patch("platform.machine", return_value=machine):
            builder = WheelBuilder(str(ROOT))
            wheel, = builder.build(directory=str(self.work))
            return Path(wheel)

    def test_native_wheel_payload_matches_operator_inventory(self):
        agent = self.work / "agent"
        agent.write_bytes(b"test")
        agent.with_name("libroskva_profile.so").write_bytes(b"fixture profile")
        expected = {*inventory.RUNTIME_PATHS, inventory.AGENT, "libroskva_profile.so", "GETTING_STARTED.html"}
        for machine, arch in (("aarch64", "arm64"), ("x86_64", "amd64")):
            with self.subTest(machine=machine), patch.dict(os.environ, {"ROSKVA_AGENT_BINARY": str(agent)}), \
                    patch.object(runtime, "validate_binary") as validate:
                wheel = self.build(machine)
                validate.assert_called_once_with(agent.resolve(), "linux", arch)
                python_version = versions.python_version(runtime.version())
                name = f"roskva-{python_version}"
                self.assertEqual(wheel.name, f"{name}-py3-none-linux_{machine}.whl")
                with ZipFile(wheel) as archive:
                    info = f"{name}.dist-info/"
                    root = "roskva/"
                    self.assertIn(b"Root-Is-Purelib: false", archive.read(info + "WHEEL"))
                    self.assertIn(b"roskva:main", archive.read(info + "entry_points.txt"))
                    metadata = archive.read(info + "METADATA").decode()
                    self.assertIn("Name: roskva", metadata.splitlines())
                    self.assertIn("Version: " + python_version, metadata.splitlines())
                    self.assertIn("License-Expression: Apache-2.0", metadata)
                    self.assertIn("Author: M. Amin Safavi", metadata)
                    for filename in inventory.LICENSE_FILES:
                        self.assertIn(f"License-File: {filename}", metadata)
                        self.assertEqual(archive.read(info + "licenses/" + filename), (ROOT / filename).read_bytes())
                        self.assertEqual(archive.read(root + filename), (ROOT / filename).read_bytes())
                    payload = {p for p in archive.namelist() if not p.startswith(info)}
                    self.assertEqual(payload, {root + p for p in expected | {"__init__.py", "manifest.json"}})
                    manifest = json.loads(archive.read(root + "manifest.json"))
                    self.assertEqual(manifest["arch"], arch)
                    self.assertEqual(manifest["version"], runtime.version())
                    self.assertEqual(manifest["sha256"], {
                        p: hashlib.sha256(archive.read(root + p)).hexdigest() for p in expected})
                    self.assertTrue(archive.getinfo(root + inventory.AGENT).external_attr >> 16 & 0o111)
                    site = self.work / machine
                    archive.extractall(site)
                # Resolve the installed entry point outside the checkout, without site-packages.
                launch = (
                    "from importlib.metadata import distribution\n"
                    "entry, = distribution('roskva').entry_points.select(group='console_scripts', name='roskva')\n"
                    "entry.load()()"
                )
                guide = subprocess.check_output([sys.executable, "-E", "-S", "-c", launch, "guide"], cwd=site)
                self.assertEqual(guide, (ROOT / "GETTING_STARTED.md").read_bytes())

    def test_wrong_architecture_and_stale_agent_fail_before_packaging(self):
        with self.assertRaisesRegex(ValueError, "native Linux"):
            self.build("armv7l")
        fake = self.work / "wrong-agent"
        fake.write_bytes(b"\x7fELF\x02\x01" + bytes(12) + b"\x3e\x00")
        with patch.dict(os.environ, {"ROSKVA_AGENT_BINARY": str(fake)}):
            with self.assertRaisesRegex(ValueError, "native Linux"):
                self.build("aarch64")
            with patch.object(subprocess, "check_output", return_value="stale"), \
                    self.assertRaisesRegex(ValueError, "version differs"):
                self.build("x86_64")
            with patch.object(subprocess, "check_output", side_effect=[runtime.version(), "other-agent serve"]), \
                    self.assertRaisesRegex(ValueError, "roskva-agent"):
                self.build("x86_64")
        self.assertFalse(list(self.work.glob("*.whl")))
