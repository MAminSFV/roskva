#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Instrument only portable tests. Acceptance always uses ordinary Release binaries.
set -euo pipefail
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
out=$PWD/results/coverage
mkdir -p "$out"

# Match LLVM tools to the C++ compiler independently of rustc's LLVM.
if [[ $(uname -s) == Darwin ]]; then
    SDKROOT=$(xcrun --show-sdk-path)
    export SDKROOT
    clang=$(xcrun -f clang++)
    profdata=$(xcrun -f llvm-profdata)
    cov=$(xcrun -f llvm-cov)
else
    clang=clang++-18
    profdata=llvm-profdata-18
    cov=llvm-cov-18
fi

cargo llvm-cov --locked --lcov --output-path "$work/rust.lcov"
# Protocol tests launch the actual binary built by cargo llvm-cov.
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$PWD/target}/llvm-cov-target"
test -x "$CARGO_TARGET_DIR/debug/roskva-agent"
export COVERAGE_FILE="$work/.coverage"
python=.venv-verify/bin/python
RECORDER_CLANG="$clang" RECORDER_COVERAGE_DIR="$work" LLVM_PROFILE_FILE="$work/agent-%p.profraw" \
    "$python" -B tests/run_python.py --coverage
"$python" -m coverage combine "$work"
"$python" -m coverage lcov -o "$work/python.lcov"

for driver in recorder_queue_edges recorder_admission; do
    binary="$work/$driver"
    "$clang" -std=c++17 -pthread -fprofile-instr-generate -fcoverage-mapping \
        "native/tests/$driver.cpp" -o "$binary" -ldl
    export LLVM_PROFILE_FILE="$binary.profraw"
    if [[ $driver == recorder_admission ]]; then
        python3 native/tests/recorder_admission.py "$binary"
    else
        "$binary"
    fi
done
unset LLVM_PROFILE_FILE
"$profdata" merge -sparse "$work"/recorder_*.profraw -o "$work/recorder.profdata"
"$cov" export -format=lcov -instr-profile="$work/recorder.profdata" "$work/recorder_lifecycle" \
    -object "$work/recorder_queue_edges" -object "$work/recorder_admission" \
    "$PWD/adapters/rclcpp/callback_recorder.cpp" > "$work/recorder.lcov"

# Validate every report before exposing the summary or replacing local output.
"$python" -B tests/coverage_summary.py "$work" | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"
cp "$work"/{rust,python,recorder}.lcov "$out/"
