// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
// Exercise the actual fixture observer with a deterministic clock and no ROS.
#include "../wheel_components/src/reset_witness.hpp"

#include <cassert>
#include <iostream>
#include <thread>

namespace {
using wheel::timing::Ns;
// A slow conversion must not widen the boundary's three-read bracket.
struct SlowStamp {
  std::int64_t value;
  Ns time_since_epoch() const {
    elapsed += 100'000;
    return Ns(value);
  }
  inline static std::int64_t elapsed = 0;
};
struct Monotonic {
  static SlowStamp now() { return {++SlowStamp::elapsed}; }
};
struct Unix {
  static SlowStamp now() { return {1'000'000 + ++SlowStamp::elapsed}; }
};

struct Clock {
  inline static thread_local std::int64_t time = 49'999'980;
  static auto now() { return std::chrono::time_point<Clock, Ns>(Ns(time)); }
};
using Witness = wheel::timing::ResetWitness<Clock>;

int read_clock(void *data, std::int64_t *stamp) {
  const auto status = *static_cast<int *>(data);
  *stamp = ++Clock::time;
  ++Clock::time;
  return status;
}

struct Timer {
  int (*get_now)(void *, std::int64_t *) = read_clock;
  int status = 0;
  void reset() {
    Clock::time += 19;
    std::int64_t stamp = 0;
    const auto result = get_now(&status, &stamp);
    assert(result == status && stamp == 50'000'000);
    // Concurrent polling must neither replace the clock observation nor
    // register another reset. The stock reader still gets its data pointer.
    std::thread poll([this] {
      std::int64_t stamp = 0;
      int error = 42;
      const auto result = get_now(&error, &stamp);
      assert(result == error && stamp == 49'999'981);
    });
    poll.join();
    Clock::time += 276'817;  // Slow guard notification after the read.
  }
};
}  // namespace

int main() {
  const auto anchor = wheel::timing::anchor<Monotonic, Unix>();
  assert(anchor.before == 1 && anchor.unix_ns == 1'000'002 && anchor.after == 3);
  using wheel::timing::HandlerScope;
  wheel::timing::Ledger outer, skipped;
  {
    HandlerScope parent;
    HandlerScope::observed(outer);
    {
      HandlerScope child;
      HandlerScope::observed(skipped);
    }
    { HandlerScope unobserved; }
    HandlerScope::user_called();
  }
  for (const auto *ledger : {&outer, &skipped}) {
    const auto fields = ledger->fields();
    assert(std::count(fields.begin(), fields.end(), ',') == 6);
    assert(fields.back() == (ledger == &outer ? '1' : '0'));
  }
  Timer timer;
  Witness::install(timer);
  struct FailingTimer {
    void reset() { throw std::runtime_error("reset failed"); }
  } failing;
  try {
    Witness aborted;
    aborted.reset(failing);
    return 1;
  } catch (const std::runtime_error &) {
    // A throwing reset must leave no observation active on this thread.
  }
  Witness probe;
  probe.reset(timer);
  const auto measured = probe.fields();
  std::int64_t stamp = 0;
  const auto result = timer.get_now(&timer.status, &stamp);
  assert(result == 0);
  assert(probe.fields() == measured);
  std::cout << measured << '\n';
}
