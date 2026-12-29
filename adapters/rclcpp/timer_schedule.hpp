// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
// Only compiled into the private Lyrical executor. TimerBase::call returns
// opaque data, including for user-defined timers. Never cast that data.
#pragma once
#include "callback_recorder.hpp"
#include "rclcpp/timer.hpp"
#include "rcl/timer.h"

namespace roskva_native {
namespace {
// Stock single- and multi-threaded executors take and dispatch on the same
// worker. Require the same owner and data pointer before using its schedule.
struct PendingTimer {
  std::weak_ptr<void> data;
  const rclcpp::TimerBase *timer = nullptr;
  int64_t due = 0;
};
thread_local PendingTimer pending_timer;

bool compatible_clock(rcl_clock_t *clock, int64_t due) noexcept {
  // A steady ROS clock need not have the C++ steady_clock epoch. Only accept
  // a reading bracketed by the clock that will time the actual dispatch.
  using namespace std::chrono;
  int64_t now = 0;
  const auto before = duration_cast<nanoseconds>(steady_clock::now().time_since_epoch()).count();
  if (rcl_clock_get_now(clock, &now) != RCL_RET_OK) return false;
  const auto after = duration_cast<nanoseconds>(steady_clock::now().time_since_epoch()).count();
  return before <= now && now <= after && due <= now;
}

std::shared_ptr<void> take_timer(const rclcpp::TimerBase::SharedPtr &timer) {
  if (!enabled()) return timer->call();
  pending_timer = {};
  auto handle = timer->get_timer_handle();
  rcl_clock_t *clock = nullptr;
  int64_t due = 0, period = 0;
  const bool eligible = handle && rcl_timer_clock(handle.get(), &clock) == RCL_RET_OK &&
    clock && clock->type == RCL_STEADY_TIME &&
    rcl_timer_get_period(handle.get(), &period) == RCL_RET_OK && period > 0 &&
    rcl_timer_get_next_call_time(handle.get(), &due) == RCL_RET_OK && due > 0 &&
    compatible_clock(clock, due);
  auto data = timer->call();
  int64_t next = 0;
  // Omit ambiguous advances (including skipped periods and resets).
  if (eligible && data && rcl_timer_get_next_call_time(handle.get(), &next) == RCL_RET_OK &&
      next > due && next - due == period) {
    pending_timer = {data, timer.get(), due};
  }
  return data;
}

int64_t dispatch_release(const rclcpp::TimerBase::SharedPtr &timer,
                         const std::shared_ptr<void> &data) noexcept {
  auto pending = std::move(pending_timer);
  pending_timer = {};
  if (pending.timer != timer.get() || pending.data.owner_before(data) ||
      data.owner_before(pending.data) || pending.data.lock().get() != data.get()) return -1;
  return pending.due;
}
}  // namespace
}  // namespace roskva_native
