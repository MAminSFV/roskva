# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Experimental Linux launcher provider for metadata from local RCL clients."""
import ctypes
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import threading

from observer import secure_readers as policy
from observer.core import selections


LIBRARY = "libroskva_client_service.so"


def reader_grant(names, enclave, domain):
    """Prove exact allowed reads in the supported signed SROS2 file profile."""
    if not enclave and os.getenv("ROS_SECURITY_ENABLE", "false").lower() == "false":
        return names, 2**63 - 1
    if (os.getenv("ROS_SECURITY_ENABLE") != "true" or os.getenv("ROS_SECURITY_STRATEGY") != "Enforce"
            or not enclave or not policy._ROS_NAME.fullmatch(enclave)):
        raise ValueError("secure capture requires an explicit observer enclave and Enforce")
    store = Path(os.environ.get("ROS_SECURITY_KEYSTORE", "")).resolve(strict=True)
    root = store / "enclaves" / enclave.lstrip("/")
    fingerprint = policy._fingerprint(root)
    for ca in ("identity_ca.cert.pem", "permissions_ca.cert.pem"):
        if (root / ca).read_bytes() != (store / "public" / ca).read_bytes():
            raise ValueError("unexpected trust anchor")
    cert = root / "cert.pem"
    policy._openssl("verify", "-CAfile", root / "identity_ca.cert.pem", "-no-CApath", "-no-CAstore", cert)
    subject = policy._openssl("x509", "-in", cert, "-noout", "-subject", "-nameopt", "RFC2253")
    if subject.strip() != ("subject=CN=" + enclave).encode():
        raise ValueError("unexpected reader identity")
    permissions = policy._signed_xml(root, "permissions.p7s")
    governance = policy._signed_xml(root, "governance.p7s")
    now = datetime.now(timezone.utc)
    topics = {name: name + "/_service_event" for name in names}
    # Reuse the passive recognizer's domain, validity, subject and governance checks.
    policy.selected_denials(permissions, governance, enclave, domain, now, topics.values())
    grant = policy._single(policy._single(permissions, "permissions"), "grant")
    expiry = int(datetime.fromisoformat(grant.findtext("validity/not_after")).timestamp())
    for credential in (cert, root / "identity_ca.cert.pem", root / "permissions_ca.cert.pem"):
        end = policy._openssl("x509", "-in", credential, "-noout", "-enddate")
        expiry = min(expiry, int(ssl.cert_time_to_seconds(end.decode().strip().split("=", 1)[1])))
    allowed = []
    for name, topic in topics.items():
        for rule in list(grant)[2:-1]:
            patterns = policy._read_patterns(rule)
            if rule.tag == "deny_rule":
                if any(policy._matches_reader(p, topic) is not False for p in patterns):
                    break
            elif "rt" + topic in patterns:
                allowed.append(name)
                break
    if policy._fingerprint(root) != fingerprint or not allowed:
        raise ValueError("no verified client selections")
    return allowed, expiry


def preflight(args):
    names = selections(args.client_unix_service, "srv")
    if any(names.values()) or len(names) > 64:
        raise ValueError("expected up to 64 distinct absolute service names")
    domain = int(os.getenv("ROS_DOMAIN_ID", "0"))
    allowed, expiry = reader_grant(list(names), args.client_observer_enclave, domain)
    folder = Path(__file__).resolve().parents[2] / "launch"
    lib = folder / LIBRARY
    manifest = json.loads((folder.parent / "manifest.json").read_bytes())
    if hashlib.sha256(lib.read_bytes()).hexdigest() != manifest["sha256"]["launch/" + LIBRARY]:
        raise ValueError("provider digest mismatch")
    mapped = {Path(line.split(None, 5)[5].strip()) for line in Path("/proc/self/maps").read_text().splitlines()
              if len(line.split(None, 5)) == 6 and line.split(None, 5)[5].startswith("/")}
    abi = manifest["client_service_abi"]
    if set(abi) != {"librcl.so", "librmw_implementation.so"}:
        raise ValueError("missing RCL identity")
    for basename, expected in abi.items():
        paths = {p for p in mapped if p.name == basename}
        if len(paths) != 1 or hashlib.sha256(paths.pop().read_bytes()).hexdigest() != expected:
            raise ValueError("ROS library mismatch")
    return lib, domain, allowed, expiry


class ClientServiceCapture:
    def __init__(self, lib, sender, domain, names, expiry):
        self.lib = lib
        self.sender = sender
        self.names = {}
        self.epoch = secrets.randbits(63)
        self.stop_event = threading.Event()
        lib.roskva_client_select.argtypes = [ctypes.c_int, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_int64]
        lib.roskva_client_select.restype = ctypes.c_int
        lib.roskva_client_drops.restype = ctypes.c_uint64
        lib.roskva_client_stop.restype = None
        self.reader, self.writer = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            self.reader.settimeout(0.05)
            for name in names:
                index = lib.roskva_client_select(self.writer.fileno(), domain, name.encode(), expiry)
                if index < 0:
                    raise ValueError("native selection rejected")
                self.names[index] = name
            self.thread = threading.Thread(target=self.drain, name="roskva-client-events", daemon=True)
            self.thread.start()
        except BaseException:
            lib.roskva_client_stop()
            self.reader.close()
            self.writer.close()
            raise

    def drain(self):
        while True:
            try:
                packet = self.reader.recv(256)
            except TimeoutError:
                if self.stop_event.is_set():
                    return
                continue
            try:
                index, phase, gid, sequence, stamp = packet.decode("ascii").split()
                self.sender.emit({"type": "service", "service": self.names[int(index)], "phase": phase,
                                  "gid": gid, "sequence": int(sequence), "stamp_ns": int(stamp),
                                  "epoch": self.epoch, "clock": "unix"})
            except (UnicodeError, ValueError, KeyError):
                self.sender.emit({"type": "health", "reason": "producer_invalid_record", "count": 1})

    def close(self):
        self.lib.roskva_client_stop()
        self.stop_event.set()
        self.thread.join()
        dropped = self.lib.roskva_client_drops()
        if dropped:
            self.sender.emit({"type": "health", "reason": "producer_queue_full", "count": dropped})
        self.reader.close()
        self.writer.close()
