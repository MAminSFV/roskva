#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
# Run a reviewed copy as root. Supply the public key digest from a trusted channel.
set -euo pipefail

usage() {
    echo "Usage: install.sh --repo URL --key-sha256 HEX --version RELEASE_OR_DEBIAN_VERSION [--persist]" >&2
    exit 2
}

repo= key_sha= version= persist=false
while (($#)); do
    [[ "$1" == --persist || $# -ge 2 ]] || usage
    case "$1" in
        --repo) repo=${2:-}; shift 2 ;;
        --key-sha256) key_sha=${2:-}; shift 2 ;;
        --version) version=${2:-}; shift 2 ;;
        --persist) persist=true; shift ;;
        *) usage ;;
    esac
done
repo=${repo%/}
[[ "$repo" =~ ^https://[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._~/-]+)?$ ||
   "$repo" =~ ^file:///[A-Za-z0-9._/-]+$ ]] || usage
[[ "$key_sha" =~ ^[0-9a-f]{64}$ ]] || usage

# This installer must also work as a single downloaded file without Python.
number='(0|[1-9][0-9]*)'
base="$number\\.$number\\.$number"
release="^v?$base(-rc\\.[1-9][0-9]*)?$"
debian="^$base(~rc\\.[1-9][0-9]*)?-[1-9][0-9]*$"
if [[ "$version" =~ $release ]]; then
    version=${version#v}
    version="${version/-rc./~rc.}-1"
fi
[[ "$version" =~ $debian ]] || usage
suite=stable
if [[ "$version" == *'~rc.'* ]]; then suite=rc; fi
((EUID == 0)) || { echo "Run this installer as root" >&2; exit 1; }
# shellcheck source=/dev/null
source /etc/os-release
[[ "$ID" == ubuntu && "$VERSION_ID" == 26.04 ]] || { echo "Requires Ubuntu 26.04" >&2; exit 1; }
# Older APT versions silently ignore the source's package allowlist.
apt_version=$(dpkg-query -W -f='${Version}' apt)
dpkg --compare-versions "$apt_version" ge 3.1.0 || { echo "Requires APT 3.1.0 or newer" >&2; exit 1; }
arch=$(dpkg --print-architecture)
case "$arch" in amd64|arm64) ;; *) echo "Unsupported architecture: $arch" >&2; exit 1 ;; esac

package=ros-lyrical-roskva-agent
umask 022
work=$(mktemp -d /tmp/roskva.XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
chmod 755 "$work"
cd "$work"
key="$work/roskva.gpg"
curl -q --fail --silent --show-error --proto '=https,file' --max-time 60 \
    --output "$key" "$repo/roskva.gpg"
printf '%s  %s\n' "$key_sha" "$key" | sha256sum --check -

write_source() {
    printf 'Types: deb\nURIs: %s\nSuites: %s\nComponents: main\nArchitectures: %s\nInclude: %s\nSigned-By: %s\n' \
        "$repo" "$suite" "$arch" "$package" "$1"
}

# Isolated lists prevent a stale or unrelated source satisfying the requested version.
write_source "$key" > repo.sources
mkdir lists
install -d -o _apt -m 700 download
apt=(apt-get -o "Dir::Etc::sourcelist=$work/repo.sources" -o Dir::Etc::sourceparts=-
     -o "Dir::State::lists=$work/lists" -o Dir::Cache::pkgcache= -o Dir::Cache::srcpkgcache=)
"${apt[@]}" --error-on=any update
cd download
"${apt[@]}" download "$package:$arch=$version"
deb="${package}_${version}_${arch}.deb"
[[ "$(dpkg-deb -f "$deb" Package)" == "$package" &&
   "$(dpkg-deb -f "$deb" Version)" == "$version" &&
   "$(dpkg-deb -f "$deb" Architecture)" == "$arch" ]] || exit 1
# Only dependency resolution uses the runner's regular Ubuntu and ROS sources.
DEBIAN_FRONTEND=noninteractive apt-get install --no-remove --reinstall -y "./$deb"
[[ "$(dpkg-query -W -f='${Status} ${Version}' "$package")" == "install ok installed $version" ]]
if [[ "$persist" == true ]]; then
    installed_key="/etc/apt/keyrings/roskva-$key_sha.gpg"
    install -D -m 644 "$key" "$installed_key"
    # Limit priority before enabling updates. Other projects can share our HTTPS host.
    printf 'Package: %s\nPin: release o=Roskva,l=Roskva\nPin-Priority: 100\n' "$package" > "$work/roskva.pref"
    install -D -m 644 "$work/roskva.pref" /etc/apt/preferences.d/roskva.pref
    write_source "$installed_key" > "$work/permanent.sources"
    install -m 644 "$work/permanent.sources" /etc/apt/sources.list.d/roskva.sources
fi
echo "Installed $package $version ($arch)"
