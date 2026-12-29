-- SPDX-FileCopyrightText: 2026 M. Amin Safavi
-- SPDX-License-Identifier: Apache-2.0
import Std

/-! Service correlation for one retained service-call key. Inputs have already
passed clock-provenance checks. Different epochs denote a clock discontinuity. -/
namespace ServiceCorrelation

structure Stamp where
  epoch : Nat
  nanos : Nat
  deriving DecidableEq, Repr

inductive Event where
  | request (atTime : Stamp)
  | response (atTime : Stamp)
  deriving Repr

inductive State where
  | empty
  | haveRequest (atTime : Stamp)
  | haveResponse (atTime : Stamp)
  | invalid
  | finalized (request response : Stamp)
  deriving Repr

/-- A measurement enters aggregation before any trace sampling decision. -/
inductive Outcome where
  | pending
  | duplicate
  | conflict
  | ignored
  | lateConflict
  | measurement (durationNs : Nat)
  deriving DecidableEq, Repr

def finish (request response : Stamp) : State × Outcome :=
  if request.epoch = response.epoch ∧ request.nanos ≤ response.nanos then
    (.finalized request response, .measurement (response.nanos - request.nanos))
  else
    (.invalid, .conflict)

def step : State → Event → State × Outcome
  | .empty, .request t => (.haveRequest t, .pending)
  | .empty, .response t => (.haveResponse t, .pending)
  | .haveRequest t, .response u => finish t u
  | .haveResponse u, .request t => finish t u
  | .haveRequest t, .request u =>
      if t = u then (.haveRequest t, .duplicate) else (.invalid, .conflict)
  | .haveResponse t, .response u =>
      if t = u then (.haveResponse t, .duplicate) else (.invalid, .conflict)
  | .invalid, _ => (.invalid, .ignored)
  | .finalized req resp, .request t =>
      (.finalized req resp, if req = t then .duplicate else .lateConflict)
  | .finalized req resp, .response t =>
      (.finalized req resp, if resp = t then .duplicate else .lateConflict)

/-- All outcomes, including late conflicts, remain visible to the test oracle. -/
def replay (state : State) : List Event → List Outcome
  | [] => []
  | event :: tail =>
      let (next, outcome) := step state event
      outcome :: replay next tail

private def countOne : Outcome → Nat
  | .measurement _ => 1
  | _ => 0

private def remaining : State → Nat
  | .invalid | .finalized _ _ => 0
  | _ => 1

private theorem step_consumes_capacity (state : State) (event : Event) :
    countOne (step state event).2 + remaining (step state event).1 ≤ remaining state := by
  cases state <;> cases event <;> simp only [step, finish]
  all_goals (try split) <;> simp [countOne, remaining]

theorem measurement_bound (state : State) (events : List Event) :
    ((replay state events).map countOne).sum ≤ remaining state := by
  induction events generalizing state with
  | nil => simp [replay]
  | cons event tail ih =>
      change countOne (step state event).2 +
        ((replay (step state event).1 tail).map countOne).sum ≤ remaining state
      exact Nat.le_trans (Nat.add_le_add_left (ih (step state event).1) _)
        (step_consumes_capacity state event)

/-- For every finite input order and any number of repeats, at most one
measurement is committed for this key until retention ends. -/
theorem at_most_one (events : List Event) :
    ((replay .empty events).map countOne).sum ≤ 1 :=
  measurement_bound .empty events

theorem either_order_commits_valid_pair (req resp : Stamp)
    (h : req.epoch = resp.epoch ∧ req.nanos ≤ resp.nanos) :
    replay .empty [.request req, .response resp] = [.pending, .measurement (resp.nanos - req.nanos)] ∧
    replay .empty [.response resp, .request req] = [.pending, .measurement (resp.nanos - req.nanos)] := by
  simp [replay, step, finish, h]

private def t (n : Nat) : Stamp := ⟨0, n⟩

#guard replay .empty [.request (t 2), .request (t 2), .response (t 5),
  .response (t 6)] == [.pending, .duplicate, .measurement 3, .lateConflict]
#guard replay .empty [.request (t 2), .request (t 3), .response (t 5)] ==
  [.pending, .conflict, .ignored]
#guard replay .empty [.response (t 1), .request (t 2)] == [.pending, .conflict]
#guard replay .empty [.request (t 2), .response ⟨1, 5⟩] == [.pending, .conflict]

end ServiceCorrelation
