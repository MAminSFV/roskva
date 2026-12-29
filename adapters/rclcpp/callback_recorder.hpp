// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
// Private header compiled into the qualified rclcpp build.
#pragma once

#include <chrono>
#include <cstdint>
#include <exception>
#include <memory>

namespace roskva_native {

void prepare() noexcept;
bool enabled() noexcept;

class Dispatch {
public:
  Dispatch(const char *kind, const char *entity, const char *delivery,
           std::weak_ptr<const void> owner = {}, std::int64_t release_ns = -1) noexcept;
  ~Dispatch() noexcept;
  Dispatch(const Dispatch &) = delete;
  Dispatch &operator=(const Dispatch &) = delete;

private:
  const char *kind_;
  const char *entity_;  // The caller keeps the owning entity alive through scope exit.
  const char *delivery_;
  std::weak_ptr<const void> owner_;
  bool recording_;
  std::int64_t release_ns_;
  std::chrono::steady_clock::time_point start_{};
  std::int64_t wall_ns_{};
  int exceptions_{};
};

}  // namespace roskva_native
