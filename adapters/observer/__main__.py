# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Launch with the Python interpreter provided by ROS 2 Lyrical."""

import argparse
import functools
import json
import os
import secrets
import sys
import time
import uuid

from .core import TopicStream, graph_inventory, graph_snapshot, log_record, selections, service_record


def parse_options(args):
    parser = argparse.ArgumentParser(description="Observe a ROS domain and send metadata to the local agent",
                                     allow_abbrev=False)
    parser.add_argument("--profile-stdin", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--topic", action="append", default=[], metavar="/NAME[=PKG/msg/TYPE]")
    parser.add_argument("--service", action="append", default=[], metavar="/NAME[=PKG/srv/TYPE]")
    parser.add_argument("--unix-service", action="append", default=[], metavar="/NAME",
                        help="operator-verified Unix clock segment for every client on this service")
    parser.add_argument("--simulated-service", action="append", default=[], metavar="/NAME",
                        help="every client event source for this service uses a simulated ROS clock")
    logs = parser.add_mutually_exclusive_group()
    logs.add_argument("--no-logs", action="store_true",
                      help="skip the automatic /rosout subscription and log export")
    logs.add_argument("--unix-logs", dest="log_clock", action="store_const", const="unix",
                      help="all selected ROS log sources use Unix time")
    logs.add_argument("--simulated-logs", dest="log_clock", action="store_const", const="simulated",
                      help="all selected ROS log sources use simulated time")
    parser.set_defaults(log_clock="unknown")
    parser.add_argument("--topic-qos", choices=["best-effort", "reliable"], default="best-effort")
    parser.add_argument("--interval", type=float, default=3.0, metavar="SECONDS",
                        help="graph reconciliation interval from 0.1 to 20 seconds")
    options = parser.parse_args(args)
    if options.profile_stdin and options.topic:
        parser.error("cannot combine an observation profile with --topic")
    try:
        options.topic = selections(options.topic, "msg")
        options.service = selections(options.service, "srv")
    except ValueError as error:
        parser.error(str(error))
    if not set(options.unix_service + options.simulated_service) <= set(options.service):
        parser.error("service clock declarations require a matching --service")
    if set(options.unix_service) & set(options.simulated_service):
        parser.error("one service cannot have both Unix and simulated clock provenance")
    options.service_clocks = {name: "unix" for name in options.unix_service}
    options.service_clocks.update(dict.fromkeys(options.simulated_service, "simulated"))
    if not 0.1 <= options.interval <= 20:
        parser.error("--interval must be between 0.1 and 20")
    return options


def resolve_selections(node, options):
    """Use graph names for attribution, original reader requests for ROS binding."""
    requests = {}
    resolved = argparse.Namespace(**vars(options))
    resolved.topic, resolved.service, resolved.service_clocks = {}, {}, {}
    for name, interface in options.topic.items():
        target = node.resolve_topic_name(name)
        if target in resolved.topic:
            raise ValueError("multiple topic selections resolve to the same reader")
        requests["topic", target] = name
        resolved.topic[target] = interface
    suffix = "/_service_event"
    for name, interface in options.service.items():
        # The actual reader is a topic. Honor an explicit event-topic remap,
        # otherwise subscribe to the resolved service's event topic.
        request = name + suffix
        event = node.resolve_topic_name(request)
        if event == request:
            request = node.resolve_service_name(name) + suffix
            event = node.resolve_topic_name(request)
        if not event.endswith(suffix) or event == suffix:
            raise ValueError("remapped service event must identify a service")
        target = event[:-len(suffix)]
        if target in resolved.service:
            raise ValueError("multiple service selections resolve to the same reader")
        requests["service", target] = request
        resolved.service[target] = interface
        if name in options.service_clocks:
            resolved.service_clocks[target] = options.service_clocks[name]
    return resolved, requests


class ReaderRemovalError(RuntimeError):
    """An obsolete reader cannot safely coexist with its replacement."""


class Observer:
    profile = None

    def __init__(self, node, sender, options, enclave_files=None, profile=None):
        from rcl_interfaces.msg import Log
        from rclpy.clock import Clock, ClockType
        from rclpy.utilities import get_rmw_implementation_identifier
        from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy

        self.node = node
        self.sender = sender
        options, self.requests = resolve_selections(node, options)
        self.options = options
        self.profile = profile
        self._admission = None
        self.enclave_files = enclave_files
        if profile is not None:
            options.no_logs = options.no_logs or not profile.logs
            if not options.no_logs and node.resolve_topic_name("/rosout") != "/rosout":
                raise ValueError("profile requires an unremapped /rosout reader")
        self.remaps = {node.resolve_topic_name(request): request for request in self.requests.values()}
        if not options.no_logs:
            self.remaps[node.resolve_topic_name("/rosout")] = "/rosout"
        self.epoch = secrets.randbits(63)
        self.state = {}
        self.active = {}
        self.service_matches = {}
        self.streams = {name: TopicStream(name) for name in options.topic}
        self.seen_clients = set()  # Names of selected services with client-side evidence.

        self.event_qos = QoSProfile(depth=32, reliability=ReliabilityPolicy.BEST_EFFORT,
                                    durability=DurabilityPolicy.VOLATILE)
        self.topic_qos = QoSProfile(
            depth=32, durability=DurabilityPolicy.VOLATILE,
            reliability=(ReliabilityPolicy.RELIABLE if options.topic_qos == "reliable"
                         else ReliabilityPolicy.BEST_EFFORT),
        )
        self.rmw = get_rmw_implementation_identifier()
        self.denied = set()
        self.security_enforced = os.getenv("ROS_SECURITY_ENABLE") == "true" and os.getenv("ROS_SECURITY_STRATEGY") == "Enforce"
        targets = dict(self.requests)
        if not options.no_logs:
            targets["rosout", "/rosout"] = "/rosout"
        self._check_security(targets)

        initial = None
        if profile is not None:
            # Allow discovery to settle before admission. Never bind a data or
            # log reader until the entire first snapshot fits the budget.
            time.sleep(min(1.0, options.interval))
            initial = self._live_graph()
            if initial[0] is None:
                from roskva_cli.profiles import ProfileError
                raise ProfileError("Initial graph unavailable or over budget. Check preview --config FILE.")
        self.logs = None
        if not options.no_logs and ("rosout", "/rosout") not in self.denied:
            self.logs = node.create_subscription(Log, "/rosout", self.log, self.event_qos)
        self.timer = node.create_timer(options.interval, self.refresh, clock=Clock(clock_type=ClockType.STEADY_TIME))
        print(json.dumps({"event": "observer_config", "domain_id": node.context.get_domain_id(),
                          "rmw": self.rmw, "topic_qos": options.topic_qos,
                          "selected_topics": len(options.topic), "selected_services": len(options.service),
                          "log_clock": options.log_clock, "rosout": self.logs is not None,
                          "interval_s": options.interval}), file=sys.stderr, flush=True)
        if initial is None:
            self.refresh()
        else:
            self._refresh_readers(*initial)

    def _check_security(self, targets):
        if not self.security_enforced or not targets:
            return
        from .secure_readers import reader_denials

        resolved = {}
        for key, requested in targets.items():
            try:
                resolved[key] = self.node.resolve_topic_name(requested)
            except (RuntimeError, ValueError):
                continue  # Normal binding still requires DDS authorization.
        denied, policy = reader_denials(self.node, self.rmw, self.enclave_files, resolved.values())
        print(json.dumps({"event": "observer_security", "reader_prefilter": policy}), file=sys.stderr, flush=True)
        for key, mapped in resolved.items():
            if mapped in denied:
                self.denied.add(key)
                kind, name = key
                self.health(f"{kind} {name}", kind + "_policy_denied", display=kind)

    def _live_graph(self):
        try:
            snapshot, graph = graph_inventory(self.node, self.remaps)
        except (RuntimeError, ValueError, NotImplementedError):
            snapshot, graph = None, None
        plan = self.profile.update(graph if snapshot is not None else None)
        presence = plan["presence"]
        if "topics" not in plan:
            return None, None, presence
        topics = plan["topics"]
        # Remove before adding. Refuse to keep collecting if retirement fails.
        for name in self.streams.keys() - topics.keys():
            key = "topic", name
            self._unbind(key)
            del self.streams[name]
            del self.requests[key]
            self.denied.discard(key)
            self.state.pop("topic " + name, None)
        added = {}
        for name in topics.keys() - self.streams.keys():
            key = "topic", name
            self.streams[name] = TopicStream(name)
            self.requests[key] = name
            # Profile entries are already resolved names. Never apply a
            # second remap that would escape the namespace or an exclusion.
            if self.node.resolve_topic_name(name) != name:
                self.denied.add(key)
                self.health("topic " + name, "topic_remap_blocked", display="topic")
            else:
                added[key] = name
        self._check_security(added)
        self.options.topic = dict.fromkeys(topics)
        deferred = plan["deferred"]
        deferred_nodes = presence["deferred_nodes"]
        admission = len(topics), deferred, len(presence["nodes"]), deferred_nodes
        if admission != self._admission:
            self._admission = admission
            print(json.dumps({"event": "profile_admission", "selected": len(topics), "deferred": deferred,
                              "nodes": len(presence["nodes"]), "deferred_nodes": deferred_nodes}),
                  file=sys.stderr, flush=True)
            self.health("profile", "profile_deferred" if deferred or deferred_nodes else "profile_available")
        return snapshot, topics, presence

    def health(self, stream, status, display=None):
        if self.state.get(stream) == status:
            return
        self.state[stream] = status
        # Selection names are supplied by the operator; reasons have a bounded vocabulary.
        print(f"roskva observer {display or stream}: {status}", file=sys.stderr, flush=True)
        self.sender.emit({"type": "health", "reason": status, "count": 1})

    def log(self, msg):
        if self.profile is None or self.profile.allows(msg):
            self.sender.emit(log_record(msg, self.options.log_clock))

    def receive(self, stream, _serialized):
        # A queued callback can outlive its subscription during rebinding.
        if self.streams.get(stream.name) is stream:
            record = stream.observation()
            if self.profile is not None:
                record["receipt_unix_ns"] = time.time_ns()
            self.sender.emit(record)

    def service(self, name, event):
        # Reading info alone prevents accidental export of a request or response body.
        clock = self.options.service_clocks.get(name, "unknown")
        record = service_record(name, event.info, clock, self.epoch)
        if record is not None:
            self.sender.emit(record)
            self.seen_clients.add(name)

    def report_service_matches(self, name, reader):
        try:
            count = reader.get_publisher_count()
        except (RuntimeError, NotImplementedError):
            count = None
        if name in self.service_matches and self.service_matches[name] == count:
            return
        self.service_matches[name] = count
        print(json.dumps({"event": "service_reader_match", "service": name,
                          "matched_publishers": count, "observed_unix_ns": time.time_ns()}),
              file=sys.stderr, flush=True)

    def _unbind(self, key):
        current = self.active.get(key)
        if not current:
            return
        kind, name = key
        try:
            removed = self.node.destroy_subscription(current[1])
        except Exception:
            raise ReaderRemovalError("reader removal failed") from None
        if removed is False:
            raise ReaderRemovalError("reader removal failed")
        del self.active[key]
        if kind == "topic":
            self.streams[name] = TopicStream(name)
        else:
            self.seen_clients.discard(name)
            self.service_matches.pop(name, None)

    def bind(self, kind, name, interface):
        from rosidl_runtime_py.utilities import get_message, get_service

        key = kind, name
        current = self.active.get(key)
        if current and current[0] == interface:
            return current[1]
        self._unbind(key)
        if not interface:
            return None
        if kind == "topic":
            subscription = self.node.create_subscription(
                get_message(interface), self.requests[key], functools.partial(self.receive, self.streams[name]),
                self.topic_qos, raw=True)
        else:
            subscription = self.node.create_subscription(
                get_service(interface).Event, self.requests[key], functools.partial(self.service, name),
                self.event_qos)
        self.active[key] = interface, subscription
        return subscription

    def visible_graph(self):
        return graph_snapshot(self.node, self.streams, self.remaps)

    def refresh(self):
        if self.profile is not None:
            self.profile.flush(self.sender)
            return self._refresh_readers(*self._live_graph())
        try:
            snapshot, topic_writers = self.visible_graph()
        except Exception:
            # Some middleware and security profiles expose only partial graph APIs.
            snapshot, topic_writers = None, None
        self._refresh_readers(snapshot, topic_writers)

    def _refresh_readers(self, snapshot, topic_writers, presence=None):
        if presence is not None:
            self.sender.emit(self.profile.poll_record(presence, snapshot is not None, self.logs is not None))
        if snapshot is not None:
            self.sender.emit(snapshot)
        self.health("graph", "graph_available" if snapshot else "graph_unavailable")

        services = {}
        if self.options.service:
            try:
                services = dict(self.node.get_service_names_and_types())
                self.health("services", "service_graph_available")
            except Exception:
                self.health("services", "service_graph_unavailable")

        for kind, selected in (("topic", self.options.topic), ("service", self.options.service)):
            for name, configured in selected.items():
                key = kind, name
                if key in self.denied:
                    continue
                stream_label = f"{kind} {name}"
                if kind == "topic":
                    visible_types = (topic_writers or {}).get(name, [])
                else:
                    visible_types = services.get(name, [])
                unique = set(visible_types)
                interface = configured
                if interface is None and len(unique) == 1:
                    interface = next(iter(unique))
                elif interface is None and not unique and key in self.active:
                    # Keep an idle subscription ready for the next publisher.
                    interface = self.active[key][0]
                try:
                    reader = self.bind(kind, name, interface)
                    if reader is None and self.security_enforced:
                        # Until a reader exists, discovery cannot establish read access.
                        self.health(stream_label, kind + "_type_unavailable", display=kind)
                        continue
                    if kind == "topic":
                        visible = len(visible_types) if topic_writers is not None else None
                        matched = reader.get_publisher_count() if reader else None
                        snapshot = self.streams[name].snapshot(visible, matched)
                        self.sender.emit(snapshot)
                        if reader is not None:
                            report = self.streams[name].local_report(visible, matched, time.monotonic())
                            if report:
                                print(json.dumps(report), file=sys.stderr, flush=True)
                        self.health(stream_label, "topic_" + snapshot["coverage"])
                    elif reader:
                        self.report_service_matches(name, reader)
                        self.health(stream_label, "service_client_events_seen" if name in self.seen_clients
                                    else "service_no_client_evidence")
                    else:
                        self.health(stream_label, "service_type_unavailable")
                except ReaderRemovalError:
                    raise
                except Exception:
                    # Do not expose exception text, which may contain message or path data.
                    self.health(stream_label, kind + "_unavailable", display=kind)
                    if kind == "topic":
                        # A denied reader has no observations. Keep its local status
                        # unknown without creating a named telemetry series.
                        self.streams[name].status = "unknown"
                        self.streams[name].last_ns = None


def main():
    if "--help" in sys.argv or "-h" in sys.argv:
        parse_options(["--help"])
    try:
        import rclpy
        from rclpy.executors import ExternalShutdownException
        from rclpy.impl.implementation_singleton import rclpy_implementation
        from rclpy.node import Node
        from rclpy.utilities import remove_ros_args
    except ImportError:
        print("Activate a ROS 2 Lyrical environment with rclpy before starting the observer.", file=sys.stderr)
        return 2
    from adapters.shared.roskva_wire import Sender

    options = parse_options(remove_ros_args(sys.argv)[1:])
    profile = None
    if options.profile_stdin:
        from .profile import ProfileSession
        from roskva_cli.profiles import MAX_PROFILE
        try:
            profile = ProfileSession(sys.stdin.buffer.read(MAX_PROFILE + 1), options.interval)
        except RuntimeError as exc:
            print(f"roskva: {exc}", file=sys.stderr)
            return 2
    try:
        sender = Sender()
    except ValueError as error:
        if profile is not None:
            profile.close()
        print(f"ROS 2 observer transport configuration: {error}", file=sys.stderr)
        return 2
    try:
        from .secure_readers import before_participant

        enclave_files = before_participant(sys.argv[1:])
        with rclpy.init(args=sys.argv[1:]):
            node = Node(f"roskva_observer_{os.getpid()}_{uuid.uuid4().hex[:8]}",
                        enable_rosout=False, start_parameter_services=False)
            try:
                try:
                    Observer(node, sender, options, enclave_files, profile)
                except ValueError:
                    print("Cannot configure observer readers. Check ROS selections, remaps "
                          "and service event suffixes.", file=sys.stderr)
                    return 2
                rclpy.spin(node)
            except (KeyboardInterrupt, ExternalShutdownException):
                pass
            except rclpy_implementation.RCLError:
                # A signal may invalidate the context between the executor's
                # shutdown check and its next wait-set construction.
                if node.context.ok():
                    raise
            finally:
                node.destroy_node()
    except RuntimeError as exc:
        if profile is None:
            raise
        from roskva_cli.profiles import ProfileError
        detail = str(exc) if isinstance(exc, ProfileError) else "Live profile reader failed. Stopping collection."
        print(f"roskva: {detail}", file=sys.stderr)
        return 2
    finally:
        if profile is not None:
            profile.flush(sender)
            profile.close()
        sender.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
