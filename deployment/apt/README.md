# Signed APT distribution

The repository serves `ros-lyrical-roskva-agent` for Ubuntu 26.04 on AMD64 and ARM64. It contains Debian packages and static APT metadata. The build and test commands never upload files. No public URL is assumed.

## Install on a CI runner

Use Bash, curl, CA certificates and APT. Start with a Lyrical runner or configure the Ubuntu and ROS repositories and refresh their package lists so APT can resolve `ros-lyrical-rclpy` and `ros-lyrical-ros2launch`. Use a reviewed copy of [install.sh](install.sh) from a pinned checkout. Set `ROSKVA_APT_URL` to the approved HTTPS repository root and pin `ROSKVA_APT_KEY_SHA256` independently in your pipeline configuration.

```bash
set -eo pipefail
sudo -n bash deployment/apt/install.sh \
  --repo "${ROSKVA_APT_URL:?}" \
  --key-sha256 "${ROSKVA_APT_KEY_SHA256:?}" \
  --version v0.1.0-rc.3
source /opt/ros/lyrical/setup.bash
roskva --version
roskva doctor
```

Omit `sudo -n` for a root runner. Pass a release version, Git tag or full Debian version. Both `0.1.0-rc.3` and `v0.1.0-rc.3` select `0.1.0~rc.3-1` from suite `rc`. Stable `0.1.0` selects `0.1.0-1` from suite `stable`. Supply the complete Debian version to select another packaging revision. Debian orders RCs before the corresponding final release. A host with a newer final version should use a fresh environment for the RC trial. A missing version fails. APT downloads the exact package using isolated indexes and a [repository-specific Signed-By key](https://manpages.debian.org/trixie/apt/sources.list.5.en.html). Only dependency resolution uses the regular system sources. The script removes temporary lists and keys on exit. The installed package remains available to subsequent steps.

For a standalone script download, pin both checksums through a trusted channel. A checksum downloaded from the same location as the script does not establish trust. Verify the script before running it with privileges.

```bash
(
  set -eu
  work=$(mktemp -d)
  trap 'rm -rf -- "$work"' EXIT
  cd "$work"
  curl -q -fsS --proto '=https' -o install.sh "${ROSKVA_APT_URL:?}/install.sh" &&
    printf '%s  install.sh\n' "${ROSKVA_INSTALLER_SHA256:?}" | sha256sum --strict --check - &&
    sudo -n bash ./install.sh --repo "$ROSKVA_APT_URL" \
      --key-sha256 "${ROSKVA_APT_KEY_SHA256:?}" --version 0.1.0~rc.3-1
)
```

### Long-lived installations

Add `--persist` to install the scoped key under `/etc/apt/keyrings/` and write `/etc/apt/sources.list.d/roskva.sources` after a successful installation. Subsequent `sudo apt-get update` and `sudo apt-get install ros-lyrical-roskva-agent` use the configured repository. Persistent clients follow updates in the chosen suite. To move from the RC suite to stable, rerun the installer with the stable version and `--persist` once that version is available. Remove the package with `sudo apt-get remove ros-lyrical-roskva-agent`. To unsubscribe, remove the dedicated source file and its referenced key if no other source uses it, then refresh APT.

## Build a snapshot manually

Use Linux with Python 3.11+, dpkg-deb, GnuPG, gpgv and just. From a clean release checkout, [verify the signed release checksums](../../docs/releasing.md#github-releases-publication) before staging. Use the downloaded release directory containing both native installers and `SHA256SUMS`. The builder checks each file against that manifest. Authenticating the manifest is a separate prerequisite for production.

Use the full primary fingerprint of a dedicated operator-managed signing key. Keep private material outside the checkout. With `APT_FINGERPRINT` and `RELEASE_DIR` set, choose a new output directory.

```bash
snapshot="dist/apt-$(date -u +%Y%m%dT%H%M%SZ)"
just package-apt "$RELEASE_DIR" "$APT_FINGERPRINT" "$snapshot"
```

To retain earlier pinned versions, run `python3 deployment/apt/repository.py` with repeated `--packages DIR` arguments, `--fingerprint` and `--output`. Supply complete matching architecture pairs. Do not reuse a package version for different bytes.

The builder keeps stable and RC indexes separate, even in a mixed snapshot. Each input version needs both architectures. Include earlier stable inputs when updating an existing repository so its stable clients keep their suite. The standalone installer ships alongside `LICENSE` and `NOTICE` at the snapshot root. The builder emits `pool/main/` and, for each populated suite, both package indexes, a SHA-256 Release manifest, inline and detached OpenPGP signatures, `roskva.gpg`, `install.sh` and `.nojekyll`. It verifies both signatures before exposing the output. Retain the printed SHA-256 pins for the public key and installer. The metadata expires after 30 days. Refresh and re-sign before expiry even if packages are unchanged. Rotate keys by distributing an independently verified new pin and updating persistent clients before retiring the previous snapshot.

## Rehearse and publish

Use a disposable signing key for rehearsals. Keep the snapshot private. On each native Docker host with the pinned ROS base cached, use the identical snapshot and full Debian version.

```bash
just smoke-apt "$snapshot" "$ROSKVA_APT_KEY_SHA256" 0.1.0~rc.3-1
```

The smoke test serves HTTPS on loopback inside a network-isolated container. It checks both signatures, failure paths, ROS diagnostics, temporary and persistent setup, package-name installation and removal. It requires the installer in the snapshot to match the checkout. The production URL and dependency downloads on a minimal host need separate checks.

Publication is manual and subject to the [release gates](../../docs/releasing.md). Once authorized, deploy only the approved snapshot contents to a static HTTPS root, such as a dedicated GitHub Pages site. Publish the complete tree together and preserve older versions needed by pinned clients. Never deploy the source checkout, private key directory or rehearsal files. Verify the live endpoint from a clean runner after publication.
