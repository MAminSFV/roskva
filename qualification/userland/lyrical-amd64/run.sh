#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

phase=$1
archive=/archives/roskva-linux-x86_64.zip
if [[ ${2:-} == inside ]]; then
    case "$phase" in
        observer|rollback)
            if [[ $phase == observer ]]; then
                python /tests/userland/lyrical-amd64/runtime.py > /results/runtime.json
                script=ros_userland.py
                options=(--callback-mode automatic)
            else
                script=ros_userland_auto_profile.py
                options=(--control-rollback)
            fi
            exec python "/tests/$script" --archive "$archive" --out "/results/$phase" \
                --execution native --scope-prefix "$SCOPE" "${options[@]}"
            ;;
        sigterm)
            exec python /tests/ros_userland_sigterm.py --execution native --archive "$archive" --out "/results/$phase"
            ;;
        controlled-sigterm)
            exec python /tests/ros_userland_shutdown_location.py --archive "$archive" --out "/results/$phase"
            ;;
        clock|scopes|startup|async)
            export PYTHONPATH="/witness${PYTHONPATH:+:$PYTHONPATH}"
            export PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python
            root=/results/rollback/product
            case "$phase" in
                clock)
                    script=/tests/clock/qualify.py
                    options=(--agent "$root/roskva-agent" --reference-archive "$archive")
                    ;;
                scopes)
                    script=/tests/security/scopes.py
                    options=(--agent "$root/roskva-agent")
                    ;;
                startup)
                    script=$root/launch/tests/startup_smoke.py
                    options=()
                    ;;
                async)
                    script=$root/launch/tests/async_smoke.py
                    options=(--reference-archive "$archive")
                    ;;
            esac
            exec python "$script" --product-root "$root" \
                --out "/results/$phase" "${options[@]}"
            ;;
        *) exit 2 ;;
    esac
fi

mounts=()
if [[ $phase != observer && $phase != rollback ]]; then
    mounts=(-v "$RUNNER_TEMP/witness:/witness:ro")
fi
docker run --rm --platform linux/amd64 --network none --read-only --cap-drop ALL \
    --security-opt no-new-privileges --user "$(id -u):$(id -g)" --tmpfs /tmp:exec \
    -e HOME=/tmp -e ROS_HOME=/tmp/ros -e PIXI_HOME=/tmp/pixi -e XDG_CACHE_HOME=/tmp/cache \
    -e PYTHONDONTWRITEBYTECODE=1 -e ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST -e ROS_DOMAIN_ID=152 \
    -e RMW_IMPLEMENTATION=rmw_fastrtps_cpp -e TARGET_OS -e TARGET_VERSION -e SCOPE \
    -e SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    -v /trial/project/.pixi/envs/default/ssl/cacert.pem:/etc/ssl/certs/ca-certificates.crt:ro \
    -v /trial/project:/trial/project:ro -v "$RUNNER_TEMP/pixi:/inputs/pixi:ro" \
    -v "$RUNNER_TEMP/archives:/archives:ro" -v "$PWD/qualification:/tests:ro" -v "$PWD/results:/results" \
    "${mounts[@]}" -w /trial/project "$IMAGE" /inputs/pixi run --no-config --as-is \
    bash /tests/userland/lyrical-amd64/run.sh "$phase" inside
