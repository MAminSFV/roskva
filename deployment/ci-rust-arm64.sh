#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# ARM64 images can have a partial toolchain or no Cargo proxy. Start both homes fresh.
set -euo pipefail
root=$(mktemp -d "${RUNNER_TEMP:?}/roskva-rust.XXXXXXXX")
export RUSTUP_HOME="$root/rustup" CARGO_HOME="$root/cargo"
curl -fsSL --retry 3 https://static.rust-lang.org/rustup/archive/1.29.4/aarch64-unknown-linux-gnu/rustup-init -o "$root/rustup-init"
echo "62688ed6e38d7331725d3d7d6029811188350be85d74f07f6edf22929a8a9125  $root/rustup-init" | sha256sum --check -
chmod 700 "$root/rustup-init"
# Resolve rust-toolchain.toml now, before the runner starts another shell.
RUSTUP_INIT_SKIP_PATH_CHECK=yes "$root/rustup-init" -y --no-modify-path --default-toolchain none
"$CARGO_HOME/bin/rustup" toolchain install --no-self-update
sysroot=$("$CARGO_HOME/bin/rustc" --print sysroot)
[[ "$sysroot" == "$RUSTUP_HOME"/toolchains/* ]]
for tool in cargo rustc cargo-clippy cargo-fmt; do
    test -x "$sysroot/bin/$tool"
done
# Use the actual tools, including Cargo subcommands, without a second rustup resolution.
printf 'RUSTUP_HOME=%s\nCARGO_HOME=%s\nRUSTUP_AUTO_INSTALL=0\n' "$RUSTUP_HOME" "$root/cache" >> "${GITHUB_ENV:?}"
echo "$sysroot/bin" >> "${GITHUB_PATH:?}"
