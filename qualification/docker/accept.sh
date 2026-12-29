#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# One native middleware trial. Keep the sealed build outside the evidence tree.
set -euo pipefail
inputs=${RUNNER_TEMP:?}/dropin
results=results/${RMW_IMPLEMENTATION:?}
mkdir -p results
mkdir "$results"
(cd "$inputs" && sha256sum -c SHA256SUMS)
docker load -i "$inputs/runtime.tar.gz"
test "$(docker image inspect -f '{{.Architecture}}' roskva-runtime)" = "${CPU:?}"
docker image inspect -f '{{.Id}}' roskva-runtime > "$results/runtime-image-id"
cp "$inputs/SHA256SUMS" "$results/"
uname -a > "$results/kernel.txt"
docker run --rm roskva-runtime dpkg-query -W > "$results/packages.tsv"

phase() {
    echo "::group::$RMW_IMPLEMENTATION / $1"
    local status=0
    bash qualification/docker/run.sh "$1" "$inputs" "$results" || status=$?
    echo "::endgroup::"
    return "$status"
}

# Collect independent evidence after failures. Only test a qualified companion.
failed=0
phase python || failed=1
if [[ $CPU == arm64 && $RMW_IMPLEMENTATION == rmw_zenoh_cpp ]]; then
    phase zenoh-driver || failed=1
fi
if [[ $RMW_IMPLEMENTATION == rmw_cyclonedds_cpp ]]; then
    phase cold || failed=1
fi
phase qualify && phase cpp || failed=1

# A separate Compose project prevents a failed trial from sharing backend data.
stack=(docker compose -p "dropin-$RMW_IMPLEMENTATION" -f deployment/compose.yaml)
cleanup() {
    local status=$?
    "${stack[@]}" images > "$results/stack-images.txt" || status=1
    "${stack[@]}" logs --no-color > "$results/stack.log" || status=1
    "${stack[@]}" down -v || status=1
    exit "$status"
}
trap cleanup EXIT
"${stack[@]}" up -d
for service in mimir loki tempo; do
    case "$service" in mimir) port=9009;; loki) port=3100;; tempo) port=3200;; esac
    container=$("${stack[@]}" ps -q "$service")
    ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$container")
    curl -fsS --retry 60 --retry-all-errors --retry-delay 1 --max-time 3 \
        "http://$ip:$port/ready" > "$results/$service-ready.txt"
done
curl -fsS --retry 60 --retry-all-errors --retry-delay 1 \
    http://127.0.0.1:3000/api/dashboards/uid/ros2-observation > "$results/dashboard.json"
phase lgtm || failed=1
exit "$failed"
