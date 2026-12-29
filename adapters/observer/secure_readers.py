# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Skip reader requests for proven denials in a verified file-backed SROS2 grant.

DDS still decides whether every requested reader may be created. This recognizer
only handles an unconditional leading deny or a provably unmatched allow-only
grant in the standard Lyrical Fast DDS profile. It never grants read access.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from xml.etree import ElementTree as ET


_ROS_NAME = re.compile(r"/(?:[A-Za-z_][A-Za-z_0-9]*/)*[A-Za-z_][A-Za-z_0-9]*")
_FILES = ("cert.pem", "identity_ca.cert.pem", "permissions_ca.cert.pem", "permissions.p7s", "governance.p7s")


def _fingerprint(root):
    # RMW gives PKCS#11 URIs priority. Do not infer their identity from an
    # adjacent PEM or silently ignore a separately configured revocation list.
    if any(root.glob("*.p11")) or (root / "crl.pem").exists():
        raise ValueError("unsupported identity source")
    files = []
    for name in _FILES:
        info = (root / name).stat()
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 1024 * 1024:
            raise ValueError("unsupported security artifact")
        files.append((info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns))
    return tuple(files)


@dataclass(frozen=True)
class EnclaveFiles:
    declared: str
    effective: str
    root: Path
    fingerprint: tuple


def before_participant(args):
    """Snapshot the public artifacts prior to RCL opening them at initialization."""
    if (sys.platform != "linux" or os.getenv("ROS_DISTRO") != "lyrical"
            or os.getenv("ROS_SECURITY_ENABLE") != "true" or os.getenv("ROS_SECURITY_STRATEGY") != "Enforce"):
        return None
    try:
        # RCL will validate these arguments. Accept only a single explicit
        # enclave or the default; confirm the local graph identity after init.
        names = [args[i + 1] for i, arg in enumerate(args) if arg in ("--enclave", "-e")]
        if len(names) > 1:
            return None
        declared = names[0] if names else "/"
        effective = os.getenv("ROS_SECURITY_ENCLAVE_OVERRIDE") or declared
        if any(n != "/" and not _ROS_NAME.fullmatch(n) for n in (declared, effective)):
            return None
        store = Path(os.environ["ROS_SECURITY_KEYSTORE"])
        root = store.resolve(strict=True) / "enclaves" / effective.lstrip("/")
        return EnclaveFiles(declared, effective, root, _fingerprint(root))
    except (IndexError, KeyError, OSError, ValueError, RuntimeError):
        return None


def _openssl(*args):
    # Use the system binary. Neither the transport token nor application
    # credentials are required to verify the public evidence.
    return subprocess.run(["/usr/bin/openssl", *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env={"LANG": "C"}, timeout=2, check=True).stdout


def _signed_xml(root, name):
    ca = root / "permissions_ca.cert.pem"
    # Fast DDS verifies S/MIME using its own permissions CA as the signer.
    document = _openssl("smime", "-verify", "-text", "-nointern", "-certfile", ca,
                        "-CAfile", ca, "-no-CApath", "-no-CAstore", "-in", root / name)
    source = document.decode("utf-8")
    if "<!" in source:
        raise ValueError("outside supported XML profile")
    return ET.fromstring(source)


def _single(parent, tag):
    elements = parent.findall(tag)
    if len(elements) != 1:
        raise ValueError("ambiguous or missing policy element")
    return elements[0]


def _same_domain(rule, domain):
    domains = _single(rule, "domains")
    return len(domains) == 1 and domains[0].tag == "id" and domains[0].text == str(domain)


def _matches_reader(pattern, ros_name):
    """True/False for the supported Linux DDS patterns, None if undecidable here."""
    if pattern == "ros_discovery_info" or pattern.startswith(("rq/", "rr/")):
        return False  # Ordinary ROS data readers have the literal DDS prefix rt/.
    if not pattern.startswith("rt/"):
        return None
    value = pattern[2:]
    if _ROS_NAME.fullmatch(value):
        return ros_name == value
    # Fast DDS uses fnmatch(FNM_NOESCAPE) on Linux. Only a single trailing
    # star after a literal ROS prefix has the exact startswith semantics here.
    if value.endswith("*") and re.fullmatch(r"/[A-Za-z_0-9/]+", value[:-1]):
        return ros_name.startswith(value[:-1])
    return None


def _read_patterns(rule):
    if any(item.tag not in {"domains", "publish", "subscribe"} for item in rule):
        raise ValueError("outside supported rule")
    subscribes = rule.findall("subscribe")
    if not subscribes:
        return []
    if len(subscribes) != 1 or [child.tag for child in subscribes[0]] != ["topics"]:
        raise ValueError("conditional read criteria")
    topics = subscribes[0][0]
    if not len(topics) or any(t.tag != "topic" or not t.text or len(t) for t in topics):
        raise ValueError("unrecognized topic expression")
    return [t.text for t in topics]


def selected_denials(permissions, governance, name, domain, now, requested):
    rule = _single(_single(governance, "domain_access_rules"), "domain_rule")
    topic_rule = _single(_single(rule, "topic_access_rules"), "topic_rule")
    if (not _same_domain(rule, domain) or _single(rule, "enable_join_access_control").text != "true"
            or _single(rule, "allow_unauthenticated_participants").text != "false"
            or _single(topic_rule, "topic_expression").text != "*"
            or _single(topic_rule, "enable_read_access_control").text != "true"):
        raise ValueError("outside supported governance")
    grant = _single(_single(permissions, "permissions"), "grant")
    if (grant.get("name") != name or _single(grant, "subject_name").text != "CN=" + name
            or _single(grant, "default").text != "DENY"):
        raise ValueError("outside supported grant")
    validity = _single(grant, "validity")
    start = datetime.fromisoformat(_single(validity, "not_before").text)
    end = datetime.fromisoformat(_single(validity, "not_after").text)
    if not start <= now < end:
        raise ValueError("inactive grant")
    tags = [entry.tag for entry in grant]
    rules = list(grant)[2:-1]
    if (tags[:2] != ["subject_name", "validity"] or tags[-1] != "default" or not rules
            or any(r.tag not in ("deny_rule", "allow_rule") for r in rules)):
        raise ValueError("outside supported rule order")
    first = rules[0]
    if not all(_same_domain(r, domain) for r in rules):
        raise ValueError("outside applicable domain")
    names = {n for n in requested if _ROS_NAME.fullmatch(n)}
    if first.tag == "deny_rule":
        patterns = _read_patterns(first)
        return frozenset(n for n in names if any(_matches_reader(p, n) is True for p in patterns))
    if any(r.tag != "allow_rule" for r in rules):
        raise ValueError("interleaved rules require DDS evaluation")
    patterns = [p for r in rules for p in _read_patterns(r)]
    # Default DENY proves absence only when every read criterion is disjoint.
    # Both a possible allow and an unrecognized pattern require normal DDS binding.
    return frozenset(n for n in names if all(_matches_reader(p, n) is False for p in patterns))


def reader_denials(node, rmw, files, requested):
    """Return proven exclusions and a bounded, name-free local diagnostic."""
    if files is None or rmw != "rmw_fastrtps_cpp":
        return frozenset(), "unavailable"
    try:
        own = node.get_name(), node.get_namespace()
        live = [enclave for name, ns, enclave in node.get_node_names_and_namespaces_with_enclaves()
                if (name, ns) == own]
        if live != [files.declared] or _fingerprint(files.root) != files.fingerprint:
            return frozenset(), "unavailable"
        cert = files.root / "cert.pem"
        _openssl("verify", "-CAfile", files.root / "identity_ca.cert.pem", "-no-CApath", "-no-CAstore", cert)
        subject = _openssl("x509", "-in", cert, "-noout", "-subject", "-nameopt", "RFC2253")
        if subject.strip() != ("subject=CN=" + files.effective).encode():
            return frozenset(), "unavailable"
        denied = selected_denials(_signed_xml(files.root, "permissions.p7s"), _signed_xml(files.root, "governance.p7s"),
                                  files.effective, node.context.get_domain_id(), datetime.now(timezone.utc), requested)
        if _fingerprint(files.root) != files.fingerprint:
            return frozenset(), "unavailable"
        return denied, "verified_reader_denials"
    except (OSError, RuntimeError, ValueError, TypeError, ET.ParseError, subprocess.SubprocessError):
        return frozenset(), "unavailable"
