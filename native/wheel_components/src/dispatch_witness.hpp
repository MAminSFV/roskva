// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
// The toy wheel has one mutually exclusive callback group per controller.
#pragma once

#include <algorithm>
#include <array>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <string>

namespace wheel::timing {
using Steady = std::chrono::steady_clock;
using System = std::chrono::system_clock;
using Ns = std::chrono::nanoseconds;

template<class Clock>
inline std::int64_t now_ns() noexcept {
  return std::chrono::duration_cast<Ns>(Clock::now().time_since_epoch()).count();
}

struct Anchor {
  std::int64_t before, unix_ns, after;
};

template<class Monotonic = Steady, class Wall = System>
inline Anchor anchor() noexcept {
  // Keep conversions outside the clock bracket. A pause between the actual
  // samples is still visible to the scorer, including on the first dispatch.
  const auto before = Monotonic::now();
  const auto wall = Wall::now();
  const auto after = Monotonic::now();
  return {std::chrono::duration_cast<Ns>(before.time_since_epoch()).count(),
          std::chrono::duration_cast<Ns>(wall.time_since_epoch()).count(),
          std::chrono::duration_cast<Ns>(after.time_since_epoch()).count()};
}

struct Row {
  Anchor entry;
  Anchor exit;
  unsigned calls;
};

class Ledger {
public:
  Ledger() {
    std::array<std::int64_t, 256> steady_reads{}, full_reads{};
    for (std::size_t i = 0; i < steady_reads.size(); ++i) {
      const auto before = now_ns<Steady>();
      steady_reads[i] = now_ns<Steady>() - before;
      const auto stamp = anchor();
      full_reads[i] = stamp.after - stamp.before;
    }
    std::sort(steady_reads.begin(), steady_reads.end());
    std::sort(full_reads.begin(), full_reads.end());
    // Nearest-rank 99th percentile among 256 ordered observations.
    steady_read_p99_ = steady_reads[253];
    anchor_read_p99_ = full_reads[253];
  }

  void finish(const Anchor &entry, unsigned calls) noexcept {
    if (count_ == rows_.size()) return;
    auto &row = rows_[count_++];
    row.entry = entry;
    row.calls = calls;
    // Include the witness bookkeeping in the independently timed handler.
    // Only the final stamp and return remain before the outer recorder stops.
    row.exit = anchor();
  }

  std::string fields() const {
    const auto res = std::chrono::ceil<Ns>(Steady::duration(1)).count();
    const auto sys_res = std::chrono::ceil<Ns>(System::duration(1)).count();
    std::string out = " steady_resolution_ns=" + std::to_string(res) +
      " system_resolution_ns=" + std::to_string(sys_res) +
      " steady_read_p99_ns=" + std::to_string(steady_read_p99_) +
      " anchor_read_p99_ns=" + std::to_string(anchor_read_p99_) + " boundary_rows=";
    for (std::size_t i = 0; i < count_; ++i) {
      const auto &row = rows_[i];
      if (i) out += '|';
      out += std::to_string(row.entry.before) + ',' + std::to_string(row.entry.unix_ns) + ',' +
             std::to_string(row.entry.after) + ',' + std::to_string(row.exit.before) + ',' +
             std::to_string(row.exit.unix_ns) + ',' + std::to_string(row.exit.after) + ',' +
             std::to_string(row.calls);
    }
    return out;
  }

private:
  std::array<Row, 6> rows_{};
  std::size_t count_ = 0;
  std::int64_t steady_read_p99_ = 0;
  std::int64_t anchor_read_p99_ = 0;
};

// The stock statistics hook identifies the controller actually handling the message,
// also when the user callback is disabled. Unobserved boundaries produce no row.
class HandlerScope {
public:
  HandlerScope() noexcept : entry_(anchor()), parent_(active_) { active_ = this; }
  ~HandlerScope() noexcept {
    active_ = parent_;
    if (destination_) destination_->finish(entry_, calls_);
  }
  HandlerScope(const HandlerScope &) = delete;
  HandlerScope &operator=(const HandlerScope &) = delete;

  static void user_called() noexcept {
    if (active_) ++active_->calls_;
  }
  static void observed(Ledger &ledger) noexcept {
    if (active_) active_->destination_ = &ledger;
  }

private:
  Anchor entry_;
  HandlerScope *parent_;
  Ledger *destination_ = nullptr;
  unsigned calls_ = 0;
  inline static thread_local HandlerScope *active_ = nullptr;
};
}  // namespace wheel::timing
