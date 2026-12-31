#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Install one checksum-pinned CI tool in the runner's temporary directory.
set -euo pipefail
cd "${RUNNER_TEMP:?}"
mkdir -p ros2-tools
case "${1:-}" in
    actionlint)
        curl -fsSL --retry 3 https://github.com/rhysd/actionlint/releases/download/v1.7.12/actionlint_1.7.12_linux_amd64.tar.gz -o actionlint.tgz
        echo '8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8  actionlint.tgz' | sha256sum -c -
        tar -xzf actionlint.tgz -C ros2-tools actionlint
        ;;
    cargo-llvm-cov)
        curl -fsSL --retry 3 https://github.com/taiki-e/cargo-llvm-cov/releases/download/v0.9.4/cargo-llvm-cov-x86_64-unknown-linux-gnu.tar.gz -o coverage.tgz
        echo 'd01fe75620737e7319bedcee93cd3a44d312ed0c0702cff6d4ea3e1a1f98b482  coverage.tgz' | sha256sum -c -
        tar -xzf coverage.tgz -C ros2-tools cargo-llvm-cov
        ;;
    promtool)
        curl -fsSL --retry 3 https://github.com/prometheus/prometheus/releases/download/v3.5.0/prometheus-3.5.0.linux-amd64.tar.gz -o prometheus.tgz
        echo 'e811827af26d822afb09a4f28314f61b618b12cff5369835a67f674d8b46f39a  prometheus.tgz' | sha256sum -c -
        tar -xzf prometheus.tgz -C ros2-tools --strip-components=1 prometheus-3.5.0.linux-amd64/promtool
        ;;
    just)
        case "$(uname -m)" in
            aarch64) sha=748237128c4c40cbdabc65e841d05ceba13cc23a91eaba395495894c1d9764df ;;
            x86_64) sha=4a5cc2f53e6f0f8c59092a6cc38291eb729d46a7dd95d3ae582008881b84931d ;;
            *) exit 1 ;;
        esac
        curl -fsSL --retry 3 "https://github.com/casey/just/releases/download/1.58.0/just-1.58.0-$(uname -m)-unknown-linux-musl.tar.gz" -o just.tgz
        echo "$sha  just.tgz" | sha256sum -c -
        tar -xzf just.tgz -C ros2-tools just
        ;;
    cosign)
        curl -fsSL --retry 3 https://github.com/sigstore/cosign/releases/download/v3.1.6/cosign-linux-amd64 -o ros2-tools/cosign
        echo '318a99ade4156a0c4113aa983b46c0a0830fa7896a096c63121ee47b610a94c6  ros2-tools/cosign' | sha256sum -c -
        chmod +x ros2-tools/cosign
        ;;
    *) echo 'Expected actionlint, cargo-llvm-cov, just, promtool or cosign' >&2; exit 2 ;;
esac
echo "$PWD/ros2-tools" >> "${GITHUB_PATH:?}"
