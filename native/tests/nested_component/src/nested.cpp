// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
#include <array>
#include <atomic>
#include <chrono>
#include <cstdint>
#include <memory>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>

#ifdef _WIN32
#include <process.h>
#else
#include <unistd.h>
#endif

#include "dispatch_witness.hpp"
#include "rclcpp/rclcpp.hpp"
#include "rclcpp_components/register_node_macro.hpp"
#include "std_srvs/srv/trigger.hpp"

namespace wheel {
namespace {
using Trigger = std_srvs::srv::Trigger;
using StockService = rclcpp::Service<Trigger>;
using StockTimer = rclcpp::WallTimer<rclcpp::VoidCallbackType>;
using namespace std::chrono_literals;

unsigned thread_number() noexcept {
  static std::atomic<unsigned> next{1};
  thread_local const auto number = next.fetch_add(1, std::memory_order_relaxed);
  return number;
}

int process_id() noexcept {
#ifdef _WIN32
  return ::_getpid();
#else
  return ::getpid();
#endif
}

class WheelFault final : public std::runtime_error {
public:
  WheelFault() : std::runtime_error("nested wheel fault") {}
};

struct Step {
  unsigned number = 0;
  timing::Row outer{}, inner{};
  unsigned outer_thread = 0, inner_thread = 0;
  std::string caught_type, caught_message, reply;
};

class Interval {
public:
  Interval(timing::Row &row, timing::Anchor start) noexcept : row_(row) {
    row_.entry = start;
  }
  ~Interval() noexcept { row_.exit = timing::anchor(); }
  Interval(const Interval &) = delete;
  Interval &operator=(const Interval &) = delete;

private:
  timing::Row &row_;
};

class NestedService final : public StockService {
public:
  using StockService::StockService;
  std::array<Step, 3> rows{};
  std::size_t count = 0;
  Step *active = nullptr;

  void handle_request(const std::shared_ptr<rmw_request_id_t> &header,
                      const std::shared_ptr<void> &request) override {
    const auto start = timing::anchor();
    if (count == rows.size()) {
      StockService::handle_request(header, request);
      return;
    }
    auto &step = rows[count++];
    step.number = static_cast<unsigned>(count);
    step.outer_thread = thread_number();
    active = &step;
    struct Clear {
      Step *&ptr;
      ~Clear() { ptr = nullptr; }
    } clear{active};
    Interval duration(step.outer, start);
    StockService::handle_request(header, request);
  }
};

class NestedTimer final : public StockTimer {
public:
  using StockTimer::StockTimer;
  Step *const *outer = nullptr;

  void execute_callback(const std::shared_ptr<void> &data) override {
    const auto start = timing::anchor();
    if (!outer || !*outer) throw std::logic_error("timer dispatched outside nested step");
    auto &step = **outer;
    step.inner_thread = thread_number();
    Interval duration(step.inner, start);
    StockTimer::execute_callback(data);
  }
};

void write_row(std::ostream &out, const timing::Row &row) {
  out << '[' << row.entry.before << ',' << row.entry.unix_ns << ',' << row.entry.after << ','
      << row.exit.before << ',' << row.exit.unix_ns << ',' << row.exit.after << ',' << row.calls << ']';
}

std::string clock_json() {
  // Use the same calibrated reads as the reference virtual-handler trial.
  const timing::Ledger calibration;
  std::istringstream fields(calibration.fields());
  std::ostringstream out;
  out << '{';
  std::string field;
  bool first = true;
  while (fields >> field && field != "boundary_rows=") {
    auto split = field.find('=');
    if (!first) out << ',';
    out << '"' << field.substr(0,split) << "\":" << std::stoll(field.substr(split+1));
    first = false;
  }
  out << '}';
  return out.str();
}
}  // namespace

class NestedProbe : public rclcpp::Node {
public:
  explicit NestedProbe(const rclcpp::NodeOptions &options)
  : Node("wheel_nested_probe", options), calibration_(clock_json()) {
    rclcpp::AnyServiceCallback<Trigger> callback;
    callback.set([this](Trigger::Request::SharedPtr, Trigger::Response::SharedPtr response) {
      perform_step(*response);
    });
    auto service_options = rcl_service_get_default_options();
    service_options.qos = rclcpp::ServicesQoS().get_rmw_qos_profile();
    service_ = std::make_shared<NestedService>(get_node_base_interface()->get_shared_rcl_node_handle(),
                                               "/wheel/nested_step", callback, service_options);
    get_node_services_interface()->add_service(service_, nullptr);

    timer_ = std::make_shared<NestedTimer>(1ms, rclcpp::VoidCallbackType([this]() {
      auto &step = *service_->active;
      ++step.inner.calls;
      timer_->cancel();
      std::this_thread::sleep_for(3ms);
      if (step.number == 2) throw WheelFault();
    }), get_node_base_interface()->get_context(), false);
    timer_->outer = &service_->active;
    // The component manager must never own this timer's callback group.
    group_ = create_callback_group(rclcpp::CallbackGroupType::Reentrant, false);
    get_node_timers_interface()->add_timer(timer_, group_);
    rclcpp::ExecutorOptions inner_options;
    inner_options.context = get_node_base_interface()->get_context();
    inner_ = std::make_unique<rclcpp::executors::SingleThreadedExecutor>(inner_options);
    inner_->add_callback_group(group_, get_node_base_interface());

    witness_ = create_service<Trigger>("/wheel/nested_witness",
      [this](Trigger::Request::SharedPtr, Trigger::Response::SharedPtr response) {
        response->success = true;
        response->message = witness_json();
      });
  }

private:
  void perform_step(Trigger::Response &response) {
    // Mutually exclusive outer group also serializes witness reads with completion
    // of the virtual service handler, after the stock response has been sent.
    if (!service_->active) {
      response.success = false;
      response.message = "three steps already completed";
      return;
    }
    auto &step = *service_->active;
    ++step.outer.calls;
    std::this_thread::sleep_for(2ms);
    timer_->reset();
    const auto deadline = timing::Steady::now() + 2s;
    try {
      // Executor discovery/notify guards may wake spin_once without handling the timer.
      while (!step.inner.calls && timing::Steady::now() < deadline) inner_->spin_once(20ms);
    } catch (const WheelFault &error) {
      step.caught_type = "WheelFault";
      step.caught_message = error.what();
    }
    std::this_thread::sleep_for(2ms);
    response.success = step.inner.calls == 1 && (step.number == 2) == !step.caught_type.empty();
    step.reply = std::to_string(step.number) + (step.caught_type.empty() ? ":ok" : ":caught");
    response.message = step.reply;
  }

  std::string witness_json() const {
    std::ostringstream out;
    out << "{\"pid\":" << process_id() << ",\"calibration\":" << calibration_ << ",\"steps\":[";
    for (std::size_t i = 0; i < service_->count; ++i) {
      const auto &s = service_->rows[i];
      if (i) out << ',';
      out << "{\"step\":" << s.number << ",\"outer\":";
      write_row(out,s.outer);
      out << ",\"inner\":";
      write_row(out,s.inner);
      // Strings originate only from the fixed WheelFault and numeric step replies.
      out << ",\"outer_thread\":" << s.outer_thread << ",\"inner_thread\":" << s.inner_thread
          << ",\"caught_type\":\"" << s.caught_type << "\",\"caught_message\":\"" << s.caught_message
          << "\",\"reply\":\"" << s.reply << "\"}";
    }
    out << "]}";
    return out.str();
  }

  std::string calibration_;
  std::shared_ptr<NestedService> service_;
  std::shared_ptr<NestedTimer> timer_;
  rclcpp::CallbackGroup::SharedPtr group_;
  std::unique_ptr<rclcpp::executors::SingleThreadedExecutor> inner_;
  StockService::SharedPtr witness_;
};
}  // namespace wheel

RCLCPP_COMPONENTS_REGISTER_NODE(wheel::NestedProbe)
