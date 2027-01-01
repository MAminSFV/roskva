# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Own one Rust profile session in the single-threaded ROS observer."""
import ctypes as c
import json
import sys

from roskva_cli.environment import AGENT
from roskva_cli.profiles import ProfileError, SnapshotTooLarge, encode_snapshot


def library_path():
    filename = {"darwin": "libroskva_profile.dylib", "win32": "roskva_profile.dll"}.get(
        sys.platform, "libroskva_profile.so")
    return AGENT.with_name(filename)


def _library():
    # PyDLL retains the GIL while native code owns the handle or a reply buffer.
    lib = c.PyDLL(str(library_path()))
    signatures = {
        "abi": (c.c_uint32,),
        "new": (c.c_void_p, c.c_char_p, c.c_size_t, c.c_uint64),
        "drop": (None, c.c_void_p),
        "logs": (c.c_uint32, c.c_void_p),
        "log": (c.c_int32, c.c_void_p, c.c_char_p, c.c_size_t, c.c_uint32),
        "update": (c.c_char_p, c.c_void_p, c.c_char_p, c.c_size_t),
    }
    for name, (result, *args) in signatures.items():
        fn = getattr(lib, "roskva_profile_" + name)
        fn.restype, fn.argtypes = result, args
    if lib.roskva_profile_abi() != 2:
        raise ProfileError("Incompatible Rust profile ABI. Install a matching operator package.")
    return lib


class ProfileSession:
    """Scoped handle. Never pass log bodies, source locations or topic payloads to Rust policy."""
    def __init__(self, yaml, interval=3.0):
        try:
            self.lib = _library()
        except (OSError, AttributeError) as exc:
            raise ProfileError("Rust profile library unavailable. Run just build or reinstall Roskva.") from exc
        self.interval_ns = round(interval * 1_000_000_000)
        self.handle = self.lib.roskva_profile_new(yaml, len(yaml), self.interval_ns)
        if not self.handle:
            raise ProfileError("Cannot initialize live profile. Check config validate and package versions.")
        self.min_severity = self.lib.roskva_profile_logs(self.handle)
        self.logs = bool(self.min_severity)
        self.counts = {}

    def close(self):
        handle, self.handle = self.handle, None
        self.lib.roskva_profile_drop(handle)

    def update(self, graph):
        try:
            data = encode_snapshot(graph)
        except SnapshotTooLarge:
            data = b"null"
        reply = self.lib.roskva_profile_update(self.handle, data, len(data))
        if not reply:
            raise ProfileError("Rust profile evaluation failed. Stopping collection.")
        return json.loads(reply)

    def poll_record(self, presence, available, logs_enabled):
        """Forward the native snapshot as one indivisible transport frame."""
        return {"type": "profile_poll", **presence, "interval_ns": self.interval_ns,
                "graph_available": available, "logs_enabled": logs_enabled,
                "log_min_severity": self.min_severity if logs_enabled else 0}

    def allows(self, msg):
        # Fail closed on malformed metadata, including values that would wrap in ctypes.
        code = 2
        if isinstance(msg.name, str) and len(msg.name) <= 1024 and type(msg.level) is int and 0 <= msg.level <= 255:
            try:
                name = msg.name.encode("utf-8")
                code = self.lib.roskva_profile_log(self.handle, name, len(name), msg.level)
            except UnicodeError:
                pass
        if code not in (0, 1, 2):
            raise ProfileError("Rust log policy failed. Stopping collection.")
        self._count("profile_log_accepted" if code == 1 else "profile_log_filtered")
        if code == 2:
            self._count("profile_log_unclassified")
        return code == 1

    def _count(self, reason):
        self.counts[reason] = self.counts.get(reason, 0) + 1

    def flush(self, sender):
        for reason, count in self.counts.items():
            sender.emit({"type": "health", "reason": reason, "count": count})
        self.counts.clear()
