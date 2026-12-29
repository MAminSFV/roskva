-- SPDX-FileCopyrightText: 2026 M. Amin Safavi
-- SPDX-License-Identifier: Apache-2.0
import Std

/- Arithmetic model of the native recorder's 32-bit admission word. One atomic
   reservation advances the tail ticket and the live count. The single consumer
   releases a slot only after consuming its published record. -/
namespace RecorderAdmission

abbrev capacity : Nat := 512
abbrev radix : Nat := 1024
abbrev modulus : Nat := 4294967296

def live (word : Nat) := word % radix
def tailSlot (word : Nat) := (word / radix) % capacity
def reserve (word : Nat) := (word + radix + 1) % modulus
def release (word : Nat) := word - 1

def Valid (head word : Nat) : Prop :=
  head < capacity ∧ word < modulus ∧ live word ≤ capacity ∧
  tailSlot word = (head + live word) % capacity

theorem reserve_count {head word} (h : Valid head word) (room : live word < capacity) :
    live (reserve word) = live word + 1 := by
  simp only [Valid, live, tailSlot, reserve, capacity, radix, modulus] at *
  omega

theorem reserve_preserves {head word} (h : Valid head word) (room : live word < capacity) :
    Valid head (reserve word) := by
  simp only [Valid, live, tailSlot, reserve, capacity, radix, modulus] at *
  omega

-- Any of the live tickets may still be waiting for its producer to publish.
-- The next successful reservation cannot reuse any of these slots.
theorem reserved_slot_is_free {head word offset} (h : Valid head word)
    (room : live word < capacity) (occupied : offset < live word) :
    tailSlot word ≠ (head + offset) % capacity := by
  simp only [Valid, live, tailSlot, capacity, radix, modulus] at *
  omega

theorem release_count {head word} (h : Valid head word) (nonempty : 0 < live word) :
    live (release word) + 1 = live word := by
  simp only [Valid, live, tailSlot, release, capacity, radix, modulus] at *
  omega

theorem release_preserves {head word} (h : Valid head word) (nonempty : 0 < live word) :
    Valid ((head + 1) % capacity) (release word) := by
  simp only [Valid, live, tailSlot, release, capacity, radix, modulus] at *
  omega

inductive Reachable : Nat → Nat → Prop
  | initial : Reachable 0 0
  | producer {head word} : Reachable head word → live word < capacity → Reachable head (reserve word)
  | consumer {head word} : Reachable head word → 0 < live word →
      Reachable ((head + 1) % capacity) (release word)

theorem reachable_valid {head word} (r : Reachable head word) : Valid head word := by
  induction r with
  | initial => simp [Valid, live, tailSlot, capacity, radix, modulus]
  | producer _ room ih => exact reserve_preserves ih room
  | consumer _ nonempty ih => exact release_preserves ih nonempty

-- A reservation across the last representable ticket still selects the last
-- physical slot, leaves the outstanding count intact, and wraps the next slot.
example : tailSlot 4294966272 = 511 ∧ reserve 4294966272 = 1 ∧ tailSlot 1 = 0 := by decide

end RecorderAdmission
