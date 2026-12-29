# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Check native C++ scope completion through the actual agent and OTLP protobuf exporter."""
from contextlib import ExitStack
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time

from evidence import Evidence, collector, free_port, start


def run(agent, fixture):
    with ExitStack() as stack:
        evidence = Evidence(entity=None)
        env = {k: v for k, v in os.environ.items() if not k.startswith("OTEL_")}
        env.update(ROSKVA_TOKEN=secrets.token_hex(24), ROSKVA_PORT=str(free_port()),
                   ROSKVA_SAMPLE_RATE="1", OTEL_EXPORTER_OTLP_ENDPOINT=collector(stack, evidence))
        start(stack, [agent], env)
        with subprocess.Popen([fixture], env=env, stdin=subprocess.PIPE) as driver:
            try:
                deadline = time.monotonic() + 12
                while len(evidence.snapshot()) < 3 and time.monotonic() < deadline:
                    time.sleep(0.05)
            finally:
                driver.stdin.close()
            assert driver.wait(timeout=4) == 0
        spans = evidence.snapshot()
        assert len(spans) == 3, spans
        for span in spans:
            assert span["name"] == "ros2.executor.dispatch" and span["ros2.runtime"] == "rclcpp"
        delivery, other, failed = spans
        assert delivery["ros2.entity.instance"] != other["ros2.entity.instance"]
        assert delivery["ros2.entity"] == "/wheel/ticks" and delivery["ros2.delivery"] == "intra"
        assert delivery["end"] - delivery["start"] >= 5_000_000
        assert failed["ros2.kind"] == "service" and failed["ros2.outcome"] == "error"


if __name__ == "__main__":
    run(*(str(Path(arg).resolve()) for arg in sys.argv[1:]))
