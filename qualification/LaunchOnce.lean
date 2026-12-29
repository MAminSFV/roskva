-- SPDX-FileCopyrightText: 2026 M. Amin Safavi
-- SPDX-License-Identifier: Apache-2.0
import Std

/-! Admission model for one operator launch request. The supervisor owns any new
request. A committed start may fail before provider readiness or callback data. -/
namespace LaunchOnce

inductive State where
  | pending
  | refused
  | committed
  deriving DecidableEq

inductive Event where
  | compatible
  | incompatible (strict : Bool)
  | telemetryFailure
  | reconnect
  deriving DecidableEq

/-- Commit before executing an instrumented or ordinary workload. -/
def step : State → Event → State × Nat
  | .pending, .compatible => (.committed, 1)
  | .pending, .incompatible false => (.committed, 1)
  | .pending, .incompatible true => (.refused, 0)
  | state, _ => (state, 0)

def starts (state : State) : List Event → Nat
  | [] => 0
  | e :: tail => (step state e).2 + starts (step state e).1 tail

private def available : State → Nat
  | .pending => 1
  | _ => 0

private theorem budget (state : State) (e : Event) :
    (step state e).2 + available (step state e).1 ≤ available state := by
  cases state <;> cases e <;> simp_all [step, available] <;> rename_i strict <;> cases strict <;> decide

theorem bounded (state : State) (events : List Event) :
    starts state events ≤ available state := by
  induction events generalizing state with
  | nil => simp [starts]
  | cons e tail ih =>
    exact Nat.le_trans (Nat.add_le_add_left (ih (step state e).1) _) (budget state e)

theorem one_request_at_most_one_start (events : List Event) : starts .pending events ≤ 1 :=
  bounded .pending events

theorem strict_refusal_starts_nothing (tail : List Event) :
    starts .pending (.incompatible true :: tail) = 0 := by
  simpa [starts, step, available] using bounded .refused tail

example : starts .pending [.incompatible false, .telemetryFailure, .reconnect, .compatible] = 1 := by decide
end LaunchOnce
