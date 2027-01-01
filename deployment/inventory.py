# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""File inventories shared by local packaging, Docker source staging and release builds."""
import hashlib
import json
import os
import platform
from pathlib import Path
import shutil
from zipfile import ZipFile

AGENT = "roskva-agent"
EXECUTABLES = {AGENT, "roskva"}
PROFILE_LIBRARIES = {
    "linux": "libroskva_profile.so",
    "darwin": "libroskva_profile.dylib",
    "windows": "roskva_profile.dll",
}


def profile_library(system=None):
    """Use the archive target when cross-packaging, the local OS for native builds."""
    return PROFILE_LIBRARIES[system or platform.system().lower()]


# Add installed modules here. Both release source archives and qualification kits use these paths.
LICENSE_FILES = ("NOTICE", "LICENSE", "THIRD_PARTY_NOTICES.txt")
RUNTIME = (
    *LICENSE_FILES,
    "roskva", "GETTING_STARTED.md",
    "roskva_cli/__init__.py", "roskva_cli/main.py", "roskva_cli/environment.py",
    "roskva_cli/diagnostics.py", "roskva_cli/launch.py", "roskva_cli/supervision.py", "roskva_cli/profiles.py",
    "roskva_cli/dashboard.py", "roskva_cli/export.py", "roskva_cli/guide.py",
    "adapters/__init__.py", "adapters/observer/__init__.py", "adapters/observer/__main__.py",
    "adapters/observer/core.py", "adapters/observer/secure_readers.py", "adapters/observer/preview.py",
    "adapters/observer/profile.py",
    "adapters/shared/__init__.py", "adapters/shared/roskva_wire.py", "adapters/shared/export_probe.py",
    "adapters/rclpy/__init__.py", "adapters/rclpy/launcher.py", "adapters/rclpy/provider.py",
    "observer/preview.py", "shared_io/export_probe.py",
    "observer/__init__.py", "observer/__main__.py", "observer/core.py",
    "observer/secure_readers.py", "shared_io/roskva_wire.py",
    "launch/roskva.py", "launch/launch_prefix.py", "launch/rclpy_provider.py", "native/launch_profile.py",
    "examples/nav2/client.py", "examples/nav2/pilot_check.py", "examples/nav2/planner.yaml",
)
DASHBOARD = (
    "pins.json", "check.py", "compose.yaml", "collector.yaml", "loki.yaml", "mimir.yaml", "tempo.yaml",
    "grafana/dashboards/ros2.json", "grafana/provisioning/dashboards/ros2.yaml",
    "grafana/provisioning/datasources/ros2.yaml", "grafana/provisioning/alerting/ros2.yaml",
)
# Only the compiled dashboard ships to operators. Include the compiler in
# release source archives so the build can reject stale generated JSON.
DASHBOARD_SOURCES = tuple(f"examples/grafana/{module}.rs" for module in (
    "main", "nodes", "panels", "queries", "signals", "variables",
))
PROFILES = (
    "launch/profiles/linux-aarch64-rclpy-10.0.11-cyclonedds-robostack-py31410.json",
    "launch/profiles/linux-aarch64-rclpy-10.0.11-cyclonedds.json",
    "launch/profiles/linux-aarch64-rclpy-10.0.11-fastrtps-robostack-py31410.json",
    "launch/profiles/linux-aarch64-rclpy-10.0.11-fastrtps.json",
    "launch/profiles/linux-aarch64-rclpy-10.0.11-zenoh-robostack-py31410.json",
    "launch/profiles/linux-armv7l-rclpy-10.0.11-cyclonedds-resolute-source.json",
    "launch/profiles/linux-x86_64-rclpy-10.0.11-cyclonedds-robostack-py31410.json",
    "launch/profiles/linux-x86_64-rclpy-10.0.11-fastrtps-robostack-py31410.json",
    "launch/profiles/linux-x86_64-rclpy-10.0.11-fastrtps.json",
    "launch/profiles/linux-x86_64-rclpy-10.0.11-zenoh-robostack-py31410.json",
)
RUNTIME_PATHS = {name: name for name in (*RUNTIME, *PROFILES)}
RUNTIME_PATHS.update({"dashboard/" + name: "deployment/" + name for name in DASHBOARD})
RELEASE_INPUTS = (
    *RUNTIME_PATHS.values(), *DASHBOARD_SOURCES, "Cargo.toml", "Cargo.lock", "rust-toolchain.toml", "src",
    "deployment/inventory.py", "deployment/runtime.py", "deployment/versions.py", "deployment/webdocs.py", "deployment/webdocs.html",
    "qualification/recovery_smoke.py", "qualification/export_smoke.py", "qualification/profile_abi.py",
)
SIGNAL_TESTS = {
    name.replace("qualification/", "verification/"): name for name in ("qualification/clock/qualify.py", "qualification/clock/scenario.py",
                            "qualification/clock/gate.py", "qualification/security/scopes.py",
                            "qualification/security/robots.py")
}
SIGNAL_TESTS.update({name: name for name in ("LICENSE", "NOTICE")})
SIGNAL_TESTS["README.md"] = "qualification/signal-tests.md"


def sources(root, paths):
    """Resolve an installed-name to checkout-name map without following host symlinks."""
    root = root.resolve()
    result = {}
    for name, relative in sorted(paths.items()):
        path = root / relative
        if Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError(f"invalid package member: {name}")
        if path.resolve() != path or not path.is_relative_to(root) or not path.is_file():
            raise ValueError(f"expected ordinary source file for {relative}")
        result[name] = path
    return result


def profiles(root, *, allow_ci=False):
    names = {path.relative_to(root).as_posix() for path in (root / "launch/profiles").glob("*.json")}
    extra = names.difference(PROFILES)
    if not set(PROFILES) <= names or any(not allow_ci or not Path(p).match("ci-*.json") for p in extra):
        raise ValueError("unexpected or missing runtime profiles")
    return extra


def runtime_sources(root):
    profiles(root)
    return sources(root, RUNTIME_PATHS)


def copy_sources(folder, files, *, runtime=False):
    """Populate a fresh root, preserving source permissions only in the qualification kit."""
    folder.mkdir(parents=True, exist_ok=False)
    for name, source in files.items():
        if not source.is_file() or source.is_symlink():
            raise ValueError(f"expected ordinary file for {name}")
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(source, target)
        if runtime:
            target.chmod(0o755 if name in EXECUTABLES else 0o644)


def verify_archive(path, manifest):
    with ZipFile(path) as zipped:
        expected = set(manifest["sha256"]) | {"manifest.json"}
        if sorted(zipped.namelist()) != sorted(expected) or json.loads(zipped.read("manifest.json")) != manifest:
            raise ValueError("unexpected archive contents")
        for name, expected_hash in manifest["sha256"].items():
            if hashlib.sha256(zipped.read(name)).hexdigest() != expected_hash:
                raise ValueError(f"incorrect digest for {name}")


# Source trees are broader than the installed payload. Configuration, binary
# fixtures and capture formats are opt-in even inside these directories.
SOURCE_TREES = (
    ".github", "adapters", "deployment", "examples", "launch", "native", "observer", "protocol",
    "shared_io", "src", "tests", "qualification",
)
SOURCE_SUFFIXES = {
    ".py", ".rs", ".lean", ".c", ".cpp", ".hpp", ".patch", ".md", ".sh", ".bb", ".in",
}
SOURCE_NAMES = {"Dockerfile", "CMakeLists.txt", "package.xml", "LICENSE.rclcpp", "NOTICE.rclcpp", "layer.conf", "pixi.lock", "pixi.toml"}
QUALIFICATION_FILES = (
    "docs/proposals/navigation.yaml", "docs/observation-profiles.md", "docs/proposals/observation-profiles.md",
    "README.md", "CONTRIBUTING.md", "justfile", "tests/coverage-requirements.txt", "protocol/README.md", "protocol/v1.ndjson",
    "protocol/v1-invalid.ndjson", "verification/package.py", "qualification/test-requirements.txt",
    "docs/acceptance-tests.md", "docs/architecture.md", "docs/design.md", "docs/package-ownership.md",
    "docs/dashboard.md", "docs/ros.md", "docs/readiness.md", "docs/releasing.md", "docs/requirements.md",
    "docs/technical-specification.md", "qualification/timing/fixtures/vm-score-inputs.tar.gz",
    "qualification/timing/example-limits.json", "qualification/timing/target-vm-control.json",
    "qualification/security/policy.xml", "deployment/release-images.json",
    "native/tests/fixtures/multi-threaded-intra.json", "native/tests/dispatch-timing-limits.json",
    "adapters/rclpy/client_service_provider.py", "native/client_service_provider/CMakeLists.txt", "adapters/rclcpp/LICENSE.rclcpp",
    ".github/actionlint.yaml", ".github/actions/release-input/action.yml", "pyproject.toml", "deployment/python/requirements.txt",
)


def qualification_sources(root):
    """The Docker maintainer stage and full kit use an identical source selection."""
    names = set(QUALIFICATION_FILES) | set(SIGNAL_TESTS.values()) | (set(RELEASE_INPUTS) - {"src"})
    names.update(profiles(root, allow_ci=True))
    ignored = {"__pycache__", "evidence", "keystore", "results", "build", "dist", "target", "install", "log"}
    for directory in SOURCE_TREES:
        for parent, dirs, filenames in os.walk(root / directory):
            dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ignored]
            for filename in filenames:
                if filename.startswith("."):
                    continue
                path = (Path(parent) / filename).relative_to(root)
                if (path.suffix in SOURCE_SUFFIXES or filename in SOURCE_NAMES
                        or path.match(".github/workflows/*.yml")
                        or path.match("qualification/middleware/robostack-security/*-policy.xml")):
                    names.add(path.as_posix())
    # Replay tools tied to private historical captures cannot run from a kit.
    names.difference_update({"qualification/outage/package_candidate.py", "native/tests/dispatch_negative_control.py"})
    paths = {name: name for name in names}
    # Materialize legacy entry points for ZIP extractors without POSIX symlinks.
    paths["qualification/lgtm/pins.json"] = "deployment/pins.json"
    for name, path in list(paths.items()):
        if name.startswith("qualification/") and name != "qualification/run.py":
            paths[name.replace("qualification/", "verification/", 1)] = path
    return sources(root, paths)
