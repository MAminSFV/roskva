# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
set shell := ["bash", "-euo", "pipefail", "-c"]

default:
    @just --list

# Compile the native agent with the committed dependency lock.
build:
    # Keep Mach-O UUIDs stable across build directories without removing them.
    if [[ "$(uname -s)" == Darwin && "${CARGO_BUILD_TARGET:-native-apple-darwin}" == *-apple-darwin ]]; then \
        cargo rustc --bin roskva-agent --release --locked -- -C link-arg=-Wl,-reproducible,-oso_prefix,.; \
        cargo rustc --lib --release --locked -- -C link-arg=-Wl,-reproducible,-oso_prefix,.; \
    else \
        cargo build --release --locked; \
    fi

# Keep the test decoder isolated from the active ROS interpreter.
test-deps:
    test -x .venv-verify/bin/python || python3 -m venv .venv-verify
    .venv-verify/bin/python -m pip install --disable-pip-version-check --only-binary=:all: --require-hashes -r qualification/test-requirements.txt -r deployment/python/requirements.txt

# Run the portable Rust and Python suites.
test: test-deps
    cargo test --locked
    cargo test --locked --example rehearsal
    .venv-verify/bin/python -c 'from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest'
    .venv-verify/bin/python -B tests/run_python.py

# Rebuild the provisioned dashboard from its Rust source.
dashboard-json:
    cargo run --locked --example grafana -- --write

# Check Rust, Python and shell sources without requiring ROS.
lint:
    cargo fmt --check
    cargo run --locked --example grafana -- --check
    cargo clippy --locked --all-targets -- -D warnings
    python3 -B tests/lint_sources.py

verify: test lint

# Measure the portable suites and native recorder on a PR.
coverage: test-deps
    .venv-verify/bin/python -m pip install --disable-pip-version-check --only-binary=:all: --require-hashes -r tests/coverage-requirements.txt
    bash tests/coverage.sh

# Install the runtime archive outside the checkout and verify real telemetry.
smoke: build
    bash tests/smoke.sh

# Small native operator archive for local development.
package: build
    python3 deployment/runtime.py --output dist/runtime

# Package the Rust agent only. Cargo also builds the unpacked crate.
package-cargo:
    cargo package --locked

# Build the native operator wheel on Linux, with audited glibc compatibility.
package-pypi:
    test -x .venv-packaging/bin/python || python3 -m venv .venv-packaging
    .venv-packaging/bin/python -m pip install --only-binary=:all: --require-hashes -r deployment/python/requirements.txt
    PATH="$PWD/.venv-packaging/bin:$PATH" bash deployment/python/build.sh

# Install one wheel in a disposable venv using the active ROS interpreter.
[positional-arguments]
smoke-pypi wheel:
    bash deployment/python/smoke.sh "$1"

# Local Ubuntu 26.04 packages and matching ZIP.
package-deb: build
    python3 deployment/runtime.py --deb --output dist/runtime

# Sign a static APT snapshot from reviewed .debs and SHA256SUMS. Never publish.
[positional-arguments]
package-apt packages fingerprint output:
    python3 -B deployment/apt/repository.py --packages "$1" --fingerprint "$2" --output "$3"

# Exercise signed APT via loopback HTTPS inside an isolated native ROS container.
[positional-arguments]
smoke-apt repo key_sha256 version:
    bash deployment/apt/smoke.sh "$1" "$2" "$3"

# Native Linux handoff with both installers, the guide and an optional dashboard.
work-kit: build
    python3 deployment/runtime.py --kit --output dist/runtime

# List qualification targets, or invoke one explicitly with its arguments.
[positional-arguments]
qualify *args:
    python3 -B qualification/run.py "$@"

# Existing broad fixture archive for the ROS qualification harness.
qualification-kit: build
    python3 verification/package.py --output dist/qualification

# Two clean builds, installation checks, runtime SBOM and SHA-256. Never pushes.
release:
    python3 deployment/release.py

# Build an isolated ROS 2 Lyrical witness with the stock Nav2 dependencies.
rehearsal-image:
    docker build --target rehearsal -t roskva-m5 qualification/docker

# Exercise and score one native Linux package set. Output must be a new directory.
[positional-arguments]
rehearse packages output revision:
    python3 -B qualification/run.py rehearsal "$1" "$2" --revision "$3"
    cargo run --locked --example rehearsal -- --cpu "$(python3 -B -c 'from deployment.runtime import architecture; print(architecture())')" "$3" "$2" > "$2/score.json"

# Compare both native reports against one exact revision.
[positional-arguments]
score-rehearsal revision amd64 arm64:
    cargo run --locked --example rehearsal -- "$1" "$2" "$3"

demo:
    ./examples/nav2/demo.sh

# Read the operator guide in a browser, without a ROS environment.
docs:
    ./roskva docs
