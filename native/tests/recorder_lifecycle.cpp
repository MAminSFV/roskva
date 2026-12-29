// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
// Build the production queue into this test so entry and exit can be bracketed
// independently, without ROS, the serializer or another thread in that check.
#include "../../adapters/rclcpp/callback_recorder.cpp"
#include <limits>

using namespace roskva_native;

static std::int64_t steady_ns() {
  return std::chrono::duration_cast<std::chrono::nanoseconds>(
    std::chrono::steady_clock::now().time_since_epoch()).count();
}

static void check_timer() {
  auto &sink = recorder();
  sink.active.store(true);
  // A timer taken 1 ms late, with another 12 ms lost before entering dispatch.
  // Use a synthetic past release so the outcome is independent of sleep jitter.
  const auto take_ns = steady_ns() - 12'000'000;
  const auto release_ns = take_ns - 1'000'000;
  const auto before = steady_ns();
  std::int64_t entered, leaving;
  {
    Dispatch timer("timer", "", "local", {}, release_ns);
    entered = steady_ns();
    leaving = steady_ns();
  }
  const auto after = steady_ns();
  Record r{};
  if (!sink.pop(r)) throw std::runtime_error("no timer record");
  const auto entry = release_ns + r.delay_ns;
  const auto finish = entry + r.duration_ns;
  if (entry < before || entry > entered || finish < leaving || finish > after ||
      r.delay_ns + r.duration_ns <= 10'000'000)
    throw std::runtime_error("timer missed pre-entry delay or split dispatch timestamps");
  { Dispatch timer("timer", "", "local", {}, std::numeric_limits<std::int64_t>::max()); }
  if (!sink.pop(r) || r.delay_ns != -1) throw std::runtime_error("accepted future release");
}

int main(int argc, char **argv) {
  if (argc == 1) {
    check_timer();
    return 0;
  }
  prepare();
  if (!enabled()) return 2;
  for (int i = 0; i < std::atoi(argv[1]); ++i) {
    Dispatch timer("timer", "", "local");
  }
  // Do not wait for the receiver. Exercise the recorder's real destructor.
}
