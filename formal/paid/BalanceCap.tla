------------------------------ MODULE BalanceCap ------------------------------
(***************************************************************************)
(* The account balance cap on funding (BILL-024, #297 slice 7 review).     *)
(* A checkout is created, then later paid or expired at the rail. A paid   *)
(* checkout is credited without a second cap check, because the money has *)
(* already moved. So the cap must count every open checkout when a new one *)
(* is created, in the same step (paid/limits.py payment_allowed under an   *)
(* advisory lock, in the transaction that inserts the order).              *)
(***************************************************************************)
EXTENDS Integers, FiniteSets

CONSTANTS Orders, Cap, Amount
ASSUME Cap \in Nat /\ Amount \in 1..Cap

VARIABLES state, credit
vars == <<state, credit>>

Open == Cardinality({o \in Orders : state[o] = "open"})

Init ==
  /\ state = [o \in Orders |-> "none"]
  /\ credit = 0

\* PaymentService.create_funding: check and record the order in one transaction.
Create(o) ==
  /\ state[o] = "none"
  /\ credit + (Open + 1) * Amount <= Cap
  /\ state' = [state EXCEPT ![o] = "open"]
  /\ UNCHANGED credit

\* The rail confirms the payment: credited, no second check.
Pay(o) ==
  /\ state[o] = "open"
  /\ state' = [state EXCEPT ![o] = "paid"]
  /\ credit' = credit + Amount

\* The checkout expires unpaid: its headroom comes back.
Expire(o) ==
  /\ state[o] = "open"
  /\ state' = [state EXCEPT ![o] = "expired"]
  /\ UNCHANGED credit

\* The customer spends credit; the cap is on credit held, not on payments ever made.
Spend == credit > 0 /\ credit' = credit - 1 /\ UNCHANGED state

Next == Spend \/ \E o \in Orders : Create(o) \/ Pay(o) \/ Expire(o)

Spec == Init /\ [][Next]_vars

TypeOK == state \in [Orders -> {"none", "open", "paid", "expired"}] /\ credit \in 0..Cap

\* Paid credit never passes the cap.
CreditWithinCap == credit <= Cap

\* Even if every open checkout is paid, credit stays within the cap.
WorstCaseWithinCap == credit + Open * Amount <= Cap
=============================================================================
