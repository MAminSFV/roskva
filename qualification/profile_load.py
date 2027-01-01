# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Compare matching installed observers and witness wildcard detach/rebind on Linux."""
import argparse
from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from qualification.profile_live import Evidence, check_config, loopback, shutdown
from qualification.timing.collection_usage import process_reading


PUBLICATIONS = 80
PERIOD_NS = 50_000_000
CYCLES = 3
RECEIPTS = "ros2.topic.observed.messages"


def collector_pids(supervisor, proc=Path("/proc")):
    """Only measure the two direct children of this installed observe command."""
    parent = str(supervisor)
    children = (proc / parent / "task" / parent / "children").read_text().split()
    pids = {}
    for child in children:
        args = (proc / child / "cmdline").read_bytes().split(b"\0")
        if args[0].split(b"/")[-1] == b"roskva-agent" and args[1:2] == [b"serve"]:
            role = "agent"
        elif args[1:3] == [b"-m", b"observer"]:
            role = "observer"
        else:
            raise AssertionError("unexpected child during observation")
        if role in pids:
            raise AssertionError("duplicate collector process")
        pids[role] = int(child)
    if pids.keys() != {"agent", "observer"}:
        raise AssertionError("incomplete collector process tree")
    return pids


def measurement(samples, batches, elapsed, published, received):
    """Bytes are received OTLP protobuf bodies. RSS peaks use simultaneous samples."""
    if not samples or any(min(pair) <= 0 for pair in samples):
        raise AssertionError("missing resident memory reading")
    if len(batches) < 2 or any(route != "/v1/metrics" or not body for route, body in batches):
        raise AssertionError("insufficient or unexpected OTLP traffic")
    if elapsed <= 0 or received != published or not published:
        raise AssertionError("missing workload receipts")
    return dict(published=published, received=received, elapsed_ns=elapsed,
                otlp_bytes=sum(len(body) for _, body in batches), metric_batches=len(batches),
                samples=len(samples), peak_rss_bytes=max(sum(pair) for pair in samples),
                agent_peak_rss_bytes=max(pair[0] for pair in samples),
                observer_peak_rss_bytes=max(pair[1] for pair in samples))


@contextmanager
def observe(cli, profile, env, rmw, receiver, evidence):
    selection = ["--config", profile] if profile else ["--topic", evidence.topic]
    cmd = [cli, "observe", "--no-logs", "--interval", "0.25", "--topic-qos", "reliable", *selection]
    with tempfile.TemporaryFile() as console, subprocess.Popen(
            cmd, env=env, stdout=console, stderr=subprocess.STDOUT, start_new_session=True) as process:
        try:
            yield process
        finally:
            shutdown(process)
            console.seek(0)
            output = console.read()
            evidence.check_private(output)
            evidence.drain(receiver)
        if process.returncode not in (0, 130):
            raise RuntimeError("installed observation failed to shut down cleanly")
        check_config(output, int(env["ROS_DOMAIN_ID"]), rmw)


class Trial:
    """Independent endpoint witness, publication schedule and decoded OTLP sink."""

    def __init__(self, node, message_type, scope, receiver):
        robot = f"/{scope}/robot1"
        self.topic = robot + "/scan"
        self.excluded = f"/{scope}/robot10/scan"
        self.node = node
        self.message_type = message_type
        marker = "payload_" + uuid4().hex
        self.message = message_type(data=marker)
        self.large = message_type(data=marker.ljust(65536, "x"))
        self.sibling = node.create_publisher(message_type, self.excluded, 10)
        self.receiver = receiver
        self.evidence = Evidence(scope, self.topic, "", [self.excluded, marker], False)
        self.published = 0
        self.excluded_readers = 0

    @property
    def received(self):
        return self.evidence.counts.get(RECEIPTS, 0)

    def poll(self):
        if self.process.poll() is not None:
            raise RuntimeError("observer exited during the load trial")
        self.evidence.drain(self.receiver)
        if self.received > self.published:
            raise AssertionError("duplicate receipt")
        self.excluded_readers = max(self.excluded_readers, self.sibling.get_subscription_count(),
                                    len(self.node.get_subscriptions_info_by_topic(self.excluded)))
        if self.excluded_readers:
            raise AssertionError("reader attached to the excluded sibling")
        readers = len(self.node.get_subscriptions_info_by_topic(self.topic))
        if readers > 1:
            raise AssertionError("duplicate reader on selected topic")
        return readers

    def wait(self, label, condition):
        deadline = time.monotonic() + 15
        while not condition(self.poll()):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"no evidence for {label}")
            time.sleep(0.05)

    @contextmanager
    def writer(self):
        publisher = self.node.create_publisher(self.message_type, self.topic, 10)
        try:
            self.wait("reliable reader", lambda n: n == publisher.get_subscription_count() == 1)
            yield publisher
        finally:
            if not self.node.destroy_publisher(publisher):
                raise AssertionError("writer removal failed")

    def publish(self, publisher):
        publisher.publish(self.message)
        self.published += 1
        self.sibling.publish(self.large)

    def workload(self, publisher, profiled):
        self.wait("full coverage", lambda n: n == 1 and self.evidence.coverage(1, 1, 1))
        self.publish(publisher)
        self.wait("warmup receipt", lambda n: n == 1 and self.received == 1)
        if bool(self.evidence.counts.get("profile_available")) != profiled:
            raise AssertionError("unexpected observation mode")
        pids = collector_pids(self.process.pid)
        samples = []
        baseline = self.received
        first = self.evidence.consumed
        start = time.monotonic_ns()
        for i in range(PUBLICATIONS):
            delay = start + i * PERIOD_NS - time.monotonic_ns()
            if delay > 0:
                time.sleep(delay / 1e9)
            if self.poll() != 1 or publisher.get_subscription_count() != 1:
                raise AssertionError("lost reader during the measurement")
            self.publish(publisher)
            samples.append(tuple(process_reading(pids[role])[1] for role in ("agent", "observer")))
        self.wait("final receipt", lambda n: n == 1 and self.received == self.published)
        elapsed = time.monotonic_ns() - start
        if collector_pids(self.process.pid) != pids:
            raise AssertionError("collector restarted during the measurement")
        with self.receiver.changed:
            batches = self.receiver.signals[first:self.evidence.consumed]
        return measurement(samples, batches, elapsed, self.published - baseline, self.received - baseline)

    def churn(self):
        # The steady-state writer has been removed. Never reuse its old match.
        self.wait("initial wildcard retirement", lambda n: n == 0)
        before = self.received
        attachments = detachments = 0
        for _ in range(CYCLES):
            with self.writer() as publisher:
                attachments += 1
                self.publish(publisher)
                self.wait("receipt after rebind", lambda n: n == 1 and self.received == self.published)
            self.wait("wildcard retirement", lambda n: n == 0)
            detachments += 1
        return dict(cycles=CYCLES, attachments=attachments, detachments=detachments,
                    received=self.received - before, excluded_readers=self.excluded_readers)

    def execute(self, cli, profile, env, rmw):
        with observe(cli, profile, env, rmw, self.receiver, self.evidence) as self.process:
            with self.writer() as publisher:
                stats = self.workload(publisher, profile is not None)
            churn = self.churn() if profile else None
        if self.received != self.published:
            raise AssertionError("unexpected final receipt count")
        return stats, churn


def run(roskva: Path, domain: int) -> dict:
    if not sys.platform.startswith("linux") or os.getenv("ROS_DISTRO") != "lyrical" or not 0 <= domain <= 230:
        raise ValueError("use Linux ROS 2 Lyrical and an isolated domain in 0–230")
    os.environ.update(ROS_DOMAIN_ID=str(domain), ROS_AUTOMATIC_DISCOVERY_RANGE="LOCALHOST")
    import rclpy
    from rclpy.utilities import get_rmw_implementation_identifier
    from std_msgs.msg import String

    cli = roskva.resolve(strict=True)
    digest = hashlib.sha256(cli.with_name("roskva-agent").read_bytes()).hexdigest()
    with rclpy.init(args=[]):
        report = dict(domain=domain, rmw=get_rmw_implementation_identifier(), agent_sha256=digest)
        for mode in ("explicit", "profile"):
            scope = "load_" + uuid4().hex[:10]
            with ExitStack() as stack:
                node = rclpy.create_node("writer", namespace="/" + scope, enable_rosout=False,
                                         start_parameter_services=False)
                stack.callback(node.destroy_node)
                receiver, env = loopback(stack, scope)
                trial = Trial(node, String, scope, receiver)
                profile = None
                if mode == "profile":
                    profile = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "load.yaml"
                    profile.write_text(f"""version: 1
namespaces: {{include: ["/{scope}/robot1"]}}
topics: {{include: ["/{scope}/*/scan", "/{scope}/robot1/*"]}}
""")
                report[mode], churn = trial.execute(cli, profile, env, report["rmw"])
                if churn:
                    report["churn"] = churn
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roskva", type=Path, required=True)
    parser.add_argument("--domain", type=int, required=True, help="unused isolated ROS domain")
    parser.add_argument("--out", type=Path, required=True, help="fresh JSON evidence path")
    args = parser.parse_args()
    if args.out.exists():
        parser.error("choose a fresh evidence path")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x") as output:
        try:
            report = run(args.roskva, args.domain)
        except Exception as error:
            json.dump(dict(domain=args.domain, error=type(error).__name__), output)
            raise
        print(json.dumps(report, indent=2, sort_keys=True), file=output)


if __name__ == "__main__":
    main()
