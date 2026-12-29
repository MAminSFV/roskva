#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Execute one read-only image, stock RoboStack build, core and companion combination in a private domain.
set -eu
if [[ $# != 10 ]]; then
 echo 'usage: callbacks.sh IMAGE@DIGEST PIXI PROJECT WHEEL CORE_DIR CORE_ZIP COMPANION_ZIP DECODER TOOLS NEW_OUT' >&2; exit 2
fi
image=$1; pixi=$(realpath "$2"); project=$(realpath "$3"); wheel=$(realpath "$4"); core=$(realpath "$5"); archive=$(realpath "$6"); companion=$(realpath "$7"); decoder=$(realpath "$8"); tools=$(realpath "$9"); out=$(realpath -m "${10}")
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
sha256sum "$archive" "$companion" "$project/pixi.lock" "$runner/callback-policy.xml" "$runner/callback_python.py" "$runner/callbacks_inside.sh" "$runner/callbacks.sh" > "$out/inputs.sha256"
python3 - "$core" "$archive" > "$out/verified-archive.txt" <<'PY'
import sys
from pathlib import Path
from zipfile import ZipFile
with ZipFile(sys.argv[2]) as archive:
    files=[entry for entry in archive.infolist() if not entry.is_dir()]
    if not all((Path(sys.argv[1])/e.filename).read_bytes()==archive.read(e) for e in files):
        raise ValueError('installed product differs from sealed archive')
    print(len(files))
PY
sudo docker image inspect --platform linux/arm64 "$image" > "$out/image.json"
rc=0
sudo docker run --rm --pull never --platform linux/arm64 --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
  --user "$(id -u):$(id -g)" --tmpfs /tmp -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 -e SSL_CERT_FILE=/trial/project/.pixi/envs/default/ssl/cacert.pem \
  -e ROS_SECURITY_ENABLE=true -e ROS_SECURITY_STRATEGY=Enforce -e ROS_SECURITY_KEYSTORE=/keys -e ROS_DOMAIN_ID="$ROS_DOMAIN_ID" \
  -e ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST -e RMW_IMPLEMENTATION=rmw_cyclonedds_cpp \
  -v "$pixi:/probe/pixi:ro" -v "$project:/trial/project:ro" -v "$wheel:/wheel:ro" -v "$core:/product:ro" \
  -v "$companion:/archive/companion.zip:ro" -v "$tools/native:/native:ro" -v "$tools/qualification:/tools:ro" -v "$decoder:/decoder:ro" \
  -v "$runner:/runner:ro" -v "$work/store:/keys:ro" -v "$out:/results:rw" -w /trial/project "$image" \
  /probe/pixi run --no-config --as-is bash /runner/callbacks_inside.sh > "$out/run.log" 2>&1 || rc=$?
printf '%s\n' "$rc" > "$out/exit.txt"
exit "$rc"
