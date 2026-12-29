// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
#include <chrono>
#include <cstdint>
#include <memory>
#include <string>
#include <thread>
#include <type_traits>

#include "rclcpp/rclcpp.hpp"
#include "rclcpp_components/register_node_macro.hpp"
#include "rclcpp/subscription_factory.hpp"
#include "rclcpp/topic_statistics/subscription_topic_statistics.hpp"
#include "statistics_msgs/msg/metrics_message.hpp"
#include "std_msgs/msg/int64.hpp"
#include "std_srvs/srv/set_bool.hpp"
#include "std_srvs/srv/trigger.hpp"
#include "dispatch_witness.hpp"

namespace wheel {
using WireTick = std_msgs::msg::Int64;
struct Tick { std::int64_t data; };
using Trigger = std_srvs::srv::Trigger;
using SetBool = std_srvs::srv::SetBool;
}  // namespace wheel

// The public ROS type-adapter API gives the fixture its own C++ waitable type
// while preserving the stock allocator and the std_msgs/Int64 wire interface.
template<>
struct rclcpp::TypeAdapter<wheel::Tick, wheel::WireTick> {
  using is_specialized = std::true_type;
  using custom_type = wheel::Tick;
  using ros_message_type = wheel::WireTick;
  static void convert_to_ros_message(const custom_type &in, ros_message_type &out) { out.data = in.data; }
  static void convert_to_custom(const ros_message_type &in, custom_type &out) { out.data = in.data; }
};

namespace wheel {
using AdaptedTick = rclcpp::TypeAdapter<Tick, WireTick>;
using StockHandler = rclcpp::Subscription<AdaptedTick>;
using StockMemory = StockHandler::MessageMemoryStrategyType;
static_assert(std::is_same_v<StockHandler::SubscribedTypeAllocator, std::allocator<Tick>>);
static_assert(std::is_same_v<StockHandler::SubscribedTypeDeleter, std::default_delete<Tick>>);
using IntraHandler = rclcpp::experimental::SubscriptionIntraProcess<
  AdaptedTick, Tick, StockHandler::SubscribedTypeAllocator, StockHandler::SubscribedTypeDeleter, WireTick>;
}  // namespace wheel

// Lyrical's original execute consists solely of this execute_impl call. Only
// the toy's private message type instantiation gets the extra scope.
template<>
void wheel::IntraHandler::execute(const std::shared_ptr<void> &data) {
  wheel::timing::HandlerScope scope;
  execute_impl<wheel::Tick>(data);
}

namespace wheel {
class WheelHandler final : public StockHandler {
public:
  using StockHandler::StockHandler;
  void handle_message(std::shared_ptr<void> &message, const rclcpp::MessageInfo &info) override {
    timing::HandlerScope scope;
    StockHandler::handle_message(message, info);
  }
  void handle_loaned_message(void *message, const rclcpp::MessageInfo &info) override {
    timing::HandlerScope scope;
    StockHandler::handle_loaned_message(message, info);
  }
};

static std::int64_t controlled_delay(std::chrono::milliseconds delay) {
  const auto start = std::chrono::steady_clock::now();
  std::this_thread::sleep_for(delay);
  return std::chrono::duration_cast<std::chrono::nanoseconds>(
    std::chrono::steady_clock::now() - start).count();
}

class Source : public rclcpp::Node {
public:
  explicit Source(const rclcpp::NodeOptions &options) : Node("wheel_source", options) {
    ticks_ = create_publisher<AdaptedTick>("/wheel/ticks", 10);
    step_ = create_service<Trigger>("/wheel/step",
      [this](Trigger::Request::SharedPtr, Trigger::Response::SharedPtr response) {
        if (!ticks_->get_subscription_count() && !ticks_->get_intra_process_subscription_count()) {
          response->message = "waiting for a reader";
          return;
        }
        auto tick = std::make_unique<Tick>();
        tick->data = ++sequence_;
        response->message = std::to_string(tick->data);
        response->success = true;
        ticks_->publish(std::move(tick));
      });
  }
private:
  std::int64_t sequence_ = 0;
  rclcpp::Publisher<AdaptedTick>::SharedPtr ticks_;
  rclcpp::Service<Trigger>::SharedPtr step_;
};

// Stock rclcpp calls its statistics observer inside the handler after callback dispatch,
// including when the user callable has been disabled.
class DispatchWitness : public rclcpp::topic_statistics::SubscriptionTopicStatistics {
public:
  explicit DispatchWitness(rclcpp::Publisher<statistics_msgs::msg::MetricsMessage>::SharedPtr pub)
    : SubscriptionTopicStatistics("wheel_controller", std::move(pub)) {}
  void handle_message(const rmw_message_info_t &, const rclcpp::Time) const override {
    timing::HandlerScope::observed(ledger);
    if (++dispatches == 6) {
      skipped_handler_ns = controlled_delay(std::chrono::milliseconds(6));
    }
  }
  mutable std::uint64_t dispatches = 0;
  mutable std::int64_t skipped_handler_ns = 0;
  mutable timing::Ledger ledger;
};

class Controller : public rclcpp::Node {
public:
  explicit Controller(const rclcpp::NodeOptions &options) : Node("wheel_controller", options) {
    witness_ = std::make_shared<DispatchWitness>(
      create_publisher<statistics_msgs::msg::MetricsMessage>("/wheel/witness_stats", 10));
    rclcpp::AnySubscriptionCallback<AdaptedTick, std::allocator<void>> callback;
    callback.set([this](std::unique_ptr<Tick> tick, const rclcpp::MessageInfo &info) {
      timing::HandlerScope::user_called();
      ++received_;
      last_ = tick->data;
      intra_ = info.get_rmw_message_info().from_intra_process;
      if (last_ == 3) body_ns_ = controlled_delay(std::chrono::milliseconds(12));
    });
    // Lyrical's stock factory always constructs Subscription<MessageT, AllocatorT>.
    // Construct the fixture subtype and perform the same post-construction setup.
    rclcpp::SubscriptionFactory factory{
      [callback, witness = witness_](rclcpp::node_interfaces::NodeBaseInterface *base,
                                     const std::string &topic, const rclcpp::QoS &qos) {
        rclcpp::SubscriptionOptions options;
        auto sub = std::make_shared<WheelHandler>(
          base, rclcpp::get_message_type_support_handle<AdaptedTick>(), topic, qos, callback, options,
          StockMemory::create_default(), witness);
        sub->post_init_setup(base, qos, options);
        return sub;
      }};
    auto topics = get_node_topics_interface();
    ticks_ = topics->create_subscription("/wheel/ticks", factory, rclcpp::QoS(10));
    topics->add_subscription(ticks_, nullptr);
    timer_ = create_wall_timer(std::chrono::milliseconds(100), [this]() { ++timer_calls_; });
    enable_ = create_service<SetBool>("/wheel/enable_callback",
      [this](SetBool::Request::SharedPtr request, SetBool::Response::SharedPtr response) {
        if (request->data) ticks_->enable_callbacks();
        else ticks_->disable_callbacks();
        response->success = true;
      });
    state_ = create_service<Trigger>("/wheel/state",
      [this](Trigger::Request::SharedPtr, Trigger::Response::SharedPtr response) {
        response->success = true;
        response->message = "received=" + std::to_string(received_) +
          " last=" + std::to_string(last_) + " intra=" + (intra_ ? "true" : "false") +
          " dispatches=" + std::to_string(witness_->dispatches) +
          " body_ns=" + std::to_string(body_ns_) +
          " skipped_handler_ns=" + std::to_string(witness_->skipped_handler_ns) +
          witness_->ledger.fields() +
          " timer_calls=" + std::to_string(timer_calls_);
      });
  }
private:
  // All entities belong to the default mutually exclusive callback group.
  std::int64_t received_ = 0, last_ = 0, timer_calls_ = 0;
  std::int64_t body_ns_ = 0;
  bool intra_ = false;
  std::shared_ptr<DispatchWitness> witness_;
  rclcpp::SubscriptionBase::SharedPtr ticks_;
  rclcpp::TimerBase::SharedPtr timer_;
  rclcpp::Service<Trigger>::SharedPtr state_;
  rclcpp::Service<SetBool>::SharedPtr enable_;
};
}  // namespace wheel

RCLCPP_COMPONENTS_REGISTER_NODE(wheel::Source)
RCLCPP_COMPONENTS_REGISTER_NODE(wheel::Controller)
