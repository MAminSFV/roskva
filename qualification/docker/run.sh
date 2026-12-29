#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Start a fresh operator environment for each test with only its required inputs.
set -eu
phase=$1
inputs=$(realpath "${2:?input directory}")
results=$(realpath "${3:?results directory}")
archives=("$inputs"/roskva-linux-*.zip)
[[ ${#archives[@]} == 1 && -f ${archives[0]} ]]
mounts=(-v "${archives[0]}:/inputs/$(basename "${archives[0]}"):ro" -v "$results:/results")
case "$phase" in
    qualify|cpp) mounts+=(-v "$inputs/wheel.tar.gz:/inputs/wheel.tar.gz:ro" -v "$inputs/stock.sha256:/inputs/stock.sha256:ro");;
esac
case "$phase" in
    qualify) mounts+=(-v "$inputs/librclcpp.so:/maintainer/librclcpp.so:ro");;
    cpp) mounts+=(-v "$results/companion.zip:/inputs/companion.zip:ro");;
esac
# Pass the limit check into the container without mounting the checkout or
# depending on a particular version of the ZIP under test.
limits=$(<"$(dirname "$0")/../../deployment/ros_container_limits.sh")
docker run --rm --network host "${mounts[@]}" -e RMW_IMPLEMENTATION --entrypoint bash roskva-runtime \
    -ec "$limits"'
         unzip -q /inputs/roskva-linux-*.zip -d /opt/product
         exec bash /opt/product/verification/docker/operator.sh "$1"' -- "$phase"
