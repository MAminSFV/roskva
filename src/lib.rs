// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
//! Shared by the standalone CLI and the in-process ROS observer library.
pub mod profile;

/// Observation-time expiry for ordinary gauges in the agent and dashboard.
pub const GAUGE_TTL_SECONDS: u64 = 30;
