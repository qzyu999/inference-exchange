------------------------------ MODULE VendorCap ------------------------------
(***************************************************************************)
(* The vendor daily spend cap (BILL-024, #297 slice 6).                   *)
(* IE pays a vendor for every call it makes, including failed and         *)
(* interrupted calls. The cap counts every hold sent to the vendor as     *)
(* exposure until the request ends, then the vendor cost that IE may owe. *)
(* Admission and the vendor call are separate steps, and a failed call    *)
(* still costs up to its hold, so the cap must reserve exposure at        *)
(* admission, in the same step as the check. paid/limits.py implements it.*)
(***************************************************************************)
EXTENDS Integers, FiniteSets

CONSTANTS Requests, Cap, Hold
ASSUME Cap \in Nat /\ Hold \in 1..Cap

VARIABLES state, exposure, owed
vars == <<state, exposure, owed>>

RECURSIVE SumF(_, _)
SumF(f, S) == IF S = {} THEN 0
              ELSE LET x == CHOOSE y \in S : TRUE IN f[x] + SumF(f, S \ {x})

Pending == SumF([r \in Requests |-> exposure[r]], Requests)
Spent == SumF([r \in Requests |-> owed[r]], Requests)

Init ==
  /\ state = [r \in Requests |-> "new"]
  /\ exposure = [r \in Requests |-> 0]
  /\ owed = [r \in Requests |-> 0]

\* VendorLimits.admit: one transaction checks owed + pending + hold <= cap
\* and records the hold as pending exposure.
Admit(r) ==
  /\ state[r] = "new"
  /\ Spent + Pending + Hold <= Cap
  /\ state' = [state EXCEPT ![r] = "admitted"]
  /\ exposure' = [exposure EXCEPT ![r] = Hold]
  /\ UNCHANGED owed

\* The HTTP call to the vendor. It may never return.
Call(r) ==
  /\ state[r] = "admitted"
  /\ state' = [state EXCEPT ![r] = "called"]
  /\ UNCHANGED <<exposure, owed>>

\* The request ends: settled, failed, interrupted or expired. The vendor
\* may bill anything up to the hold, even for a failure.
Finish(r, cost) ==
  /\ state[r] = "called"
  /\ state' = [state EXCEPT ![r] = "done"]
  /\ exposure' = [exposure EXCEPT ![r] = 0]
  /\ owed' = [owed EXCEPT ![r] = cost]

\* The client leaves mid-stream (#343). The customer pays the delivered lower
\* bound, but the vendor may bill up to the hold. Until reconciliation, the
\* request keeps its full hold as exposure (an open reconciliation item).
Interrupt(r) ==
  /\ state[r] = "called"
  /\ state' = [state EXCEPT ![r] = "unreconciled"]
  /\ UNCHANGED <<exposure, owed>>

\* Reconciliation finds what the vendor billed for the interrupted call.
Reconcile(r, cost) ==
  /\ state[r] = "unreconciled"
  /\ state' = [state EXCEPT ![r] = "done"]
  /\ exposure' = [exposure EXCEPT ![r] = 0]
  /\ owed' = [owed EXCEPT ![r] = cost]

\* Rejected before the call: no vendor cost.
Drop(r) ==
  /\ state[r] = "admitted"
  /\ state' = [state EXCEPT ![r] = "done"]
  /\ exposure' = [exposure EXCEPT ![r] = 0]
  /\ UNCHANGED owed

Next == \E r \in Requests :
          \/ Admit(r) \/ Call(r) \/ Drop(r) \/ Interrupt(r)
          \/ \E c \in 0..Hold : Finish(r, c) \/ Reconcile(r, c)

Spec == Init /\ [][Next]_vars

TypeOK ==
  /\ state \in [Requests -> {"new", "admitted", "called", "unreconciled", "done"}]
  /\ exposure \in [Requests -> 0..Hold]
  /\ owed \in [Requests -> 0..Hold]

\* What IE can owe the vendor, counting calls still in flight, never passes the cap.
CapNeverExceeded == Spent + Pending <= Cap
\* The worst case: every call in flight is billed in full.
WorstCaseWithinCap ==
  Spent + SumF([r \in Requests |-> IF state[r] \in {"admitted", "called", "unreconciled"} THEN Hold ELSE 0],
               Requests) <= Cap
=============================================================================
