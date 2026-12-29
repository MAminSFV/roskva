# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise orderly native exit with an authenticated, delayed or stalled agent."""
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch


@unittest.skipUnless(os.name == "posix" and shutil.which("c++"), "requires a C++17 compiler on Unix")
class RecorderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiler = ["c++"]
        if output := os.environ.get("RECORDER_COVERAGE_DIR"):
            # Keep the instrumented binary for llvm-cov. Each child needs a
            # separate profile, independent of the Rust agent's LLVM version.
            cls.driver = Path(output) / "recorder_lifecycle"
            compiler = [os.environ["RECORDER_CLANG"], "-fprofile-instr-generate", "-fcoverage-mapping"]
            profile = str(cls.driver) + "-%p.profraw"
            cls.enterClassContext(patch.dict(os.environ, LLVM_PROFILE_FILE=profile))
        else:
            directory = tempfile.TemporaryDirectory()
            cls.addClassCleanup(directory.cleanup)
            cls.driver = Path(directory.name) / "recorder"
        subprocess.run([*compiler, "-std=c++17", "-pthread", str(Path(__file__).with_name("recorder_lifecycle.cpp")),
                        "-o", str(cls.driver), "-ldl"], check=True)

    def test_pause_before_timer_entry(self):
        subprocess.run([self.driver], check=True, timeout=5)

    def test_record_construction_outside_dispatch(self):
        # Stamp the first instruction of Record construction in a private test
        # build. Delay that step beyond a clock tick without depending on an
        # upper bound on the time our process can be descheduled.
        source = Path(__file__).resolve().parents[2] / "adapters/rclcpp"
        code = (source / "callback_recorder.cpp").read_text()
        hook = "struct Record {"
        self.assertEqual(code.count(hook), 1)
        code = code.replace(hook, "bool stall = false;\n" + hook + """
          std::chrono::steady_clock::time_point constructed = [] {
            auto at = std::chrono::steady_clock::now();
            if (stall) std::this_thread::sleep_for(std::chrono::milliseconds(1));
            return at;
          }();
        """)
        code += """
        int main() {
          using namespace roskva_native;
          using namespace std::chrono;
          auto &sink = recorder();
          sink.active.store(true);
          const auto release = duration_cast<nanoseconds>(steady_clock::now().time_since_epoch()).count();
          stall = true;
          { Dispatch timer("timer", "", "local", {}, release); }
          stall = false;
          Record event{};
          if (!sink.pop(event) || event.delay_ns < 0) return 2;
          auto construction = duration_cast<nanoseconds>(event.constructed.time_since_epoch()).count();
          return release + event.delay_ns + event.duration_ns > construction;
        }
        """
        probe = self.driver.with_name("boundary")
        subprocess.run(["c++", "-std=c++17", "-pthread", "-I", source, "-x", "c++", "-",
                        "-o", probe, "-ldl"], input=code, text=True, check=True)
        subprocess.run([probe], check=True, timeout=5)

    def run_driver(self, stalled):
        token = secrets.token_hex(8)
        with socket.create_server(("127.0.0.1", 0)) as server:
            server.settimeout(3)
            env = {k: v for k, v in os.environ.items() if not k.startswith("ROSKVA_")}
            env.update(ROSKVA_PORT=str(server.getsockname()[1]), ROSKVA_TOKEN=token)
            with subprocess.Popen([self.driver, "515" if stalled else "3"], env=env,
                                  stderr=subprocess.PIPE, text=True) as child:
                try:
                    with server.accept()[0] as client, client.makefile("rb") as reader:
                        client.settimeout(3)
                        self.assertEqual(reader.readline(), (token + "\n").encode())
                        if not stalled:
                            time.sleep(0.05)  # the program has no wait for delivery
                            client.sendall(b"OK\n")
                            rows = [json.loads(line) for line in reader]
                            self.assertEqual(rows[0]["reason"], "rclcpp_provider_ready")
                            self.assertEqual([row["invocation"] for row in rows[1:]], ["1", "2", "3"])
                        _, diagnostics = child.communicate(timeout=3)
                        self.assertEqual(child.returncode, 0)
                        return diagnostics
                finally:
                    if child.poll() is None:
                        child.kill()

    def test_immediate_exit_drains_without_receiver_confirmation(self):
        self.assertEqual(self.run_driver(False), "")

    def test_stalled_agent_reports_residual_queue_and_unreported_losses(self):
        self.assertIn("native shutdown gap: queued=512 unreported_losses=3 in_flight=unknown",
                      self.run_driver(True))
