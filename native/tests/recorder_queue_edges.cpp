// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
// Exercise reservation/publication interleavings in the real private recorder.
#include "../../adapters/rclcpp/callback_recorder.cpp"
#include <iostream>
#include <limits>

using namespace roskva_native;

static void require(bool ok, const char *why) {
  if (!ok) throw std::runtime_error(why);
}

static Record item(int writer, std::int64_t ordinal, const std::shared_ptr<int> &owner) {
  Record record{};
  record.kind = "timer";
  record.delivery = "local";
  record.wall_ns = writer;
  record.duration_ns = ordinal;
  record.owner = owner;
  return record;
}

static void wrap_and_delay() {
  Recorder queue;
  auto owner = std::make_shared<int>();
  // Position an empty ring immediately before the unsigned ticket counter wraps.
  const auto near_wrap = std::numeric_limits<std::uint32_t>::max() / Recorder::ticket_step - 1;
  queue.admission.store(near_wrap * Recorder::ticket_step);
  queue.first = near_wrap % Recorder::capacity;
  std::uint32_t held;
  require(queue.reserve(held), "cannot reserve the delayed first ticket");
  for (std::uint32_t i = 1; i < Recorder::capacity; ++i) queue.append(item(0, i, owner));
  queue.append(item(0, -1, owner));
  Record out{};
  require(queue.dropped.load() == 1, "overload must include the unpublished reservation");
  require(!queue.pop(out), "a later ticket overtook an unpublished completion");
  queue.publish(held, item(0, 0, owner));
  for (std::uint32_t i = 0; i < Recorder::capacity; ++i) {
    require(queue.pop(out) && out.duration_ns == i && out.owner.lock() == owner, "wrap or FIFO mismatch");
  }
  require(!queue.pop(out), "duplicate completion");
  queue.append(item(0, 42, owner));
  require(queue.pop(out) && out.duration_ns == 42, "freed slot not reusable");
  std::cout << "{\"case\":\"wrap_delayed\",\"reserved\":512,\"overtakes\":0,\"full_drops\":1,\"reused\":true}\n";
}

static void concurrent_drain() {
  Recorder queue;
  constexpr int per_writer = 50000;
  std::array<std::shared_ptr<int>, 2> owners = {std::make_shared<int>(), std::make_shared<int>()};
  std::atomic<int> done{0};
  std::atomic<int> ready{0};
  std::atomic<bool> start{false};
  std::array<std::thread, 2> writers;
  for (int i = 0; i < 2; ++i) {
    writers[i] = std::thread([&, i]() {
      // Admit a witness for each producer while the queue has room. Under
      // overload the queue may legitimately drop every later offer from one.
      queue.append(item(i, 0, owners[i]));
      ready.fetch_add(1);
      while (!start.load()) std::this_thread::yield();
      for (int j = 1; j < per_writer; ++j) queue.append(item(i, j, owners[i]));
      done.fetch_add(1);
    });
  }
  std::array<std::int64_t, 2> last = {-1,-1};
  unsigned admitted = 0;
  Record out{};
  auto consume = [&]() {
    if (!queue.pop(out)) return false;
    const auto i = out.wall_ns;
    require(i >= 0 && i < 2 && out.owner.lock() == owners[i], "concurrent drain changed ownership");
    if (last[i] == -1) require(out.duration_ns == 0, "lost initial producer witness");
    require(last[i] < out.duration_ns && out.duration_ns < per_writer, "concurrent drain reordered a producer");
    last[i] = out.duration_ns;
    ++admitted;
    return true;
  };
  while (ready.load() < 2) std::this_thread::yield();
  start.store(true);
  while (done.load() < 2) {
    if (!consume()) std::this_thread::yield();
  }
  for (auto &thread : writers) thread.join();
  while (consume()) {}
  auto dropped = queue.dropped.load();
  require(admitted > 0 && admitted + dropped == 2 * per_writer, "broken concurrent conservation");
  require(last[0] >= 0 && last[1] >= 0, "missing producer");
  std::cout << "{\"case\":\"concurrent_drain\",\"offered\":" << 2*per_writer
            << ",\"admitted\":" << admitted << ",\"dropped\":" << dropped
            << ",\"ordered_and_intact\":true}\n";
}

int main() {
  wrap_and_delay();
  concurrent_drain();
}
