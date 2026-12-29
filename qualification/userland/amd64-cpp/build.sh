#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail
runtime=/trial/project/.pixi/envs/default
sdk=/trial/compiler/.pixi/envs/default
work=/trial/work
export CC="$sdk/bin/x86_64-conda-linux-gnu-cc" CXX="$sdk/bin/x86_64-conda-linux-gnu-c++"
export CFLAGS="-march=x86-64 -fPIC -O2 -isystem $runtime/include" CXXFLAGS="-march=x86-64 -fPIC -O2 -isystem $runtime/include"
export LDFLAGS="-L$runtime/lib -Wl,-rpath-link,$runtime/lib"
common=(-G Ninja "-DCMAKE_MAKE_PROGRAM=$sdk/bin/ninja" -DCMAKE_BUILD_TYPE=Release
    -DBUILD_SHARED_LIBS=ON -DBUILD_TESTING=OFF "-DCMAKE_PREFIX_PATH=$runtime;$sdk"
    "-DPython3_EXECUTABLE=$runtime/bin/python" '-DCMAKE_INSTALL_RPATH=$ORIGIN')
/usr/bin/cmake -S "$GITHUB_WORKSPACE/native/wheel_components" -B "$work/wheel-build" \
    "${common[@]}" "-DCMAKE_INSTALL_PREFIX=$work/wheel"
/usr/bin/cmake --build "$work/wheel-build" --parallel 2
/usr/bin/cmake --install "$work/wheel-build"
stock="$runtime/lib/librclcpp.so"
python "$GITHUB_WORKSPACE/verification/userland/amd64-cpp/export_map.py" "$stock" "$work/stock.exports" \
    --sha256 "$(sha256sum "$stock" | cut -d' ' -f1)"
/usr/bin/cmake -S /trial/source/rclcpp -B "$work/private-build" "${common[@]}" \
    "-DCMAKE_SHARED_LINKER_FLAGS=-Wl,--version-script=$work/stock.exports" "-DCMAKE_INSTALL_PREFIX=$work/private"
/usr/bin/cmake --build "$work/private-build" --parallel 2
/usr/bin/cmake --install "$work/private-build"
python "$GITHUB_WORKSPACE/verification/userland/amd64-cpp/abi.py" /trial private "$GITHUB_WORKSPACE/results/abi"
