# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise the observer package layout without BitBake, a target sysroot or ROS."""
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from deployment.inventory import runtime_sources

ROOT = Path(__file__).resolve().parents[2]
FILES = ROOT / "deployment/yocto/meta-roskva/recipes-ros2/roskva/files"
spec = importlib.util.spec_from_file_location("stage_release", FILES / "stage_release.py")
recipe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recipe)


class ObserverPackage(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        self.args = SimpleNamespace(archive=root / "release.zip", arch="aarch64", out=root / "stage",
                                    stage=root / "stage", dest=root / "image", readelf="readelf", loader="",
                                    bindir="/usr/bin", libexecdir="/usr/libexec", observer=True, require_licenses=False,
                                    observer_wrapper=FILES / "observer.sh.in")
        self.installed = self.args.dest / "usr/libexec/roskva"

    def stage(self, files, agent="roskva-agent"):
        files[agent] = b"\x7fELF\x02\x01" + bytes(12) + b"\xb7\x00"
        manifest = dict(system="linux", arch="aarch64", rust_target="aarch64-unknown-linux-gnu",
                        ros_distro="lyrical", sha256={k: recipe.sha(v) for k, v in files.items()})
        with ZipFile(self.args.archive, "w") as archive:
            for name, data in files.items():
                archive.writestr(name, data)
            archive.writestr("manifest.json", json.dumps(manifest))
        self.args.sha256 = recipe.sha(self.args.archive.read_bytes())
        elf = ("Requesting program interpreter: /lib/ld-linux-aarch64.so.1]\n"
               "(NEEDED) Shared library: [libc.so.6]\nFile: libc.so.6 Cnt: 1\nName: GLIBC_2.17 Flags:")
        with patch.object(recipe, "inspect_elf", return_value=elf):
            recipe.stage(self.args)

    def install(self):
        with patch.object(recipe, "sysroot"):
            recipe.install(self.args)

    def test_installed_observer_imports_without_checkout(self):
        self.stage({name: path.read_bytes() for name, path in runtime_sources(ROOT).items()})
        self.install()
        self.assertFalse((self.installed / "roskva_cli").exists())
        self.assertFalse((self.installed / "adapters/shared/export_probe.py").exists())
        subprocess.run([sys.executable, "-B", "-c",
                        "from observer.__main__ import Observer; "
                        "from observer.secure_readers import _signed_xml; "
                        "from shared_io.roskva_wire import Sender; "
                        "from adapters.shared import roskva_wire; assert Sender is roskva_wire.Sender"],
                       cwd=self.installed, env={}, check=True)
        (self.args.stage / "adapters/shared/roskva_wire.py").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "staged member changed"):
            self.install()

    def test_pre_rename_agent_cannot_be_installed_as_roskva(self):
        with self.assertRaisesRegex(ValueError, "Roskva archive"):
            self.stage({"shared_io/ros2_otel_wire.py": b"# old wire"}, agent="ros2-otel-agent")
        self.assertFalse(self.args.stage.exists())

    def test_minimal_with_and_without_signed_reader_support(self):
        files = {name: b"# minimal module" for name in recipe.MEMBERS}
        for signed in (False, True):
            if signed:
                files[recipe.OPTIONAL_OBSERVER_MODULE] = b"# signed readers"
            self.stage(files)
            self.install()
            self.assertEqual((self.installed / recipe.OPTIONAL_OBSERVER_MODULE).exists(), signed)
            self.assertFalse((self.installed / "adapters").exists())

    def test_recipe_requires_verified_notices_even_without_observer(self):
        recipe_text = next(FILES.parent.glob("*.bb")).read_text()
        self.assertIn('LICENSE = "Apache-2.0"', recipe_text)
        self.assertIn("stage --require-licenses", recipe_text)
        self.assertRegex(recipe_text, r"addtask stage_release .*before .*do_populate_lic")
        self.assertIn("file://LICENSE;md5=" + hashlib.md5((ROOT / "LICENSE").read_bytes()).hexdigest(), recipe_text)
        self.args.require_licenses = True
        self.args.observer = False
        files = {name: path.read_bytes() for name, path in runtime_sources(ROOT).items()}
        for name in recipe.LICENSE_FILES:
            with self.assertRaisesRegex(ValueError, "missing release license"):
                self.stage({k: v for k, v in files.items() if k != name})
        self.stage(files)
        self.install()
        for name in recipe.LICENSE_FILES:
            self.assertEqual((self.installed / name).read_bytes(), files[name])
        (self.args.stage / "NOTICE").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "staged member changed"):
            self.install()

    def test_incomplete_split_archive_is_refused(self):
        files = {name: path.read_bytes() for name, path in runtime_sources(ROOT).items()}
        del files["adapters/observer/core.py"]
        with self.assertRaisesRegex(ValueError, "incomplete observer adapter"):
            self.stage(files)
        self.assertFalse(self.args.out.exists())
