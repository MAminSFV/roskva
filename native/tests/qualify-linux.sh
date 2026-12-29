#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Exercise existing native builds from a stock fixture environment, then roll back.
set -eo pipefail
run_dir=$(realpath "$1")
agent=$(realpath "$2")
stock_runtime=$3
provider_prefix=$(realpath "$4")
stock_version=$5
native_dir="$(cd "$(dirname "$0")/.." && pwd)"
bundle="$run_dir/roskva-rclcpp-$stock_version-linux-$(uname -m).zip"
(
  source "$provider_prefix/local_setup.bash"
  failed=0
  for executor in single-threaded multi-threaded; do
    for delivery in intra rmw; do
      report="$run_dir/$executor-$delivery.json"
      if ! python3 "$native_dir/tests/qualify.py" --agent "$agent" --executor "$executor" --delivery "$delivery" \
        --stock-runtime "$stock_runtime" --provider "$provider_prefix/rclcpp/lib/librclcpp.so" --output "$report"; then
        failed=1
      fi
    done
  done
  if (( failed )); then exit 1; fi
)
# Start the stock controls outside the private overlay's search path.
python3 "$native_dir/package_profile.py" --provider "$provider_prefix/rclcpp/lib/librclcpp.so" \
  --agent "$agent" --stock-runtime "$stock_runtime" --schedule-evidence "$run_dir/handler-timing" \
  --output "$bundle" "$run_dir/"{single,multi}-threaded-{intra,rmw}.json
python3 -m zipfile -e "$bundle" "$run_dir/extracted"
cp "$run_dir/extracted/profile.json" "$run_dir/profile.json"
ROSKVA_TIMER_DEADLINE_NS=10000000 python3 "$native_dir/tests/qualify.py" --agent "$agent" --bundle "$run_dir/extracted" \
  --provider "$run_dir/extracted/lib/librclcpp.so" --stock-runtime "$stock_runtime" \
  --output "$run_dir/relocated.json"
python3 "$native_dir/tests/qualify.py" --agent "$agent" --ordinary \
  --provider "$run_dir/extracted/lib/librclcpp.so" --stock-runtime "$stock_runtime" \
  --output "$run_dir/rollback.json"
python3 "$native_dir/tests/recovery.py" --agent "$agent" --bundle "$run_dir/extracted" --output "$run_dir/recovery.json"
echo "Qualified composition smoke bundle: $bundle"
