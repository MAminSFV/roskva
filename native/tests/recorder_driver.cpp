// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
#include "../../adapters/rclcpp/callback_recorder.hpp"
#include <chrono>
#include <cstdio>
#include <stdexcept>
#include <thread>

int main() {
  roskva_native::prepare();
  if (!roskva_native::enabled()) return 2;
  auto owner = std::make_shared<int>(1);
  {
    roskva_native::Dispatch delivery("subscription", "/wheel/ticks", "intra", owner);
    std::this_thread::sleep_for(std::chrono::milliseconds(5));
  }
  {
    auto other = std::make_shared<int>(2);
    roskva_native::Dispatch second("subscription", "/wheel/ticks", "intra", other);
  }
  try {
    roskva_native::Dispatch failing("service", "/wheel/step", "rmw");
    throw std::runtime_error("fixture");
  } catch (const std::runtime_error &) {}
  // Stay alive until the receiver confirms the records by ending stdin.
  std::getchar();
}
