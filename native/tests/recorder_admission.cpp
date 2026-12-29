// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
// Compile the actual recorder in this translation unit to exercise its private
// admission boundary without substituting mocks or starting its socket worker.
#include "../../adapters/rclcpp/callback_recorder.cpp"
#include <algorithm>
#include <iostream>
#include <vector>

using namespace roskva_native;

struct StartGate {
  std::atomic<int> arrived{0};
  std::atomic<unsigned> generation{0};
  void wait(int participants) {
    const unsigned before = generation.load();
    if (arrived.fetch_add(1) + 1 == participants) {
      arrived.store(0);
      generation.fetch_add(1);
    } else {
      while (generation.load() == before) std::this_thread::yield();
    }
  }
};

static void trial(Recorder &queue, int round, int producers, int per_producer) {
  StartGate gate;
  std::vector<std::thread> threads;
  std::array<std::shared_ptr<int>, 2> owners = {std::make_shared<int>(0), std::make_shared<int>(1)};
  for (int i = 0; i < producers; ++i) {
    threads.emplace_back([&, i]() {
      for (int j = 0; j < per_producer; ++j) {
        Record record{};
        record.kind = "service";
        record.delivery = "rmw";
        std::snprintf(record.entity, sizeof(record.entity), "/robot/%d", i);
        record.owner = owners[i];
        record.duration_ns = j;
        record.wall_ns = i + 1;
        // Align both producers at each admission. Only producers touch the queue.
        gate.wait(producers);
        queue.append(record);
      }
    });
  }
  for (auto &thread : threads) thread.join();
  std::array<std::vector<int>, 2> admitted;
  Record record{};
  bool valid = true;
  while (queue.pop(record)) {
    int i = int(record.wall_ns)-1;
    if (i < 0 || i >= producers) { valid = false; continue; }
    auto &rows = admitted[i];
    const auto j = int(record.duration_ns);
    valid &= j >= 0 && j < per_producer && (rows.empty() || rows.back() < j)
      && std::strcmp(record.kind, "service") == 0 && std::strcmp(record.delivery, "rmw") == 0
      && std::string(record.entity) == "/robot/" + std::to_string(i) && record.owner.lock() == owners[i];
    rows.push_back(j);
  }
  const auto dropped = queue.dropped.exchange(0);
  std::cout << "{\"round\":" << round << ",\"producers\":" << producers << ",\"per_producer\":"
    << per_producer << ",\"offered\":" << producers * per_producer << ",\"admitted\":"
    << admitted[0].size() + admitted[1].size() << ",\"dropped\":" << dropped
    << ",\"ordered_and_intact\":" << (valid ? "true" : "false") << ",\"ordinals\":[";
  for (int i = 0; i < producers; ++i) {
    if (i) std::cout << ',';
    std::cout << '[';
    for (std::size_t j = 0; j < admitted[i].size(); ++j) {
      if (j) std::cout << ',';
      std::cout << admitted[i][j];
    }
    std::cout << ']';
  }
  std::cout << "]}\n";
}

int main() {
  Recorder queue;
  trial(queue, 0, 1, 384);
  for (int round = 1; round <= 16; ++round) trial(queue, round, 2, 192);
  trial(queue, 17, 2, 320);
  trial(queue, 18, 2, 192);
}
