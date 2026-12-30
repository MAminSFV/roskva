# Signed APT distribution

[The Roskva repository](https://maminsfv.github.io/roskva/apt/) serves `ros-lyrical-roskva-agent` for Ubuntu 26.04 on AMD64 and ARM64. The `rc` suite is for supervised evaluation. RC3 uses Debian version `0.1.0~rc.3-1`. The stable suite is reserved for future releases.

## Install on a CI runner

Use Bash, curl, CA certificates, GNU coreutils and APT 3.1 or later. Start with ROS 2 Lyrical or configure the [Ubuntu and ROS sources](https://docs.ros.org/en/lyrical/Installation/Ubuntu-Install-Debs.html) and refresh package lists for `ros-lyrical-rclpy` and `ros-lyrical-ros2launch`.

Save these values from a reviewed source revision in your CI configuration. Keep both checksums independent of the download host.

```bash
ROSKVA_APT_URL=https://maminsfv.github.io/roskva/apt
ROSKVA_APT_KEY_SHA256=fbb66c6ad1692d1bf0a19fd20055c323b500ca3a11664de99300b71ec8ea26b3
ROSKVA_INSTALLER_SHA256=a77373a8b779f43985c909d97309f3153c6982c263092ed95acca5db7b2e7823
```

Run the following in the same shell. Omit `sudo -n` on a root runner. If you already have [install.sh](install.sh) from the reviewed checkout, run it directly with the same arguments.

```bash
(
  set -eu
  work=$(mktemp -d)
  trap 'rm -rf -- "$work"' EXIT
  cd "$work"
  curl -q -fsS --proto '=https' -o install.sh "${ROSKVA_APT_URL:?}/install.sh" &&
    printf '%s  install.sh\n' "${ROSKVA_INSTALLER_SHA256:?}" | sha256sum --strict --check - &&
    sudo -n bash ./install.sh --repo "$ROSKVA_APT_URL" \
      --key-sha256 "${ROSKVA_APT_KEY_SHA256:?}" --version v0.1.0-rc.3
)
```

```bash
source /opt/ros/lyrical/setup.bash
roskva --version
roskva doctor --strict --launch
```

The installer accepts a tag, release version or full Debian version. It uses isolated indexes, a repository-specific `Signed-By` key and a package allowlist. It fails if the requested version is absent. Only dependencies use your normal system sources. Temporary keys and lists are removed, leaving the installed package available to later steps.

### Long-lived installations

Add `--persist` to follow the selected suite. The installer writes a scoped key in `/etc/apt/keyrings/`, a Deb822 source at `/etc/apt/sources.list.d/roskva.sources` and a priority 100 pin at `/etc/apt/preferences.d/roskva.pref`. Only the Roskva package is eligible from this repository. Run `sudo apt-get update` and `apt-cache policy ros-lyrical-roskva-agent` to inspect candidates. Moving to stable will require selecting a stable version explicitly.

Remove the package with `sudo apt-get remove ros-lyrical-roskva-agent`. To unsubscribe, remove the dedicated source, preference and its referenced key if unused elsewhere, then refresh APT.

## Renew and publish

The [read-only monitor](../../.github/workflows/apt-health.yml) runs daily at 07:37 UTC and on demand. It verifies the pinned key, both OpenPGP signatures and all four by-hash indexes. Check failed-run notifications. The 30-day metadata requires **manual renewal** even without a new package. The workflow fails when nine days remain, reports a critical alert at seven days and rejects expired metadata. Never disable expiry checks.

1. From a clean checkout with Python 3.11+, dpkg-deb, GnuPG, gpgv and just, [authenticate the release files](../../docs/releasing.md#github-releases-publication). Set `RELEASE_DIR` to their directory. Keep both architectures for every published version. Never replace the bytes of an existing version.
2. Keep the signing key on the maintainer machine. The primary fingerprint is `DA110633A0F8358953D9F9EE08C7114D19160F51`. Verify it independently before setting `APT_FINGERPRINT`. Use only disposable keys for private rehearsals.
3. For an initial snapshot, run `just package-apt "$RELEASE_DIR" "$APT_FINGERPRINT" "$SNAPSHOT"` with a fresh output path. For updates, pass each previously published package directory via `--packages` and the last two distinct, verified snapshot roots via `--previous` when available. This preserves cached by-hash requests across deployments.

```bash
python3 -B deployment/apt/repository.py --packages "$RELEASE_DIR" \
  --previous "$PREVIOUS" --fingerprint "$APT_FINGERPRINT" --output "$SNAPSHOT"
python3 -B deployment/apt/monitor.py --snapshot "$SNAPSHOT"
```

4. Compare the emitted key and installer pins with the reviewed values. Run `just smoke-apt "$SNAPSHOT" "$ROSKVA_APT_KEY_SHA256" 0.1.0~rc.3-1` against the same signed tree on both native Linux hosts. Exercise key rotation separately and distribute updated pins before changing the trusted key.
5. Publish only the verified snapshot under `apt/` on `gh-pages`, with a root `.nojekyll`. Commit the whole tree together. Never upload a source checkout, private key or rehearsal. After Pages deploys, run `python3 -B deployment/apt/monitor.py` and test the public installer on both architectures. Add a separate `--suite stable` check when stable packages ship.
