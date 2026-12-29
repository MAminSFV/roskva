# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
cmake_minimum_required(VERSION 3.20)
project(roskva_startup_fixture LANGUAGES CXX)
find_package(ament_cmake REQUIRED)
find_package(rclcpp REQUIRED)
find_package(rclcpp_components REQUIRED)
find_package(std_srvs REQUIRED)
add_library(startup_fixture SHARED startup_fixture.cpp)
target_compile_features(startup_fixture PUBLIC cxx_std_20)
target_link_libraries(startup_fixture PRIVATE rclcpp::rclcpp rclcpp_components::component ${std_srvs_TARGETS})
rclcpp_components_register_nodes(startup_fixture "wheel::StartupFixture")
install(TARGETS startup_fixture LIBRARY DESTINATION lib)
ament_package()
