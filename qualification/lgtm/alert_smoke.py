# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise provisioned Grafana rules against an isolated local evaluation stack."""
import argparse
import json
import os
import secrets
import subprocess
import time
from urllib.parse import urlencode
from urllib.request import urlopen


def check(args):
    scope = "alert-test-" + secrets.token_hex(4)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "ROSKVA_"))}
    env.update(ROSKVA_SCOPE=scope, OTEL_EXPORTER_OTLP_ENDPOINT=args.collector)
    expected = {"ros2-topic-coverage", "ros2-late-timer", "ros2-collection-loss"}
    with subprocess.Popen([args.agent, "replay"], env=env, stdin=subprocess.PIPE, text=True) as agent:
        query = f'ros2_collection_events{{ros2_scope="{scope}",reason="producer_queue_full"}}'
        url = args.grafana + "/api/datasources/proxy/uid/mimir/api/v1/query?" + urlencode({"query": query})
        for _ in range(30):
            with urlopen(url, timeout=5) as response:
                baseline = json.load(response)["data"]["result"]
            if len(baseline) == 1 and float(baseline[0]["value"][1]) == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError(f"missing initial collection-loss baseline for {scope}")
        print(json.dumps(dict(type="health", reason="producer_queue_full", count=7)), file=agent.stdin)
        for i in range(30):
            events = [
                dict(type="topic", topic="/partial", coverage="partial", visible=2, matched=1, count=1),
                dict(type="topic", topic="/full", coverage="full", visible=1, matched=1, count=1),
                dict(type="health", reason="sampled_out", count=1),
                dict(type="callback", boundary="invoke", runtime="rclpy", kind="timer",
                     entity="timer", invocation=str(i), process="fixture", duration_ns=100,
                     timer=dict(start_delay_ns=2000, deadline_ns=1000), outcome="ok"),
            ]
            for event in events:
                print(json.dumps(event), file=agent.stdin)
            agent.stdin.flush()
            time.sleep(4)
            with urlopen(args.grafana + "/api/prometheus/grafana/api/v1/rules", timeout=5) as response:
                groups = json.load(response)["data"]["groups"]
            firing = set()
            for group in groups:
                for rule in group["rules"]:
                    for alert in rule.get("alerts", []):
                        labels = alert["labels"]
                        if labels.get("ros2_scope") != scope or alert["state"].lower() != "alerting":
                            continue
                        if labels.get("reason") == "sampled_out" or labels.get("ros2_topic") == "/full":
                            raise RuntimeError(f"unexpected alert {labels}")
                        if rule["uid"] == "ros2-collection-loss" and labels.get("reason") != "producer_queue_full":
                            raise RuntimeError(f"wrong loss alert {labels}")
                        firing.add(rule["uid"])
            if expected <= firing:
                break
        else:
            raise RuntimeError(f"missing alerts for {scope}: {expected - firing}")
    if agent.returncode:
        raise RuntimeError("agent replay failed")
    print(scope, "passed", sorted(firing))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", default="roskva-agent")
    parser.add_argument("--grafana", default="http://127.0.0.1:3000")
    parser.add_argument("--collector", default="http://127.0.0.1:4318")
    check(parser.parse_args())
