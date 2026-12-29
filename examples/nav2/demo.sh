#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Build from a small source context and leave the dashboard up for inspection.
set -euo pipefail
cd "$(dirname "$0")/../.."
project=${COMPOSE_PROJECT_NAME:-roskva-nav2}
image="$project-demo:local"
if docker compose version >/dev/null 2>&1; then
    compose=(docker compose)
else
    compose=(docker-compose)
fi
compose+=(-p "$project" -f deployment/compose.yaml -f deployment/pins.json)
case "${1:-up}" in
    down) "${compose[@]}" down; exit ;;
    up) ;;
    *) echo "Usage: $0 [up|down]" >&2; exit 2 ;;
esac
build=(build)
if [[ -n "${ROS_IMAGE:-}" ]]; then build+=(--build-arg "ROS_IMAGE=$ROS_IMAGE"); fi
COPYFILE_DISABLE=1 tar --exclude='__pycache__' --exclude='*.pyc' -cf - \
    Cargo.toml Cargo.lock src deployment/build_deb.py deployment/inventory.py deployment/runtime.py deployment/versions.py deployment/webdocs.{py,html} deployment/check.py deployment/{compose,collector,loki,mimir,tempo}.yaml \
    deployment/grafana deployment/pins.json deployment/ros_container_limits.sh \
    roskva_cli/*.py observer/*.py launch/*.py launch/profiles/*.json \
    adapters/__init__.py adapters/{observer,shared}/*.py adapters/rclpy/{__init__,launcher,provider}.py \
    shared_io/*.py native/launch_profile.py examples/nav2/{*.py,Dockerfile,planner.yaml} roskva GETTING_STARTED.md LICENSE NOTICE THIRD_PARTY_NOTICES.txt |
    docker "${build[@]}" -t "$image" -f examples/nav2/Dockerfile -
"${compose[@]}" up -d --wait
docker run --rm --network "${project}_default" \
    -e OTEL_EXPORTER_OTLP_ENDPOINT=http://collector:4318 \
    -e ROSKVA_GRAFANA_PUBLIC_URL=http://127.0.0.1:3000 "$image"
