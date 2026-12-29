// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <memory>
#include <string>
#include <thread>

#ifdef _WIN32
#include <process.h>
#else
#include <unistd.h>
#endif

#include "dispatch_witness.hpp"
#include "reset_witness.hpp"
#include "rclcpp/rclcpp.hpp"
#include "rclcpp_components/register_node_macro.hpp"
#include "std_srvs/srv/trigger.hpp"

namespace wheel {
namespace {
using Trigger = std_srvs::srv::Trigger;
using StockTimer = rclcpp::WallTimer<rclcpp::VoidCallbackType>;
using StockService = rclcpp::Service<Trigger>;
using namespace std::chrono_literals;

std::int64_t process_id() {
#ifdef _WIN32
  return ::_getpid();
#else
  return ::getpid();
#endif
}

struct HandlerWitness {
  timing::Ledger ledger;
  unsigned dispatches = 0;

  void entered() {
    timing::HandlerScope::observed(ledger);
    ++dispatches;
  }

  std::string line(const char *kind, unsigned calls) const {
    return std::string(kind) + " pid=" + std::to_string(process_id()) +
      " dispatches=" + std::to_string(dispatches) + " callables=" + std::to_string(calls) +
      ledger.fields();
  }
};

class ProbeTimer final : public StockTimer {
public:
  using StockTimer::StockTimer;
  HandlerWitness witness;

  void execute_callback(const std::shared_ptr<void> &data) override {
    timing::HandlerScope scope;
    witness.entered();
    // Deliberate work in the virtual handler, outside the measured user callable.
    std::this_thread::sleep_for(3ms);
    StockTimer::execute_callback(data);
  }
};

class ProbeService final : public StockService {
public:
  using StockService::StockService;
  HandlerWitness witness;

  void handle_request(const std::shared_ptr<rmw_request_id_t> &header,
                      const std::shared_ptr<void> &request) override {
    timing::HandlerScope scope;
    witness.entered();
    std::this_thread::sleep_for(6ms);
    // Stock code invokes the registered callable and sends its actual ROS response.
    StockService::handle_request(header, request);
  }
};
}  // namespace

class BoundaryProbe : public rclcpp::Node {
public:
  explicit BoundaryProbe(const rclcpp::NodeOptions &options) : Node("wheel_boundary_probe", options) {
    // All control services, timer, and probe service use the same default mutually
    // exclusive callback group so witness reads see only completed dispatches.
    timer_ = std::make_shared<ProbeTimer>(
      std::chrono::milliseconds(40), rclcpp::VoidCallbackType([this]() {
        timing::HandlerScope::user_called();
        if (++timer_calls_ == 6) timer_->cancel();
      }), get_node_base_interface()->get_context(), false);
    auto *clock = timer_->get_clock()->get_clock_handle();
    if (!clock || clock->type != RCL_STEADY_TIME) {
      throw std::logic_error("boundary probe requires a steady wall timer");
    }
    timing::ResetWitness<>::install(*clock);
    get_node_timers_interface()->add_timer(timer_, nullptr);

    rclcpp::AnyServiceCallback<Trigger> probe_callback;
    probe_callback.set([this](Trigger::Request::SharedPtr, Trigger::Response::SharedPtr reply) {
      timing::HandlerScope::user_called();
      ++service_calls_;
      reply->success = armed_ && service_calls_ <= 6;
      reply->message = std::to_string(service_calls_);
    });
    auto service_options = rcl_service_get_default_options();
    service_options.qos = rclcpp::ServicesQoS().get_rmw_qos_profile();
    probe_ = std::make_shared<ProbeService>(get_node_base_interface()->get_shared_rcl_node_handle(),
                                           "/wheel/probe_service", probe_callback, service_options);
    get_node_services_interface()->add_service(probe_, nullptr);

    arm_ = create_service<Trigger>("/wheel/probe_arm",
      [this](Trigger::Request::SharedPtr, Trigger::Response::SharedPtr reply) {
        if (armed_) {
          reply->message = "already armed";
          return;
        }
        // RCL wakes the executor after sampling the reset epoch. Preserve the
        // whole call and the independent bracket around its sole clock read.
        reset_witness_.reset(*timer_);
        if (std::getenv("ROSKVA_TEST_STALL_ARM")) {
          // This service and the timer share a mutually exclusive group.
          // Keep the group busy until the first timer is at least 12 ms late.
          std::this_thread::sleep_for(52ms);
        }
        armed_ = true;
        reply->success = true;
        reply->message = "armed";
      });
    witness_ = create_service<Trigger>("/wheel/probe_witness",
      [this](Trigger::Request::SharedPtr, Trigger::Response::SharedPtr reply) {
        reply->success = true;
        reply->message = timer_->witness.line("timer", timer_calls_) +
          reset_witness_.fields() + "\n" +
          probe_->witness.line("service", service_calls_);
      });
  }

private:
  unsigned timer_calls_ = 0;
  timing::ResetWitness<> reset_witness_;
  unsigned service_calls_ = 0;
  bool armed_ = false;
  std::shared_ptr<ProbeTimer> timer_;
  std::shared_ptr<ProbeService> probe_;
  StockService::SharedPtr arm_, witness_;
};
}  // namespace wheel

RCLCPP_COMPONENTS_REGISTER_NODE(wheel::BoundaryProbe)
