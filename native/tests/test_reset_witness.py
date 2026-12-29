# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""A reset wakeup may be slow, but its actual clock read must still be precise."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from handler_timing import LIMITS, check_schedule, reset_bracket
from test_package import scheduled_handlers


class ResetWitnessTest(unittest.TestCase):
    def setUp(self):
        self.limits = json.loads(LIMITS.read_bytes())
        self.original, self.spans = scheduled_handlers()
        self.sample = ("reset_before_ns=49999980 reset_after_ns=50276818 reset_clock_reads=1 "
                       "reset_clock_before_ns=49999999 reset_clock_ns=50000000 reset_clock_after_ns=50000001")

    def witness(self, sample):
        return self.original.replace("reset_before_ns=49999999 reset_after_ns=50000001", sample, 1)

    @unittest.skipUnless(shutil.which("c++"), "requires a C++17 compiler")
    def test_forwarded_clock_keeps_reset_latency_and_excludes_other_threads(self):
        with tempfile.TemporaryDirectory() as directory:
            program = Path(directory) / "reset"
            subprocess.run(["c++", "-std=c++17", "-pthread", str(Path(__file__).with_name("reset_witness.cpp")),
                            "-o", str(program)], check=True)
            fields = subprocess.check_output([program], text=True, timeout=5).strip()
        self.assertEqual(fields, self.sample)
        self.assertEqual(check_schedule(self.witness(fields), self.spans, self.limits),
                         {"checks": 6, "misses": 1, "max_error_ns": 3})

    @unittest.skipUnless(shutil.which("c++"), "requires a C++17 compiler")
    def test_exit_stamp_includes_ledger_bookkeeping_for_a_skipped_callback(self):
        # Instrument the real ledger in a private build. Even if selecting the
        # row stalls, dispatch is still in progress until it has been selected.
        header = Path(__file__).resolve().parents[1] / "wheel_components/src/dispatch_witness.hpp"
        source = header.read_text().replace("#pragma once", "#include <thread>")
        source = source.replace("class Ledger {", "inline std::int64_t selected;\nclass Ledger {")
        index = "rows_[count_++]"
        self.assertEqual(source.count(index), 1)
        source = source.replace(index, """rows_[(std::this_thread::sleep_for(std::chrono::milliseconds(1)),
                                            selected = now_ns<Steady>(), count_++)]""")
        source += """
        #include <iostream>
        int main() {
          using namespace wheel::timing;
          Ledger ledger;
          { HandlerScope scope; HandlerScope::observed(ledger); }
          std::cout << selected << " " << ledger.fields();
        }
        """
        with tempfile.TemporaryDirectory() as directory:
            program = Path(directory) / "handler"
            subprocess.run(["c++", "-std=c++17", "-pthread", "-x", "c++", "-", "-o", program],
                           input=source, text=True, check=True)
            selected, fields = subprocess.check_output([program], text=True, timeout=5).split(maxsplit=1)
        row = list(map(int, fields.split("boundary_rows=")[1].split(",")))
        self.assertLessEqual(row[2], int(selected))
        self.assertLessEqual(int(selected), row[3])
        self.assertEqual(row[6], 0)

    def test_frozen_clock_budget_includes_entire_read_and_legacy_envelope(self):
        for sample in (self.sample.split(" reset_clock_reads")[0],
                       self.sample.replace("reset_clock_after_ns=50000001", "reset_clock_after_ns=50025000")):
            with self.subTest(sample=sample), self.assertRaisesRegex(ValueError, "uncertain timer reset"):
                reset_bracket(self.witness(sample), self.limits)
        exact = self.sample.replace("reset_clock_after_ns=50000001", "reset_clock_after_ns=50024999")
        self.assertEqual(reset_bracket(self.witness(exact), self.limits), (49_999_999, 50_024_999))
        self.assertEqual(reset_bracket(self.original, self.limits), (49_999_999, 50_000_001))

    def test_rejects_missing_duplicate_multiple_and_inconsistent_observations(self):
        for field, change in (("reset_clock_reads=1", "reset_clock_reads=0"),
                              ("reset_clock_reads=1", "reset_clock_reads=2"),
                              ("reset_clock_ns=50000000", ""),
                              ("reset_clock_ns=50000000", "reset_clock_ns=0"),
                              ("reset_clock_ns=50000000", "reset_clock_ns=50000002"),
                              ("reset_before_ns=49999980", "reset_before_ns=50000000"),
                              ("reset_after_ns=50276818", "reset_after_ns=50000000"),
                              ("reset_clock_reads=1", "reset_clock_reads=1 reset_clock_reads=1")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                reset_bracket(self.witness(self.sample.replace(field, change)), self.limits)

    def test_full_reset_must_return_before_the_first_exclusive_callback(self):
        for end in (102_000_000, 500_000_000):
            witness = self.witness(self.sample.replace("50276818", str(end)))
            with self.subTest(end=end), self.assertRaisesRegex(ValueError, "overlaps timer"):
                check_schedule(witness, self.spans, self.limits)

    def test_independent_grid_still_enforces_both_endpoint_bounds(self):
        witness = self.witness(self.sample)
        for key in ("ros2.timer.start_delay_ns", "ros2.timer.release_to_finish_ns"):
            self.spans[0][key] += 249_997
        self.assertEqual(check_schedule(witness, self.spans, self.limits)["max_error_ns"], 250_000)
        for key in ("ros2.timer.start_delay_ns", "ros2.timer.release_to_finish_ns"):
            self.spans[0][key] += 1
        with self.assertRaisesRegex(ValueError, "independent release"):
            check_schedule(witness, self.spans, self.limits)
