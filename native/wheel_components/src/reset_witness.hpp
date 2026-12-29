// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
// Observe the stock timer's clock read, independently of the executor's schedule.
#pragma once

#include <stdexcept>
#include "dispatch_witness.hpp"

namespace wheel::timing {
template<class Clock = Steady>
class ResetWitness {
public:
  // Install once on the WallTimer's private steady clock before registering it
  // with the node. Retain the stock reader and its original data argument. The
  // clock never holds a pointer to the witness, even after the node goes away.
  template<class Handle>
  static void install(Handle &clock) {
    static const auto read = clock.get_now;
    if (!read || clock.get_now != read) {
      throw std::logic_error("unexpected steady clock reader");
    }
    clock.get_now = [](void *data, auto *stamp) {
      auto *probe = active_;
      if (!probe) return read(data, stamp);
      const auto before = now_ns<Clock>();
      const auto result = read(data, stamp);
      const auto after = now_ns<Clock>();
      ++probe->reads_;
      probe->clock_before_ = before;
      probe->clock_after_ = after;
      probe->clock_stamp_ = result == 0 && stamp ? *stamp : 0;
      return result;
    };
  }

  template<class Timer>
  void reset(Timer &timer) {
    if (active_ || before_) throw std::logic_error("expected one timer reset");
    // The executor can poll the same timer from another thread. Only observe
    // the synchronous reset call, and disarm even if reset throws.
    struct Disarm {
      ~Disarm() { active_ = nullptr; }
    } disarm;
    active_ = this;
    before_ = now_ns<Clock>();
    timer.reset();
    after_ = now_ns<Clock>();
  }

  std::string fields() const {
    return " reset_before_ns=" + std::to_string(before_) +
      " reset_after_ns=" + std::to_string(after_) +
      " reset_clock_reads=" + std::to_string(reads_) +
      " reset_clock_before_ns=" + std::to_string(clock_before_) +
      " reset_clock_ns=" + std::to_string(clock_stamp_) +
      " reset_clock_after_ns=" + std::to_string(clock_after_);
  }

private:
  inline static thread_local ResetWitness *active_ = nullptr;
  unsigned reads_ = 0;
  std::int64_t before_ = 0, after_ = 0;
  std::int64_t clock_before_ = 0, clock_stamp_ = 0, clock_after_ = 0;
};
}  // namespace wheel::timing
