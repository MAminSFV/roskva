# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Convert ROS-side observations into payload-free agent records."""

from dataclasses import dataclass
import re
import time


_NAME = re.compile(r"/(?:[A-Za-z_][A-Za-z_0-9]*/)*[A-Za-z_][A-Za-z_0-9]*")


def graph_snapshot(node, selected_topics=(), remaps=None):
    """Count other participants and resolve writer types only for selected topics."""
    counts, writers, _ = _graph(node, selected_topics, remaps)
    return counts, writers


def graph_inventory(node, remaps=None):
    """Collect names and writer types locally, never in the exported graph record."""
    counts, writers, entries = _graph(node, None, remaps)
    names = [f"{ns.rstrip('/')}/{name}" for name, ns in entries]
    return counts, {"nodes": names, "topics": writers}


def _graph(node, selected_topics, remaps):
    own = node.get_name(), node.get_namespace()
    entries = list(map(tuple, node.get_node_names_and_namespaces()))
    if entries.count(own) > 1:
        # Endpoints expose the same name/namespace for both nodes; ownership is ambiguous.
        raise ValueError("observer node identity collides with another node")
    if own in entries:
        entries.remove(own)
    writer_types = {}
    writers = readers = 0
    complete = True
    for topic, _ in node.get_topic_names_and_types():
        # Lyrical rclpy applies remaps to endpoint queries. Ask via the same
        # alias as the reader when its graph name would get remapped again.
        query = topic
        if remaps is not None and node.resolve_topic_name(topic) != topic:
            query = remaps.get(topic)
            if query is None:
                # A publisher may still use a name shadowed by our remap.
                # Do not count the replacement topic a second time.
                complete = False
                continue
        pub_info = node.get_publishers_info_by_topic(query)
        sub_info = node.get_subscriptions_info_by_topic(query)
        other_writers = [ep for ep in pub_info if (ep.node_name, ep.node_namespace) != own]
        other_readers = sum((ep.node_name, ep.node_namespace) != own for ep in sub_info)
        writers += len(other_writers)
        readers += other_readers
        # A preview participant can be the sole publisher on /parameter_events.
        if selected_topics is None and not (other_writers or other_readers):
            continue
        if selected_topics is None or topic in selected_topics:
            writer_types[topic] = [ep.topic_type for ep in other_writers]
    snapshot = {"type": "graph", "nodes": len(entries), "publishers": writers, "subscriptions": readers}
    return snapshot if complete else None, writer_types, entries


def selections(values, kind):
    selected = {}
    for value in values:
        name, _, interface = value.partition("=")
        if not _NAME.fullmatch(name):
            raise ValueError(f"expected a fully qualified ROS name, got {name!r}")
        if interface and not re.fullmatch(r"[a-z][a-z_0-9]*/" + kind + r"/[A-Z][A-Za-z0-9]*", interface):
            raise ValueError(f"invalid {kind} interface for {name}")
        if name in selected:
            raise ValueError(f"duplicate selection {name}")
        selected[name] = interface or None
    return selected


def clock_stamp(stamp):
    return stamp.sec * 1_000_000_000 + stamp.nanosec


def log_record(msg, clock):
    return {
        "type": "log",
        "observed_unix_ns": time.time_ns(),
        "body": msg.msg,
        "logger": msg.name,
        "severity": int(msg.level),
        "stamp_ns": clock_stamp(msg.stamp),
        "clock": clock,
        "file": msg.file,
        "function": msg.function,
        "line": msg.line,
    }


def service_record(name, info, clock, epoch):
    if info.event_type == info.REQUEST_SENT:
        phase = "request"
    elif info.event_type == info.RESPONSE_RECEIVED:
        phase = "response"
    else:
        return None
    return {
        "type": "service",
        "service": name,
        "gid": bytes(info.client_gid).hex(),
        "sequence": info.sequence_number,
        "phase": phase,
        "stamp_ns": clock_stamp(info.stamp),
        "clock": clock,
        "epoch": epoch,
    }


def coverage(visible, matched):
    if visible is None or matched is None or matched > visible:
        return "unknown"
    if visible == 0 or matched == 0:
        return "unavailable"
    if matched < visible:
        return "partial"
    return "full"


@dataclass
class TopicStream:
    name: str
    last_ns: int | None = None
    status: str = "unknown"
    received: int = 0
    last_report: tuple | None = None
    report_time: float = 0.0

    def local_report(self, visible, matched, now):
        state = self.status, visible, matched, self.received
        if state == self.last_report:
            return None
        if self.last_report and state[:3] == self.last_report[:3] and now - self.report_time < 5:
            return None
        self.last_report, self.report_time = state, now
        return {"event": "topic_coverage", "topic": self.name, "coverage": self.status,
                "visible": visible, "matched": matched, "received": self.received}

    def observation(self, now_ns=None):
        self.received += 1
        if now_ns is None:
            now_ns = time.monotonic_ns()
        record = {"type": "topic", "topic": self.name, "count": 1, "coverage": self.status}
        if self.last_ns is not None:
            record["gap_ns"] = now_ns - self.last_ns
        self.last_ns = now_ns
        return record

    def snapshot(self, visible, matched):
        self.status = coverage(visible, matched)
        record = {"type": "topic", "topic": self.name, "count": 0, "coverage": self.status}
        if visible is not None:
            record["visible"] = visible
        if matched is not None:
            record["matched"] = matched
        return record
