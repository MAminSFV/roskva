# Build and release Roskva

Check the [current support decision](readiness.md) before choosing a build. Every promotion requires fresh evidence tied to the intended revision and exact artifacts.

## Developer commands

Use Bash, Git, just, Python 3.11 or later with venv, and Rust through rustup. The Rust toolchain is pinned in [rust-toolchain.toml](../rust-toolchain.toml). Run `just` to list recipes. Python tests use a local `.venv-verify` with [checksum-pinned wheels](../qualification/test-requirements.txt). The ROS CLI continues to use the interpreter from the activated ROS installation.

| Command | Result |
|---|---|
| `just docs` | Serve the offline guide at [127.0.0.1:8765](http://127.0.0.1:8765/). Use `python3 deployment/webdocs.py` to write a static preview to `dist/docs/index.html` |
| `just build` | Native release agent under `target/release/` |
| `just test` | Rust and Python suites, including the packaging and scorer regressions |
| `just lint` | Rust formatting and Clippy plus Python and Bash syntax checks |
| `just verify` | Tests and lint. Promotion simulations use Bash, jq, OpenSSL and sha256sum. They use disposable keys and stub GitHub and Cosign commands |
| `just coverage` | [Portable line coverage](../CONTRIBUTING.md#reproduce-the-automatic-checks) for the agent, Python adapters and CLI, and native recorder |
| `just smoke` | Build, relocate and exercise the operator ZIP, including restart and authenticated export |
| `just package` | Local operator ZIP in `dist/runtime/`, built from the current workspace |
| `just package-pypi` | Audited native Linux wheel under `dist/python/` |
| `just smoke-pypi WHEEL` | Offline wheel install, payload checks, ROS diagnostics and removal |
| `just package-cargo` | Rust agent source archive under `target/package/` |
| `just package-deb` | Matching operator ZIP and Debian package in `dist/runtime/` on native Ubuntu 26.04 AMD64 or ARM64 |
| `just package-apt PACKAGES FINGERPRINT OUTPUT` | [Sign a fresh APT snapshot](../deployment/apt/README.md) from checksummed native packages |
| `just smoke-apt REPO KEY_SHA256 VERSION` | Test the snapshot over loopback HTTPS in a disposable native ROS environment |
| `just work-kit` | Both native packages plus one portable handoff ZIP with the [first-session guide](../GETTING_STARTED.md) and checksums |
| `just qualify` | List available [qualification targets](../qualification/run.py). Use `just qualify timing --help` for Linux campaign options |
| `just qualification-kit` | Larger internal qualification ZIP in `dist/qualification/` with fixtures, deployment and source code |
| `just release` | Two clean container builds and the full checks below under `dist/release/<arch>/` |
| `just demo` | Separate Nav2 demonstration with simulated map and local telemetry stack |

For a local reproducibility check, keep the toolchain, inputs and `SOURCE_DATE_EPOCH` identical. Build in two separate directories with `just build`. On macOS the recipe enables reproducible linking and removes the build directory prefix from debug map entries. This keeps the Mach-O UUID and signature stable across checkout locations. Compare the complete ZIPs, including their manifests. The release workflow independently checks the Linux packages.

The operator ZIP, wheel and Debian package share one [runtime file list](../deployment/inventory.py). They contain the Rust agent, matching native profile library, Python CLI, observer, runtime profiles, scoped launch adapters, guide, local dashboard configuration, image pins, delivery check and the built-in Nav2 pilot. The external Nav2 packages, wheel example, Docker images, prototype client-service shim and native C++ provider are separate. The installed `roskva dashboard up` command pulls the pinned [stack](dashboard.md) on first use. Use the matching source revision for [additional examples](dashboard.md#nav2-demo). Follow the [C++ qualification procedure](../qualification/callbacks.md#c-dispatch) to build the companion. CI-generated runtime fingerprints and coverage evidence remain in the qualification workflow.

The [web guide builder](../deployment/webdocs.py) renders `GETTING_STARTED.md` into a self-contained `GETTING_STARTED.html` for the work kit, portable ZIP and Debian package. Use blank lines between paragraphs, second-level headings for pages, third-level headings for subsections, simple tables and fenced Bash or text blocks. The manual uses no external assets. Update the [template](../deployment/webdocs.html) when adding a navigation group or a custom icon.

## Python and Cargo packages

Use the wheel for the full operator experience and the crate for the standalone agent. Both derive their [package versions](package-ownership.md#candidate-versions) from [Cargo.toml](../Cargo.toml). For the candidate, the installed Python distribution reports `0.1.0rc4` while the CLI and runtime manifest report `0.1.0-rc.4`. The registry builds run locally and are independent of the GitHub release job.

### Python wheel

Build once per native Linux CPU. The [wheel hook](../deployment/python/hatch_build.py) stages the same operator inventory as the ZIP and Debian installer under `roskva/`. This keeps internal modules out of the top-level Python import path. The only console command is `roskva`.

Use Python 3.11 or newer with pip and venv. The build runs Cargo with the lockfile by default. For release work, use the approved agent and adjacent profile library built with the pinned Bookworm toolchain by setting `ROSKVA_AGENT_BINARY` to its absolute path. Verify its checksum against the release provenance first. The hook checks architecture and version. The [build script](../deployment/python/build.sh) requires manylinux 2.36 compatibility and refuses to patch the executable. Use only the audited wheels under `dist/python/`. Source distributions and editable installs are unsupported.

```sh
just package-pypi
source /opt/ros/lyrical/setup.bash
wheel="dist/python/roskva-$(python3 deployment/versions.py python)-py3-none-manylinux_2_36_$(uname -m).whl"
just smoke-pypi "$wheel"
```

For installation, choose a single verified wheel matching the machine. On Ubuntu 26.04 with Lyrical, rclpy and ros2launch installed, use the system interpreter so the ROS extensions match. The wheel includes the Rust agent.

```sh
source /opt/ros/lyrical/setup.bash
/usr/bin/python3 -m venv --system-site-packages .venv-operator
.venv-operator/bin/python -m pip install --no-index "$wheel"
.venv-operator/bin/roskva doctor
```

### Cargo crate

The `roskva` crate installs only `roskva-agent`. Cargo uses the package name for the archive and uninstall command. The Python operator command remains `roskva`.

From a clean checkout, inspect `cargo package --locked --list` for the [agent sources](../src/README.md), lockfile, notices, integration tests and protocol fixture. Rehearse the packaged source on both architectures.

```sh
(
  set -eu
  just package-cargo
  version=$(python3 -c 'from deployment.runtime import version; print(version())')
  crate="roskva-$version"
  work=$(mktemp -d)
  trap 'rm -rf -- "$work"' EXIT
  tar -xzf "${CARGO_TARGET_DIR:-target}/package/$crate.crate" -C "$work"
  cd "$work/$crate"
  cargo install --locked --path . --root "$work/install"
  "$work/install/bin/roskva-agent" --version
  cargo test --locked --release
  cargo uninstall --root "$work/install" roskva
)
```

### Manual registry review

Registry uploads are manual. Follow the [ownership and licensing checklist](package-ownership.md) before distribution. Confirm publisher access, review third-party redistribution and complete the same release approval as the native packages. Rebuild from the approved clean revision, verify both CPU installations and retain hashes. Check the two exact wheels with `python -m twine check --strict` before any separately authorized manual PyPI upload.

Cargo allows only crates.io. Run `cargo publish --dry-run --locked --registry crates-io` and record the crate hash and source commit for approval. Before uploading, verify that the crate was built from the same commit as the approved GitHub tag. If the commit changes, repeat the package checks and review.

## Local release rehearsal

Use a clean checkout and a native Linux AMD64 or ARM64 Docker engine. CI pins just 1.58.0 and Cosign 3.1.6 by checksum in [ci-tool.sh](../deployment/ci-tool.sh). Docker needs access to the pinned images and the Rust crate registry. The build uses the committed Rust lockfile. The demo and wider qualification environments can still use live apt repositories.

```sh
just verify
just release
cd dist/release/arm64  # use amd64 on an x86-64 runner
sha256sum --check SHA256SUMS
```

The release driver reads the exact Git commit and its timestamp. It exports the necessary paths twice with `git archive`, compiles in separate disposable Rust containers and assembles both packages inside the pinned Lyrical environment. It rejects modified or untracked working files and mismatched workflow revisions. The runtime ZIP, work kit and Debian package must match byte for byte across builds. Development packages mark their revision as `local-workspace`.

The driver checks Python and ROS launch compatibility, agent restart and recovery against the extracted ZIP. In a fresh offline ROS container, it verifies the architecture, installs the exact Debian package, compares the installed runtime with the extracted ZIP, checks authenticated OTLP export and exercises removal. An SPDX JSON inventory covers the shared runtime and Rust lockfile. The provenance record includes the revision, Rust toolchain, input image digests and agent checksum. The inventory and signatures are outside the byte-for-byte comparison. Only a completed run replaces the previous output for that architecture. Copy results elsewhere before the next run if retaining evidence.

Docker provides isolated build and test environments. The release contains native packages only. Operators need Docker Compose only if they choose to run the bundled local dashboard configuration.

Follow the [native release rehearsal](../qualification/README.md#native-release-rehearsal) for both CPUs. The manual release workflow runs this on the verified package sets even with publication disabled. It retains synthetic JSON under separate `rehearsal-amd64` and `rehearsal-arm64` artifacts for three days and checks both together against the checkout revision. The promotion job consumes only the verified packages and requires the rehearsal and the existing full acceptance jobs to pass. A rehearsal score grants no publication or timing approval.

## Release policy

Publication stays manual in [GitHub Actions](../.github/workflows/release.yml). The workflow reads the version from Cargo.toml. The selected tag must match it exactly. There is no dispatch option to change policy. A run with `publish` disabled builds an observer pilot and never promotes it.

| Cargo version | Evidence required for publication | Public scope |
|---|---|---|
| `X.Y.Z-rc.N` | Completed AI-assisted review of both package sets and explicit approval by the project maintainer | Evaluation and supervised testing. Hardware timing qualification is deferred. No production or timing guarantees. |
| `X.Y.Z` | Independently signed V5 receipt covering both representative deployments, including physical ARM64 | Timing claims limited to the reviewed workload and hosts. |

Both paths require the two native builds, independent rebuilds, full ROS acceptance, artifact and provenance checks and verified Cosign signatures. The same acceptance thresholds apply. Preflight checks the selected tag and dispatch inputs before the builds and acceptance matrix start. Promotion validates the evidence against the rebuilt packages before creating a draft.

## Observer pilot and qualification

GitHub [requires the workflow file on the default branch](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#onworkflow_dispatch) for manual dispatch. Select the intended commit and run the release workflow with `publish` disabled. The resulting test packages carry no callback or timing qualification. The artifacts expire after three days. This rehearsal uses hosted runners.

To exercise the complete matrix without signing or publishing, dispatch [Full ROS acceptance](../.github/workflows/verify.yml) on the candidate branch. It builds the release packages once per CPU, including the independent rebuild, then passes that run’s `verified-amd64` and `verified-arm64` archives to the tests. A publishing run supplies its own pair to the same checks.

Each job verifies the revision, architecture, checksums and provenance before extracting the agent. The qualification kits add test tools and record the original agent hash. The Lyrical jobs install the release Debian file and compare its executable with the ZIP. A standalone Docker or Ubuntu subset builds fresh packages with the same release driver.

For either release type, use a clean checkout of the exact intended revision. Set `INPUTS` to an absolute path outside the checkout. Extract each workflow artifact into its own `$INPUTS/verified-amd64/` or `$INPUTS/verified-arm64/` directory and keep the original files. Check both manifests and keep a private copy of the inputs.

```sh
for arch in amd64 arm64; do
  (cd "$INPUTS/verified-$arch" && sha256sum --strict --check SHA256SUMS) || exit 1
done
```

### Release candidate review

Use the [RC review tool](../deployment/rc_review.py) to generate a draft outside the checkout. It verifies the runtime identities and records the commit, version, agent and SHA-256 digests of each runtime ZIP, work kit and Debian package. It refuses to overwrite an existing review.

```sh
report="$INPUTS/rc-review.json"
python3 deployment/rc_review.py prepare --products "$INPUTS" --output "$report"
```

Ask the AI reviewer to examine this revision, the package sets, evidence and unresolved defects. The generated draft starts at `NO-GO`. It performs no AI call and grants no approval. Record concise, public findings with test references in all seven sections.

| Section | Review question |
|---|---|
| architecture | Do the implementation and runtime boundaries match the intended design? |
| security | Were dependency, licensing, secret exposure and distribution risks checked? |
| tests | Which regressions and architecture-specific installation checks passed or failed? |
| performance | What resource and timing evidence exists, and what remains unmeasured? |
| packaging | Do the versions, contents, checksums and rebuild results agree on both CPUs? |
| documentation | Are installation, rollback, support scope and known limitations accurate? |
| residual_risks | Which remaining risks are acceptable for supervised evaluation, and why? |

Record unresolved release blockers in `blockers`. The reviewer may recommend `GO` only after all blockers are resolved. Keep private hostnames, logs, credentials and raw measurements out of the report. Recreate it if the revision or packages change. The maintainer evaluates the substance of the review. Automation checks its structure and artifact identity.

```sh
python3 deployment/rc_review.py check --products "$INPUTS" --report "$report"
openssl base64 -A -in "$report"
```

For an approved RC, the maintainer (`MAminSFV`, GitHub account ID `39574137`) selects the matching tag, enables `publish`, supplies the Base64 output as `rc_review` and enters `approve <sha256>` in `rc_approval`. Replace the placeholder with the lowercase digest printed by `check`. Leave both timing inputs empty. Any edit changes the digest. Both the original dispatcher and the user initiating a rerun must be the maintainer. A fork or another user cannot approve this project's RC. The workflow uses [GitHub's actor variables](https://docs.github.com/en/actions/reference/workflows-and-actions/variables) and records the maintainer, review digest, version, commit and run ID in `rc-approval.json`.

### Stable timing qualification

On each representative **Ubuntu 26.04** host, extract that architecture's runtime ZIP into an empty directory. Run the [schema 4 V5 campaign](../qualification/timing.md#run-the-complete-linux-target-matrix) from the same tagged source. Use the extracted directory for `--product-root` and that exact runtime ZIP for `--reference-archive`. The broad qualification kit has a different digest. Freeze budgets and the deployment plan before measuring. Use Fast DDS, the packaged rclpy profile, three repetitions, an operator gateway and a designated physical ARM64 machine for the ARM64 trial.

Give the original campaign directories and both package sets to the independent reviewer over a private channel. From a clean checkout at the same commit, the reviewer checks hardware identity, gateway, timing limits, workload and frozen plan against the approved deployment. A physical-host declaration still requires operator evidence. Keep raw receipts, host information and gateway details private. Use paths outside the checkout for the input and output directories below.

```sh
just test-deps
.venv-verify/bin/python deployment/qualification.py replay \
  --products "$INPUTS" --amd64 "$AMD64_CAMPAIGN" --arm64 "$ARM64_CAMPAIGN" \
  --output "$REVIEW"
```

The [review tool](../deployment/qualification.py) replays the ordinary, off and enabled stages on each target using the checkout's scorer. Each result must match its retained score. The acquisition tool checks the measured files and profile inventory before and after the campaign. On each target the reviewer tool checks all nine callback launch logs for one matching provider fingerprint and the same process identity observed in OTLP. Both 39-trial campaigns must pass, and both runtime archives and measured members must match. Inspect `qualification.json`. It records the revision, version, scope, runtime identities, package hashes, and plan, manifest and stage report digests. The supported timing claim covers the 100 Hz rclpy wheel on those deployments only. C++ timing, other middleware, Ubuntu 24.04 and different robot workloads require separate evidence.

The reviewer signs the receipt with an independently managed OpenSSL-compatible signing key. Configure the corresponding PEM public key as the GitHub `release` environment variable `TIMING_REVIEW_KEY`. Restrict who can change this variable and the release workflow. Keep the reviewer's private key off CI. These commands also rehearse the signature check locally. Only share the two base64 values after checking that the receipt is suitable for publication.

```sh
openssl dgst -sha256 -sign "$REVIEW_PRIVATE_KEY" -out "$REVIEW/qualification.sig" "$REVIEW/qualification.json"
export TIMING_REVIEW_KEY="$(cat "$REVIEW_PUBLIC_KEY")"
export TIMING_RECEIPT="$(openssl base64 -A -in "$REVIEW/qualification.json")"
export TIMING_SIGNATURE="$(openssl base64 -A -in "$REVIEW/qualification.sig")"
python3 deployment/qualification.py verify --products "$INPUTS" --output "$REVIEW/verified"
```

## GitHub Releases publication

Before each public release, verify the [maintainer identity and notice bundle](package-ownership.md), confirm both runner types are available, and restrict access to version tags, release workflow changes and the GitHub `release` environment. Stable promotion also requires the independent reviewer public key. Keep that gate locked until a reviewer provides the key.

For an explicitly authorized publication, select the existing tag matching the Cargo version, such as `v0.1.0-rc.4`. Use the [RC review inputs](#release-candidate-review) for candidates. For stable releases enable `publish`, supply `TIMING_RECEIPT` as `timing_receipt` and `TIMING_SIGNATURE` as `timing_signature`, and leave both RC inputs empty. All evidence inputs are public. The same run must pass both native builds and [full ROS acceptance](../.github/workflows/verify.yml) at the tag commit. This includes the [six Docker combinations](../.github/workflows/docker-dropin.yml), portable, live ROS, Grafana and AMD64 userland checks.

Candidate drafts and releases are marked as prereleases and excluded from Latest. Stable tags keep the ordinary GitHub release behavior. The Debian asset uses the Debian version. ZIPs, provenance and review records use the Cargo version.

Promotion verifies checksums, the tag's commit, package versions, architectures and independent rebuild status before creating a draft. It signs the combined release checksums using GitHub OIDC and Cosign, verifies the signature, uploads the assets and publishes the draft. Inspect any draft left by an interrupted promotion before retrying. Promotion does not overwrite an existing release.

The release includes per-architecture runtime ZIPs, work kits, Debian packages, provenance, runtime SPDX inventories, `SHA256SUMS` and its signature bundle. The signed checksums also cover `rc-review.json` and `rc-approval.json` for candidates or `qualification.json` and `qualification.sig` for stable releases. Download all release assets into one folder. With Cosign 3 and the expected repository and version, verify them before installation.

```bash
repo=MAminSFV/roskva
tag=v0.1.0-rc.4
identity="https://github.com/$repo/.github/workflows/release.yml@refs/tags/$tag"
issuer=https://token.actions.githubusercontent.com
(
  set -e
  cosign verify-blob --certificate-identity "$identity" --certificate-oidc-issuer "$issuer" \
    --bundle SHA256SUMS.sigstore.json SHA256SUMS
  # GitHub substitutes a dot for the Debian version separator on RC uploads.
  for file in ros-lyrical-roskva-agent_*.rc.*.deb; do
    if [ -f "$file" ]; then mv -n "$file" "${file/.rc./~rc.}"; fi
  done
  sha256sum --strict --check SHA256SUMS
)
```

Artifact integrity and installation checks cover a specific build. Use the [qualification plan](../qualification/README.md) to assess the target robot against its own runtime and workload.
