------------------------------ MODULE VendorCap ------------------------------
(***************************************************************************)
(* The vendor daily cap and the absorbed-cost cap (#297 slices 6 and 8).   *)
(* IE pays a vendor for every call it makes, including failed and         *)
(* interrupted calls. The vendor cap counts every hold sent to the vendor *)
(* as exposure until the request ends, then the vendor cost IE may owe.   *)
(* The absorbed-cost cap counts what IE may pay that no customer pays: a  *)
(* call in flight may cost its whole hold with no charge, and an          *)
(* interrupted call may cost its hold minus the delivered charge, until   *)
(* reconciliation finds the real vendor cost. Both caps reserve exposure  *)
(* at admission, in the same step as the check. paid/limits.py.           *)
(***************************************************************************)
EXTENDS Integers, FiniteSets

CONSTANTS Requests, Cap, Hold, ACap
ASSUME Cap \in Nat /\ Hold \in 1..Cap /\ ACap \in Hold..Cap

VARIABLES state, exposure, owed, paid, absorbed
vars == <<state, exposure, owed, paid, absorbed>>

RECURSIVE SumF(_, _)
SumF(f, S) == IF S = {} THEN 0
              ELSE LET x == CHOOSE y \in S : TRUE IN f[x] + SumF(f, S \ {x})
Max(a, b) == IF a > b THEN a ELSE b

Pending == SumF([r \in Requests |-> exposure[r]], Requests)
Spent == SumF([r \in Requests |-> owed[r]], Requests)
\* What IE may still absorb on requests that are not reconciled.
AbsPending == SumF([r \in Requests |->
                 CASE state[r] \in {"admitted", "called"} -> Hold
                   [] state[r] = "unreconciled" -> Hold - paid[r]
                   [] OTHER -> 0], Requests)

Init ==
  /\ state = [r \in Requests |-> "new"]
  /\ exposure = [r \in Requests |-> 0]
  /\ owed = [r \in Requests |-> 0]
  /\ paid = [r \in Requests |-> 0]
  /\ absorbed = 0

\* Limits.admit_vendor_attempt: one transaction checks both caps
\* and records the hold as pending exposure.
Admit(r) ==
  /\ state[r] = "new"
  /\ Spent + Pending + Hold <= Cap
  /\ absorbed + AbsPending + Hold <= ACap
  /\ state' = [state EXCEPT ![r] = "admitted"]
  /\ exposure' = [exposure EXCEPT ![r] = Hold]
  /\ UNCHANGED <<owed, paid, absorbed>>

\* The HTTP call to the vendor. It may never return.
Call(r) ==
  /\ state[r] = "admitted"
  /\ state' = [state EXCEPT ![r] = "called"]
  /\ UNCHANGED <<exposure, owed, paid, absorbed>>

\* The request ends with a known cost: the customer pays `pay` (0 on a
\* release), the vendor bills `cost`, and IE absorbs the difference.
Finish(r, cost, pay) ==
  /\ state[r] = "called"
  /\ state' = [state EXCEPT ![r] = "done"]
  /\ exposure' = [exposure EXCEPT ![r] = 0]
  /\ owed' = [owed EXCEPT ![r] = cost]
  /\ paid' = [paid EXCEPT ![r] = pay]
  /\ absorbed' = absorbed + Max(0, cost - pay)

\* The client leaves mid-stream (#343) and pays the delivered lower bound.
\* The vendor may bill up to the hold, so the request keeps its full hold
\* as vendor exposure and Hold - pay as absorbed exposure (an open item).
Interrupt(r, pay) ==
  /\ state[r] = "called"
  /\ state' = [state EXCEPT ![r] = "unreconciled"]
  /\ paid' = [paid EXCEPT ![r] = pay]
  /\ UNCHANGED <<exposure, owed, absorbed>>

\* Reconciliation finds what the vendor billed for the interrupted call.
Reconcile(r, cost) ==
  /\ state[r] = "unreconciled"
  /\ state' = [state EXCEPT ![r] = "done"]
  /\ exposure' = [exposure EXCEPT ![r] = 0]
  /\ owed' = [owed EXCEPT ![r] = cost]
  /\ absorbed' = absorbed + Max(0, cost - paid[r])
  /\ UNCHANGED paid

\* Rejected before the call: no vendor cost.
Drop(r) ==
  /\ state[r] = "admitted"
  /\ state' = [state EXCEPT ![r] = "done"]
  /\ exposure' = [exposure EXCEPT ![r] = 0]
  /\ UNCHANGED <<owed, paid, absorbed>>

Next == \E r \in Requests :
          \/ Admit(r) \/ Call(r) \/ Drop(r)
          \/ \E p \in 1..Hold : Interrupt(r, p)
          \/ \E c \in 0..Hold : Reconcile(r, c) \/ \E p \in 0..Hold : Finish(r, c, p)

Spec == Init /\ [][Next]_vars

TypeOK ==
  /\ state \in [Requests -> {"new", "admitted", "called", "unreconciled", "done"}]
  /\ exposure \in [Requests -> 0..Hold]
  /\ owed \in [Requests -> 0..Hold]
  /\ paid \in [Requests -> 0..Hold]
  /\ absorbed \in Nat

\* What IE can owe the vendor, counting calls still in flight, never passes the cap.
CapNeverExceeded == Spent + Pending <= Cap
\* The worst case: every call in flight is billed in full.
WorstCaseWithinCap ==
  Spent + SumF([r \in Requests |-> IF state[r] \in {"admitted", "called", "unreconciled"} THEN Hold ELSE 0],
               Requests) <= Cap
\* What IE absorbs, and may still absorb, never passes the absorbed-cost cap (BILL-024).
AbsorbedWithinCap == absorbed + AbsPending <= ACap
=============================================================================
