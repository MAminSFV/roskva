#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Linux host, activated Lyrical/OTLP test environment, and all pinned images already cached.
set -euo pipefail
if (( $# < 4 || $# > 5 )); then
    echo "Usage: run_direct.sh PRODUCT_ROOT CORE_ZIP FRESH_EVIDENCE ROS_DOMAIN_ID [PYTHON_RUNNER]" >&2
    exit 2
fi
product=$(realpath "$1")
archive=$(realpath "$2")
evidence=$(realpath -m "$3")
domain=$4
here=$(cd "$(dirname "$0")" && pwd)
mkdir "$evidence"
project="roskva-direct-$domain"
compose=(sudo docker compose -p "$project" -f "$product/deployment/compose.yaml" -f "$here/pins.json")
if [[ -n "$("${compose[@]}" ps -aq)" ]]; then
    echo "Existing containers belong to $project" >&2
    exit 1
fi
trap 'result=$?; "${compose[@]}" ps --format json > "$evidence/containers.ndjson"; "${compose[@]}" logs --no-color > "$evidence/stack.log"; "${compose[@]}" down -v > "$evidence/down.log" 2>&1; "${compose[@]}" ps -aq > "$evidence/remaining-containers.txt"; exit "$result"' EXIT
cp "$here/pins.json" "$evidence/pins.json"
free -m > "$evidence/memory-before.txt"
"${compose[@]}" up -d --pull never > "$evidence/up.log" 2>&1
for svc in mimir tempo loki; do
    id=$("${compose[@]}" ps -q "$svc")
    address=$(sudo docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$id")
    case "$svc" in mimir) port=9009 ;; tempo) port=3200 ;; loki) port=3100 ;; esac
    curl --noproxy '*' -fsS --retry 60 --retry-all-errors --retry-delay 1 --max-time 3 --retry-max-time 100 \
        "http://$address:$port/ready" > "$evidence/$svc-ready.txt" 2> "$evidence/$svc-ready.log"
done
curl --noproxy '*' -fsS --retry 30 --retry-all-errors --retry-delay 1 --max-time 3 \
    http://127.0.0.1:3000/api/dashboards/uid/ros2-observation > "$evidence/dashboard.json"
free -m > "$evidence/memory-ready.txt"
readarray -t ids < <("${compose[@]}" ps -q)
sudo docker stats --no-stream --format '{{json .}}' "${ids[@]}" > "$evidence/stack-resources.ndjson"
extra=()
if [[ ${ROSKVA_TEST_CLIENT_RTT:-0} == 1 ]]; then extra+=(--check-client-rtt); fi
"${5:-python}" "$here/direct_callback.py" --product-root "$product" --reference-archive "$archive" --domain "$domain" \
    --out "$evidence/wheel" "${extra[@]}" > "$evidence/gate.log" 2>&1
