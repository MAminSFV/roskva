# Package ownership for v0.1.0-rc.2

M. Amin Safavi owns the original Roskva code and documentation and is the intended individual publisher. The current maintainer identity is `M. Amin Safavi <39574137+MAminSFV@users.noreply.github.com>`. This GitHub address protects the owner's private email. It cannot receive support requests. Choose a monitored contact before external support begins.

| Channel | Identity | What the owner must verify before publication |
|---|---|---|
| GitHub | [MAminSFV/roskva](https://github.com/MAminSFV/roskva) | Review release permissions, repository visibility, tag protection and the [applicable approval](releasing.md#release-policy). Check the maintainer identity for RCs and the independent reviewer identity for stable releases. |
| PyPI | [roskva](https://pypi.org/project/roskva/) | Confirm the publishing account, verified email, second factor and recovery access. Recheck the normalized name before the first upload. |
| crates.io | [roskva-agent](https://crates.io/crates/roskva-agent) | Verify the GitHub-linked account and email. Recheck name availability, including hyphen and underscore variants. Leave `publish = false` until a separate release approval. |
| Signed APT | `ros-lyrical-roskva-agent` | Record the production key fingerprint, rotation plan and independently trusted checksum. Keep the private key outside the checkout and test hosts. |
| ROS fixtures | `roskva_wheel_components` and native test components | Internal build inputs only. No ROS registry submission is planned. |

These are planned publication targets. Verify registry ownership at publication time. Manifest authorship and package-name lookup do not reserve names. Do not upload placeholders. After the first authorized publication, verify the owner list on each service and record the account identifiers and recovery procedure privately. Keep tokens and recovery codes out of the repository. All publication is manual and separate from installation tests.

## Candidate versions

[Cargo.toml](../Cargo.toml) is the source of truth. [Version conversion](../deployment/versions.py) accepts stable releases and numbered candidates starting at 1. The corresponding package identities for this candidate are below.

| Surface | Version |
|---|---|
| Cargo, native agent, CLI, manifests, qualification and provenance | `0.1.0-rc.2` |
| Git tag and GitHub prerelease | `v0.1.0-rc.2` |
| Python wheel and installed metadata | `0.1.0rc2` |
| Debian and signed APT suite `rc` | `0.1.0~rc.2-1` |

For later releases, update Cargo.toml and the matching root entry in Cargo.lock. [Refresh the notices](#reproduce-the-bundle) even if only the root package version changed. Run the local package checks before tagging. Each release needs fresh evidence from the approved revision. Keep the numeric ROS test fixture versions independent.

## License review

The project uses [Apache-2.0](../LICENSE) with [project attribution](../NOTICE). Preserve third-party notices and any upstream modification notices. The optional C++ overlay ships [its own modification summary](../adapters/rclcpp/NOTICE.rclcpp) and the upstream rclcpp license. External ROS installations and dashboard images are separate from the bundled Rust agent.

The [notice bundle](../THIRD_PARTY_NOTICES.txt) includes the Rust standard library and all dependencies in `Cargo.lock`, including other targets and build tools. Compare the actual shipped components with the release SBOM. Review any newly bundled components, source-file attributions and license choices before distribution. For Apple targets, review the [objc2 SDK caveat](../deployment/licenses/objc2.md) before offering binary packages.

### Reproduce the bundle

Use the pinned builder from [release-images.json](../deployment/release-images.json) and a populated Cargo cache. The following check runs offline once the builder and crate archives are present. Use `cargo fetch --locked` to populate a missing cache.

```bash
set -eu
builder=$(python3 -c 'import json; print(json.load(open("deployment/release-images.json"))["builder"])')
report=$(mktemp)
trap 'rm -f -- "$report"' EXIT
docker run --rm --network none "$builder" sh -ec \
  'cat "$(rustc --print sysroot)/share/doc/rust/COPYRIGHT-library.html"' > "$report"
python3 deployment/licenses/generate.py --rust-notices "$report" --check
```

When dependencies change, inspect the archive licenses, regenerate without `--check`, review the diff and run `just verify`. The [generator](../deployment/licenses/generate.py) checks each crate checksum, includes nested license files and groups identical texts. For a toolchain change, compare both architectures' reports before updating the reviewed digest. The fallback [objc2 terms](../deployment/licenses/objc2.md) include the upstream [license guidance](https://github.com/madsmtm/objc2/blob/d7d2fa23ceaa5e6096c923b081040e5d81b3b9df/LICENSE.md) and the MIT terms for crates missing a standalone copy.
