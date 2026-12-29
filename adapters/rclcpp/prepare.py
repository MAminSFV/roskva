# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Stage a private rclcpp source package from the pinned upstream commit."""
import argparse
from pathlib import Path
import shutil
import subprocess
import tempfile
import zipfile


REVISIONS = {
    "32.0.3": "9a1e199abeea7ac07363d5c890bdf9078d2d3b3d",
    "32.0.4": "223654435dcde6965b9faa01c96f58bcf3f322d5",
}
HERE = Path(__file__).resolve().parent


def mark_changes(package: Path) -> None:
    for name, prefix in (("CMakeLists.txt", "#"), ("src/rclcpp/executor.cpp", "//")):
        path = package / name
        header = f"{prefix} Modified by M. Amin Safavi for Roskva callback recording.\n"
        path.write_bytes(header.encode() + path.read_bytes())
    shutil.copy2(HERE / "NOTICE.rclcpp", package / "NOTICE.rclcpp")


def stage(checkout: Path, destination: Path, version: str) -> None:
    revision = REVISIONS[version]
    if destination.exists():
        raise FileExistsError(f"Use a new directory for the overlay source: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        work = Path(temp).resolve()
        archive = work / "upstream.zip"
        subprocess.run(["git", "-C", str(checkout), "archive", "--format=zip",
                        f"--output={archive}", revision, "rclcpp"], check=True)
        with zipfile.ZipFile(archive) as content:
            content.extractall(work)
        # Operate in a new repository even when staging below an existing checkout.
        subprocess.run(["git", "init", "--quiet", str(work)], check=True)
        subprocess.run(["git", "-C", str(work), "apply", str(HERE / "lyrical-dispatch.patch")],
                       check=True)
        subprocess.run(["git", "-C", str(work), "apply", str(HERE / f"loan-{version}.patch")],
                       check=True)
        mark_changes(work / "rclcpp")
        for name in ("callback_recorder.cpp", "callback_recorder.hpp", "timer_schedule.hpp"):
            shutil.copy2(HERE / name, work / "rclcpp/src/rclcpp" / name)
        (work / "rclcpp").rename(destination)
    print(f"Staged rclcpp {version} ({revision}) with callback capture in {destination}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path, help="local ros2/rclcpp clone containing pinned revision")
    parser.add_argument("destination", type=Path, help="new directory, e.g. overlay_ws/src/rclcpp")
    parser.add_argument("--version", choices=REVISIONS, required=True, help="stock rclcpp version")
    args = parser.parse_args()
    stage(args.checkout.resolve(), args.destination.resolve(), args.version)
