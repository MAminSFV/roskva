#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Qualification on an otherwise idle Linux ARM64 host with local pinned images and a staged stock wheel.
set -euo pipefail
if (( $# < 9 || $# > 11 )); then
 echo 'usage: live.sh CORE_ZIP NOBLE_CPP_ZIP DEBIAN_CPP_ZIP PIXI PROJECT WHEEL DECODER TOOLS NEW_OUT [both|noble|debian] [both|python|cpp]' >&2; exit 2
fi
target=${10:-both}; language=${11:-both}
case "$target" in both) rows=(noble debian);; noble|debian) rows=("$target");; *) exit 2;; esac
case "$language" in both|python|cpp) ;; *) exit 2;; esac
corezip=$(realpath "$1"); noble=$(realpath "$2"); debian=$(realpath "$3"); pixi=$(realpath "$4"); project=$(realpath "$5"); wheel=$(realpath "$6"); decoder=$(realpath "$7"); tools=$(realpath "$8"); out=$(realpath -m "$9")
runner=$(cd "$(dirname "$0")" && pwd)
mkdir "$out"
work=$(mktemp -d)
compose=(sudo docker compose -p roskva-signed-cyclone-181 -f "$work/core/deployment/compose.yaml" -f "$tools/verification/lgtm/pins.json")
started=0
cleanup() {
 rc=$?
 if [[ "$started" == 1 ]]; then
  "${compose[@]}" ps --format json > "$out/containers.ndjson"; "${compose[@]}" logs --no-color > "$out/stack.log"
  "${compose[@]}" down -v > "$out/down.log" 2>&1; "${compose[@]}" ps -aq > "$out/remaining-containers.txt"
 fi
 rm -rf -- "$work"
 exit "$rc"
}
trap cleanup EXIT
for pair in "core:$corezip" "noble:$noble" "debian:$debian"; do
 name=${pair%%:*}; archive=${pair#*:}; python3 -m zipfile -e "$archive" "$work/$name"
 python3 - "$archive" "$work/$name" "$out/$name-members.json" <<'PY'
import hashlib,json,sys
from zipfile import ZipFile
from pathlib import Path
with ZipFile(sys.argv[1]) as z:
    members={n:hashlib.sha256(z.read(n)).hexdigest() for n in z.namelist()}
    if any(hashlib.sha256((Path(sys.argv[2])/n).read_bytes()).hexdigest()!=v for n,v in members.items()):
        raise ValueError('mismatching installed files')
    Path(sys.argv[3]).write_text(json.dumps(members,indent=2)+'\n')
PY
done
chmod 755 "$work/core/roskva-agent"
sha256sum "$corezip" "$debian" "$noble" "$project/pixi.lock" "$runner/live.sh" "$runner/live-policy.xml" "$runner/live_cpp.py" "$runner/live_dds.py" "$tools/verification/lgtm/direct_callback.py" "$tools/verification/lgtm/client_rtt.py" > "$out/inputs.sha256"
cp "$tools/verification/lgtm/pins.json" "$out/pins.json"
free -m > "$out/free-before.txt"
test -z "$("${compose[@]}" ps -aq)"
started=1
"${compose[@]}" up -d --pull never > "$out/up.log" 2>&1
for target in mimir:9009 tempo:3200 loki:3100; do
 svc=${target%:*}; port=${target#*:}; id=$("${compose[@]}" ps -q "$svc"); ip=$(sudo docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$id")
 curl --noproxy '*' -fsS --retry 50 --retry-all-errors --retry-delay 1 --max-time 3 --retry-max-time 70 "http://$ip:$port/ready" > "$out/$svc-ready.txt" 2> "$out/$svc-ready.log"
done
curl --noproxy '*' -fsS --retry 30 --retry-all-errors --retry-delay 1 --max-time 3 http://127.0.0.1:3000/api/dashboards/uid/ros2-observation > "$out/dashboard.json"
free -m > "$out/free-with-gateway.txt"
fail=0
for row in "${rows[@]}"; do
 d="$out/$row"; mkdir "$d"; export ROS_DOMAIN_ID=181; companion=$noble; image=ubuntu@sha256:562111b88caa79c71391c0c4d3c2114a7d5c35915c20561fd893cb1e07929e6b
 if [[ "$row" == debian ]]; then export ROS_DOMAIN_ID=182; companion=$debian; image=debian@sha256:3cda3ca472ce45507a5109c6a3907093e24d9ae67d55954c9a07a45665dafba2; fi
 keys="$work/keys-$row"
 ros2 security create_keystore "$keys" > "$d/provision.log" 2>&1
 ros2 security generate_artifacts -k "$keys" -p "$runner/live-policy.xml" -e /live/observer /live/wheel /live/driver >> "$d/provision.log" 2>&1
 for role in observer wheel driver; do
  enclave="$keys/enclaves/live/$role"
  for doc in governance permissions; do
   openssl smime -verify -text -nointern -certfile "$enclave/permissions_ca.cert.pem" -CAfile "$enclave/permissions_ca.cert.pem" -no-CApath -no-CAstore -in "$enclave/$doc.p7s" > "$d/$role.$doc.xml" 2>> "$d/provision.log"
  done
 done
 sudo docker image inspect --platform linux/arm64 "$image" > "$d/image.json"
 rc=0
 sudo docker run --rm --pull never --platform linux/arm64 --network host --read-only --cap-drop ALL --security-opt no-new-privileges \
 --user "$(id -u):$(id -g)" --tmpfs /tmp -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 -e SSL_CERT_FILE=/trial/project/.pixi/envs/default/ssl/cacert.pem \
 -e NO_PROXY=localhost,127.0.0.1 -e RUN_LANGUAGE="$language" -e ROS_DOMAIN_ID="$ROS_DOMAIN_ID" -e ROS_SECURITY_ENABLE=true -e ROS_SECURITY_STRATEGY=Enforce -e ROS_SECURITY_KEYSTORE=/keys \
 -e ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST -e RMW_IMPLEMENTATION=rmw_cyclonedds_cpp \
 -v "$pixi:/pixi:ro" -v "$project:/trial/project:ro" -v "$keys:/keys:ro" -v "$wheel:/wheel:ro" -v "$decoder:/decoder:ro" \
 -v "$tools/verification/lgtm:/gates:ro" -v "$runner:/runner:ro" -v "$tools/native:/native:ro" -v "$d:/results:rw" \
 -v "$work/core:/core:ro" -v "$work/$row:/bundle:ro" -v "$corezip:/archives/core.zip:ro" -v "$companion:/archives/companion.zip:ro" \
 -w /trial/project "$image" /pixi run --no-config --as-is bash -ec '
  export AMENT_PREFIX_PATH=/wheel:$AMENT_PREFIX_PATH PYTHONPATH=/decoder:/gates:/native/tests:/native:${PYTHONPATH:-}
  python /runner/live_dds.py > /results/dds.json 2> /results/dds.log
  rc=0; cpp=0
  if [[ "$RUN_LANGUAGE" != cpp ]]; then
   python /gates/direct_callback.py --secured-fixture --product-root /core --reference-archive /archives/core.zip --domain "$ROS_DOMAIN_ID" --out /results/python > /results/python.log 2>&1 || rc=$?
   echo "$rc" > /results/python.exit
  fi
  if [[ "$RUN_LANGUAGE" != python ]]; then
   python /runner/live_cpp.py /results/cpp > /results/cpp.log 2>&1 || cpp=$?
   echo "$cpp" > /results/cpp.exit
  fi
  test "$rc" -eq 0 && test "$cpp" -eq 0
 ' > "$d/run.log" 2>&1 || rc=$?
 echo "$rc" > "$d/exit.txt"; echo "$row: $rc"
 if [[ "$rc" != 0 ]]; then fail=1; fi
done
exit "$fail"
