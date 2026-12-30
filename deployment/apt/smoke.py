# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Native APT regression checks. Run through smoke.sh in a disposable container."""
from contextlib import contextmanager
from functools import partial
from hashlib import sha256
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
from threading import Thread


class Handler(SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self.server.downloads.append(self.path)
        super().do_GET()


@contextmanager
def serve(directory):
    # Trust this ephemeral TLS endpoint for this test process only.
    cert = "/tmp/server.crt"
    key = "/tmp/server.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                    "-keyout", key, "-out", cert], check=True, stderr=subprocess.PIPE)
    os.environ["CURL_CA_BUNDLE"] = cert
    os.environ["APT_CONFIG"] = "/tmp/test-apt.conf"
    Path(os.environ["APT_CONFIG"]).write_text(f'Acquire::https::CaInfo "{cert}";\n')
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=directory)) as server:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        server.downloads = []
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"https://localhost:{server.server_port}", server.downloads
        finally:
            server.shutdown()
            thread.join()


def run(*args):
    subprocess.run(args, check=True)


def tamper_origin(inrelease):
    """Keep the clearsigned document parseable while invalidating its signature."""
    before, marker, after = inrelease.partition(b"Origin: ")
    if not marker:
        raise ValueError("InRelease is missing its Origin field")
    return before + marker + b"BAD " + after


def check_policy(source, package, version):
    """Use fresh caches so APT must parse the source's package filter each time."""
    text = source.read_text()
    allowed = f"Include: {package}"
    if allowed not in text.splitlines():
        raise RuntimeError("missing package filter")

    def policy(path):
        return subprocess.check_output([
            "apt-cache", "-o", f"Dir::Etc::sourcelist={path}", "-o", "Dir::Etc::sourceparts=-",
            "-o", "Dir::Cache::pkgcache=", "-o", "Dir::Cache::srcpkgcache=", "policy", package,
        ], text=True)

    active = policy(source)
    if [version, "100"] not in [row.split() for row in active.splitlines()]:
        raise RuntimeError(f"unexpected APT preference: {active}")
    # Keep the signed index and change just the allowed package in a test-only copy.
    other = Path("/tmp/other.sources")
    other.write_text(text.replace(allowed, "Include: roskva-unrelated-test-package"))
    if version in policy(other):
        raise RuntimeError("APT accepted a package outside Include")
    print("PASS persistent APT priority 100 and package filter", flush=True)


def main(key_sha, version):
    if not Path("/.dockerenv").exists() or not Path("/snapshot").is_dir():
        raise SystemExit("Use just smoke-apt in a disposable test environment")
    os.environ["LC_ALL"] = "C"
    package = "ros-lyrical-roskva-agent"
    arch = subprocess.check_output(["dpkg", "--print-architecture"], text=True).strip()
    repo = Path("/tmp/repo")
    shutil.copytree("/snapshot", repo)
    if (repo / "install.sh").read_bytes() != Path("/checks/install.sh").read_bytes():
        raise RuntimeError("snapshot installer differs from reviewed checkout")
    channel = "rc" if "~rc." in version else "stable"
    suite = repo / "dists" / channel
    release, revision = version.rsplit("-", 1)
    release = release.replace("~rc.", "-rc.")
    missing = "999999.0.0-rc.1" if channel == "rc" else "999999.0.0"
    source = Path("/etc/apt/sources.list.d/roskva.sources")
    run("gpgv", "--keyring", repo / "roskva.gpg", suite / "Release.gpg", suite / "Release")
    index = suite / f"main/binary-{arch}/Packages.gz"
    hashed = index.parent / "by-hash/SHA256" / sha256(index.read_bytes()).hexdigest()
    if hashed.read_bytes() != index.read_bytes():
        raise RuntimeError("incorrect by-hash index")
    with serve(repo) as (url, downloads):
        command = ["bash", "/checks/install.sh", "--repo", url, "--key-sha256", key_sha, "--version", version]
        for label, args, corrupt, expected in [
            ("wrong key pin", command + ["--key-sha256", "0" * 64], None, "checksum did NOT match"),
            ("unavailable version", command + ["--version", missing], None, "was not found"),
            ("modified signature input", command, suite / "InRelease", "BADSIG"),
            ("modified by-hash index", command, hashed, "Hash Sum mismatch"),
            ("modified deb", command, repo / f"pool/main/{package}_{version}_{arch}.deb", "Hash Sum mismatch"),
        ]:
            if corrupt:
                original = corrupt.read_bytes()
                corrupt.write_bytes(tamper_origin(original) if corrupt.name == "InRelease"
                                    else bytes([original[0] ^ 1]) + original[1:])
            result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            if corrupt:
                corrupt.write_bytes(original)
            if result.returncode == 0 or expected not in result.stdout or source.exists() or shutil.which("roskva"):
                raise RuntimeError(f"unexpected result for {label}: {result.stdout}")
            print(f"PASS rejected {label} ({expected})", flush=True)

        downloads.clear()
        run(*command)
        if "/" + hashed.relative_to(repo).as_posix() not in downloads:
            raise RuntimeError("APT did not fetch the signed by-hash index")
        if (source.exists() or Path("/etc/apt/preferences.d/roskva.pref").exists()
                or list(Path("/etc/apt/keyrings").glob("roskva-*.gpg"))):
            raise RuntimeError("CI mode persisted repository configuration")
        run("roskva", "doctor", "--strict", "--launch")
        run("roskva", "preview", "--seconds", "1")
        # Also exercise conversion from a release tag for the default Debian revision.
        requested = "v" + release if revision == "1" else version
        run(*command[:-1], requested, "--persist")
        if f"Suites: {channel}" not in source.read_text().splitlines():
            raise RuntimeError("wrong persistent APT suite")
        opts = ["-o", f"Dir::Etc::sourcelist={source}", "-o", "Dir::Etc::sourceparts=-"]
        run("apt-get", *opts, "--error-on=any", "update")
        run("apt-get", "-y", "remove", package)
        check_policy(source, package, version)
        run("apt-get", *opts, "-y", "install", f"{package}={version}")
        if subprocess.check_output(["roskva", "--version"], text=True).strip() != release:
            raise RuntimeError("installed CLI differs from the requested release")
        run("apt-get", "-y", "remove", package)
        if shutil.which("roskva") or shutil.which("roskva-agent") or Path("/usr/lib/roskva").exists():
            raise RuntimeError("incomplete uninstall")
        print(f"PASS {arch} HTTPS install, strict ROS checks, reinstall, persistent APT and removal")


if __name__ == "__main__":
    main(*sys.argv[1:])
