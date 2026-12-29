#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Run inside an activated ROS 2 Lyrical environment and a fresh ROS domain.
set -eo pipefail
repo_dir="$(cd "$(dirname "$0")/.." && pwd)"
if [[ "${ROS_DISTRO:-}" != lyrical ]]; then
  echo "Activate ROS 2 Lyrical first" >&2
  exit 2
fi
stock_version=$(python3 - <<'PY'
import xml.etree.ElementTree as ET
from pathlib import Path
from ament_index_python.packages import get_package_share_directory
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
version = ET.parse(Path(get_package_share_directory("rclcpp")) / "package.xml").findtext("version")
if version not in ("32.0.3", "32.0.4"):
    raise SystemExit(f"Unsupported native source profile: installed rclcpp {version}")
print(version)
PY
)

stock_runtime="$(ros2 pkg prefix rclcpp)/lib/librclcpp.so"
run_dir="$(mktemp -d)"
echo "Wheel build and evidence directory: $run_dir"
agent="${ROSKVA_AGENT:-$repo_dir/target/release/roskva-agent}"
test -x "$agent"
agent="$(realpath "$agent")"
core_archive=""
if [[ -n "${ROSKVA_CORE_ARCHIVE:-}" ]]; then
  core_archive="$(realpath "$ROSKVA_CORE_ARCHIVE")"
fi
ref_dir="$run_dir/upstream"
if [[ -n "${ROSKVA_RCLCPP_SOURCE:-}" ]]; then
  ref_dir="$(realpath "$ROSKVA_RCLCPP_SOURCE")"
fi
artifact_dir=""
if [[ -n "${ROSKVA_ARTIFACT_DIR:-}" ]]; then
  mkdir -p "$ROSKVA_ARTIFACT_DIR"
  artifact_dir="$(realpath "$ROSKVA_ARTIFACT_DIR")"
  preserve_results() {
    shopt -s nullglob
    local outputs=("$run_dir"/*.json "$run_dir"/roskva-rclcpp-*.zip)
    if (( ${#outputs[@]} )); then cp "${outputs[@]}" "$artifact_dir/"; fi
    for evidence_dir in "$run_dir/handler-timing" "$run_dir/nested" "$run_dir/launch-startup"; do
      if [[ -d "$evidence_dir" ]]; then cp -R "$evidence_dir" "$artifact_dir/"; fi
    done
  }
  trap preserve_results EXIT
fi
mkdir -p "$run_dir/stock" "$run_dir/overlay/src"
cd "$run_dir/stock"
fixtures=("$repo_dir/native/wheel_components")
if [[ -n "$core_archive" ]]; then
  fixtures+=("$repo_dir/native/tests/nested_component" "$repo_dir/native/tests/startup_fault_component")
fi
colcon build --base-paths "${fixtures[@]}" --cmake-args -DBUILD_TESTING=OFF -DCMAKE_BUILD_TYPE=Release
source install/local_setup.bash

(
  cd "$run_dir/overlay"
  if [[ -z "${ROSKVA_RCLCPP_SOURCE:-}" ]]; then
    git clone --depth=1 --branch "$stock_version" https://github.com/ros2/rclcpp "$ref_dir"
  fi
  python3 "$repo_dir/adapters/rclcpp/prepare.py" --version "$stock_version" "$ref_dir" src/rclcpp
  colcon build --base-paths src --packages-select rclcpp --cmake-args -DBUILD_TESTING=OFF -DCMAKE_BUILD_TYPE=Release
)
bash "$repo_dir/native/tests/qualify-linux.sh" "$run_dir" "$agent" "$stock_runtime" "$run_dir/overlay/install" "$stock_version"
if [[ -n "$core_archive" ]]; then
  companion_archive="$run_dir/roskva-rclcpp-$stock_version-linux-$(uname -m).zip"
  failed=0
  python3 "$repo_dir/native/tests/qualify_nested.py" --agent "$agent" --bundle "$run_dir/extracted" \
    --core-archive "$core_archive" --companion-archive "$companion_archive" --out "$run_dir/nested" || failed=1
  python3 "$repo_dir/native/tests/qualify_native_startup.py" --agent "$agent" --bundle "$run_dir/extracted" \
    --reference-archive "$companion_archive" --first-domain 91 --out "$run_dir/launch-startup" || failed=1
  exit "$failed"
fi
