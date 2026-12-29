#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail
export AMENT_PREFIX_PATH=/wheel:$AMENT_PREFIX_PATH
export PYTHONPATH=/tools:/decoder:${PYTHONPATH:-}
p=/trial/project/.pixi/envs/default
agent=/product/roskva-agent
root=/results
python /runner/callback_python.py > "$root/python.log" 2>&1 || echo "$?" > "$root/python.exit"
if [[ ! -e "$root/python.exit" ]]; then echo 0 > "$root/python.exit"; fi
python -m zipfile -e /archive/companion.zip "$root/parent"
mkdir "$root/experimental"
cp "$root/parent/launch_profile.py" "$root/experimental/"
mkdir "$root/experimental/lib"
cp "$root/parent/lib/librclcpp.so" "$root/experimental/lib/"
provider=$root/experimental/lib/librclcpp.so
common=(--agent "$agent" --stock-runtime "$p/lib/librclcpp.so" --provider "$provider")
sha256sum "$agent" "$p/lib/librclcpp.so" /lib/ld-linux-aarch64.so.1 "$p/lib/rclcpp_components/component_container" /wheel/lib/libwheel_components.so "$provider" > "$root/before.sha256"
rc=0
ROSKVA_TOKEN=local-test-only-synthetic python "$root/parent/launch_profile.py" run --strict -- --help > "$root/original-strict.log" 2>&1 || rc=$?
test "$rc" -eq 78
echo "$rc" > "$root/original-strict.exit"
python /native/tests/qualify.py "${common[@]}" --ordinary --output "$root/ordinary.json" > "$root/ordinary.log" 2>&1
reports=()
fail=0
for executor in single-threaded multi-threaded; do
 for delivery in intra rmw; do
  name="$executor-$delivery"
  reports+=("$root/$name.json"); rc=0
  python /native/tests/qualify.py "${common[@]}" --glibc-preload --executor "$executor" --delivery "$delivery" --output "$root/$name.json" > "$root/$name.log" 2>&1 || rc=$?
  echo "$rc" > "$root/$name.exit"
  if [[ "$rc" != 0 ]]; then fail=1; fi
 done
done
if [[ "$fail" == 0 ]]; then
 python "$root/parent/launch_profile.py" profile "${reports[@]}" > "$root/experimental/profile.json"
 python /native/tests/qualify.py "${common[@]}" --bundle "$root/experimental" --output "$root/activation.json" > "$root/activation.log" 2>&1
 mkdir "$root/handlers"
 for executor in single-threaded multi-threaded; do
  rc=0
  python /native/tests/qualify_handlers.py "${common[@]}" --bundle "$root/experimental" --executor "$executor" --scope secure-cyclone \
    --output "$root/handlers/$executor.json" --wire-output "$root/handlers/$executor.ndjson" > "$root/handlers/$executor.log" 2>&1 || rc=$?
  echo "$rc" > "$root/handlers/$executor.exit"
  if [[ "$rc" != 0 ]]; then fail=1; fi
 done
fi
python /native/tests/qualify.py "${common[@]}" --ordinary --output "$root/rollback.json" > "$root/rollback.log" 2>&1
sha256sum -c "$root/before.sha256" > "$root/after.txt"
test "$(cat "$root/python.exit")" -eq 0
exit "$fail"
