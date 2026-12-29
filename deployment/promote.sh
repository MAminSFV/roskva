#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Only invoked in the gated release environment after both native builds pass.
set -euo pipefail
versions="$(dirname "$0")/versions.py"
version=$(python3 "$versions" cargo)
deb_version=$(python3 "$versions" debian)
tag="v$version"
# A draft and its final publication must agree on prerelease status.
flags=(--prerelease=false)
evidence=assets/qualification.json
review=qualification.py
notes="Timing covers only the 100 Hz rclpy wheel on the recorded Ubuntu 26.04 Fast DDS deployments (AMD64 and ARM64). See qualification.json."
if [[ "$version" == *-rc.* ]]; then
    flags=(--prerelease --latest=false)
    evidence=assets/rc-review.json
    review=rc_review.py
    notes="Release candidate for evaluation and supervised testing. Physical hardware timing qualification is deferred. No production or timing guarantees. See rc-review.json and rc-approval.json."
elif [[ -n "${RC_REVIEW:-}" || -n "${RC_APPROVAL:-}" ]]; then
    echo "Stable releases reject RC approval inputs" >&2
    exit 1
fi
if [[ "${GITHUB_ACTIONS:-}" != true || "${GITHUB_REF:-}" != "refs/tags/$tag" ]]; then
    echo "Promotion requires GitHub Actions on the exact tag $tag" >&2
    exit 1
fi
[[ "${DOCKER_ACCEPTANCE:-}" == success ]] || { echo "Docker acceptance must pass for this tag" >&2; exit 1; }
checkout=$(git rev-parse HEAD)
tag_commit=$(gh api "repos/$GITHUB_REPOSITORY/commits/$tag" --jq .sha)
if [[ "$checkout" != "${GITHUB_SHA:?}" || "$tag_commit" != "$GITHUB_SHA" ]]; then
    echo "Checkout or tag differs from the selected revision" >&2
    exit 1
fi
mkdir assets
python3 "$(dirname "$0")/$review" verify --products inputs --output assets
for arch in amd64 arm64; do
    dir="inputs/verified-$arch"
    prefix="roskva-$version-linux-$arch"
    record="$dir/$prefix-provenance.json"
    (cd "$dir" && sha256sum --strict --check SHA256SUMS)
    jq -e --arg sha "$GITHUB_SHA" --arg arch "$arch" --arg version "$version" \
        --slurpfile reviewed "$evidence" \
        '.revision == $sha and .version == $version and .arch == $arch and .independent_rebuild == true
         and .agent_sha256 == $reviewed[0].targets[$arch].agent_sha256' \
        "$record" >/dev/null
    for file in "ros-lyrical-roskva-agent_${deb_version}_$arch.deb" "roskva-runtime-$version-linux-$arch.zip" \
                "roskva-work-kit-$version-linux-$arch.zip" \
                "$prefix"-{runtime.spdx.json,provenance.json}; do
        grep -Fqx "$(cd "$dir" && sha256sum "$file")" "$dir/SHA256SUMS"
        cp "$dir/$file" assets/
    done
done

# Reserve the release as a draft until the signed checksums verify.
gh release create "$tag" --verify-tag --draft "${flags[@]}" --title "Roskva $tag" --generate-notes \
    --notes "$notes Full ROS acceptance: https://github.com/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID"
identity=(--certificate-identity "https://github.com/$GITHUB_WORKFLOW_REF"
          --certificate-oidc-issuer https://token.actions.githubusercontent.com)
(
    cd assets
    sha256sum ./* > SHA256SUMS
    cosign sign-blob --yes --bundle SHA256SUMS.sigstore.json SHA256SUMS
    cosign verify-blob "${identity[@]}" --bundle SHA256SUMS.sigstore.json SHA256SUMS
)
gh release upload "$tag" assets/*
gh release edit "$tag" --draft=false "${flags[@]}"
