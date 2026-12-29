// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
#include <iostream>
#include <memory>
#include <stdexcept>

#include <rclcpp/rclcpp.hpp>
#include <rclcpp_components/register_node_macro.hpp>
#include <std_srvs/srv/set_bool.hpp>

namespace wheel
{
class StartupFixture : public rclcpp::Node
{
public:
  explicit StartupFixture(const rclcpp::NodeOptions & options)
  : Node("wheel_encoder", options)
  {
    service_ = create_service<std_srvs::srv::SetBool>(
      "/wheel/encoder", [](std_srvs::srv::SetBool::Request::SharedPtr request,
        std_srvs::srv::SetBool::Response::SharedPtr response) {
        if (request->data) {
          std::cerr << "wheel fixture raising encoder exception" << std::endl;
          throw std::runtime_error("wheel encoder disconnected");
        }
        response->success = true;
        response->message = "encoder ready";
      });
  }

private:
  rclcpp::Service<std_srvs::srv::SetBool>::SharedPtr service_;
};
}  // namespace wheel

RCLCPP_COMPONENTS_REGISTER_NODE(wheel::StartupFixture)
