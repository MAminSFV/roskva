#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# In a Lyrical SROS2 provisioning shell. The wheel and project are existing, immutable, ABI-matched inputs.
set -euo pipefail
if [ "$#" != 6 ]; then
  echo 'usage: component.sh IMAGE@DIGEST PIXI PROJECT WHEEL_PREFIX DOMAIN NEW_OUT' >&2
  exit 2
fi
image=$1; pixi=$(realpath "$2"); project=$(realpath "$3"); wheel=$(realpath "$4"); domain=$5; out=$(realpath -m "$6")
[[ "$image" == *@sha256:* && "$domain" =~ ^[0-9]+$ && "$domain" -le 230 ]]
runner=$(cd "$(dirname "$0")" && pwd)
mkdir "$out"
keys=$(mktemp -d)
trap 'rm -rf -- "$keys"' EXIT
export ROS_DOMAIN_ID=$domain
ros2 security create_keystore "$keys/store" > "$out/provision.log" 2>&1
ros2 security generate_artifacts -k "$keys/store" -p "$runner/component-policy.xml" -e /sealed/server /sealed/client >> "$out/provision.log" 2>&1
for role in client server; do
  dir="$keys/store/enclaves/sealed/$role"
  openssl smime -verify -text -nointern -certfile "$dir/permissions_ca.cert.pem" -CAfile "$dir/permissions_ca.cert.pem" \
    -no-CApath -no-CAstore -in "$dir/permissions.p7s" > "$out/$role.signed-permissions.xml" 2>> "$out/provision.log"
done
sha256sum "$project/pixi.lock" "$runner/component.sh" "$runner/component.py" "$runner/component-policy.xml" "$pixi" > "$out/inputs.sha256"
sudo docker image inspect --platform linux/arm64 "$image" > "$out/image.json"
rc=0
sudo docker run --rm --pull never --platform linux/arm64 --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --user "$(id -u):$(id -g)" --tmpfs /tmp -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 \
  -e SSL_CERT_FILE=/trial/project/.pixi/envs/default/ssl/cacert.pem \
  -e ROS_SECURITY_ENABLE=true -e ROS_SECURITY_STRATEGY=Enforce -e ROS_SECURITY_KEYSTORE=/keys -e ROS_DOMAIN_ID="$domain" \
  -e ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST -e RMW_IMPLEMENTATION=rmw_cyclonedds_cpp \
  -v "$pixi:/probe/pixi:ro" -v "$project:/trial/project:ro" -v "$keys/store:/keys:ro" -v "$wheel:/wheel:ro" \
  -v "$runner:/runner:ro" -v "$out:/results:rw" -w /trial/project "$image" /probe/pixi run --no-config --as-is bash -ec \
  'export AMENT_PREFIX_PATH=/wheel:$AMENT_PREFIX_PATH; python /runner/component.py' > "$out/run.log" 2>&1 || rc=$?
printf '%s\n' "$rc" > "$out/exit.txt"
exit "$rc"
