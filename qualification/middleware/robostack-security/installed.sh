#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Run within an activated SROS2 maintainer shell on the native qualification host.
set -euo pipefail
if [[ $# != 10 ]]; then
 echo 'usage: installed.sh IMAGE@DIGEST PIXI PROJECT WHEEL CORE_ZIP CYCLONE_ZIP FASTDDS_ZIP DECODER TOOLS NEW_OUT' >&2; exit 2
fi
image=$1; pixi=$(realpath "$2"); project=$(realpath "$3"); wheel=$(realpath "$4"); archive=$(realpath "$5"); cyclone=$(realpath "$6"); fast=$(realpath "$7"); decoder=$(realpath "$8"); tools=$(realpath "$9"); out=$(realpath -m "${10}")
runner=$(cd "$(dirname "$0")" && pwd)
[[ "$image" == *@sha256:* ]]
mkdir "$out"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
export ROS_DOMAIN_ID=176
ros2 security create_keystore "$work/store" > "$out/provision.log" 2>&1
ros2 security generate_artifacts -k "$work/store" -p "$runner/callback-policy.xml" -e / >> "$out/provision.log" 2>&1
for doc in governance permissions; do
 e="$work/store/enclaves"
 openssl smime -verify -text -nointern -certfile "$e/permissions_ca.cert.pem" -CAfile "$e/permissions_ca.cert.pem" -no-CApath -no-CAstore -in "$e/$doc.p7s" > "$out/$doc.xml" 2>> "$out/provision.log"
done
for pair in "core:$archive" "cyclone:$cyclone" "fast:$fast"; do
 name=${pair%%:*}; path=${pair#*:}
 python3 -m zipfile -e "$path" "$work/$name"
 python3 - "$path" "$work/$name" > "$out/$name members.json" <<'PY'
import json,sys,hashlib
from pathlib import Path
from zipfile import ZipFile
with ZipFile(sys.argv[1]) as z:
    items={n:hashlib.sha256(z.read(n)).hexdigest() for n in z.namelist()}
    assert all(hashlib.sha256((Path(sys.argv[2])/n).read_bytes()).hexdigest()==v for n,v in items.items())
    print(json.dumps(items,indent=2))
PY
done
chmod 755 "$work/core/roskva-agent"
sudo docker image inspect --platform linux/arm64 "$image" > "$out/image.json"
sha256sum "$archive" "$cyclone" "$fast" "$project/pixi.lock" "$runner/installed_python.py" "$runner/installed.sh" > "$out/inputs.sha256"
fail=0
for test in cyclone fast; do
 d="$out/$test"; mkdir "$d"
 if [[ "$test" == cyclone ]]; then
   rmw=rmw_cyclonedds_cpp
   security=(-e ROS_SECURITY_ENABLE=true -e ROS_SECURITY_STRATEGY=Enforce -e ROS_SECURITY_KEYSTORE=/keys -v "$work/store:/keys:ro")
 else
   rmw=rmw_fastrtps_cpp
   security=()
 fi
 rc=0
 sudo docker run --rm --pull never --platform linux/arm64 --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
 --user "$(id -u):$(id -g)" --tmpfs /tmp -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 -e SSL_CERT_FILE=/trial/project/.pixi/envs/default/ssl/cacert.pem \
 -e ROS_DOMAIN_ID="$ROS_DOMAIN_ID" -e ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST -e RMW_IMPLEMENTATION="$rmw" "${security[@]}" \
 -v "$pixi:/pixi:ro" -v "$project:/trial/project:ro" -v "$wheel:/wheel:ro" -v "$work/core:/core:ro" -v "$work/$test:/bundle:ro" \
 -v "$tools/native:/native:ro" -v "$tools/qualification:/tools:ro" -v "$decoder:/decoder:ro" -v "$runner:/runner:ro" -v "$d:/results:rw" \
 -w /trial/project "$image" /pixi run --no-config --as-is bash -ec '
  export PYTHONPATH=/tools:/decoder:${PYTHONPATH:-} AMENT_PREFIX_PATH=/wheel:$AMENT_PREFIX_PATH
  python /runner/installed_python.py > /results/python.log 2>&1
  common=(--agent /core/roskva-agent --provider /bundle/lib/librclcpp.so --stock-runtime /trial/project/.pixi/envs/default/lib/librclcpp.so)
  python /native/tests/qualify.py "${common[@]}" --bundle /bundle --output /results/strict.json > /results/strict.log 2>&1
  python /native/tests/qualify.py "${common[@]}" --ordinary --output /results/rollback.json > /results/rollback.log 2>&1
  ' > "$d/run.log" 2>&1 || rc=$?
 echo "$rc" > "$d/exit.txt"
 if [[ "$rc" != 0 ]]; then fail=1; fi
done
exit "$fail"
