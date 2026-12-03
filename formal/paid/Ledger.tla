------------------------------ MODULE Ledger ------------------------------
(***************************************************************************)
(* The wallet behind the paid path (decision 0009, #297 slice 4).          *)
(* Several accounts, each with a sponsored lot and a paid lot. Holds are   *)
(* allocations against lots; a charge draws on the allocation, sponsored   *)
(* first (D2). One step is one database transaction that holds the         *)
(* account's lot rows locked, so concurrent requests interleave by step.   *)
(* paid/wallet.py implements each action; tests/test_wallet.py checks the  *)
(* same invariants on PostgreSQL after random command sequences.           *)
(***************************************************************************)
EXTENDS Integers, FiniteSets

CONSTANTS Accounts
Grant == 1            \* sponsored credit per account
Paid == 2             \* paid credit per account
MaxHold == 2
Kinds == {"S", "P"}   \* sponsored lot, paid lot
Requests == Accounts \X {1, 2}
Owner(r) == r[1]
Live == {"held"}
Terminal == {"settled", "released"}

\* Platform fee of a charge, rounded down (Store.PLATFORM_FEE_PERCENT = 10).
\* Modelled at 50% so that a charge of 1 or 2 has a nonzero fee and earning.
Fee(amt) == amt \div 2

VARIABLES remaining, alloc, hold, state, debit, revenue, payable, fee
vars == <<remaining, alloc, hold, state, debit, revenue, payable, fee>>

RECURSIVE SumF(_, _)
SumF(f, S) == IF S = {} THEN 0
              ELSE LET x == CHOOSE y \in S : TRUE IN f[x] + SumF(f, S \ {x})
Min(x, y) == IF x < y THEN x ELSE y
Zero == [k \in Kinds |-> 0]

Held(a, k) == SumF([r \in Requests |-> IF Owner(r) = a THEN alloc[r][k] ELSE 0], Requests)
Free(a, k) == remaining[a][k] - Held(a, k)
Spent(a, k) == SumF([r \in Requests |-> IF Owner(r) = a THEN debit[r][k] ELSE 0], Requests)
Debit(r) == debit[r]["S"] + debit[r]["P"]

Init ==
  /\ remaining = [a \in Accounts |-> [k \in Kinds |-> IF k = "S" THEN Grant ELSE Paid]]
  /\ alloc = [r \in Requests |-> Zero]
  /\ hold = [r \in Requests |-> 0]
  /\ state = [r \in Requests |-> "new"]
  /\ debit = [r \in Requests |-> Zero]
  /\ revenue = 0
  /\ payable = 0
  /\ fee = [r \in Requests |-> 0]

\* Wallet.reserve: check free funds and allocate them, sponsored first.
Reserve(r, amt) ==
  LET a == Owner(r)
      s == Min(amt, Free(a, "S"))
  IN /\ state[r] = "new"
     /\ Free(a, "S") + Free(a, "P") >= amt
     /\ alloc' = [alloc EXCEPT ![r] = [k \in Kinds |-> IF k = "S" THEN s ELSE amt - s]]
     /\ hold' = [hold EXCEPT ![r] = amt]
     /\ state' = [state EXCEPT ![r] = "held"]
     /\ UNCHANGED <<remaining, debit, revenue, payable, fee>>

\* Wallet.settle: compare-and-set on a held hold. The charge is capped at the
\* hold and drawn from the allocation, sponsored first.
Settle(r, c) ==
  LET a == Owner(r)  \* the request's own account
      amt == Min(c, hold[r])
      dS == Min(amt, alloc[r]["S"])
      d == [k \in Kinds |-> IF k = "S" THEN dS ELSE amt - dS]
  IN /\ state[r] = "held"
     /\ remaining' = [remaining EXCEPT ![a] = [k \in Kinds |-> remaining[a][k] - d[k]]]
     /\ debit' = [debit EXCEPT ![r] = d]
     /\ alloc' = [alloc EXCEPT ![r] = Zero]
     /\ state' = [state EXCEPT ![r] = "settled"]
     /\ fee' = [fee EXCEPT ![r] = Fee(amt)]
     /\ revenue' = revenue + Fee(amt)
     /\ payable' = payable + (amt - Fee(amt))
     /\ UNCHANGED hold

\* Wallet.resize: a retry on another route replaces the hold in one step. The
\* request's own allocation counts as free; the new hold is drawn sponsored first.
Resize(r, amt) ==
  LET a == Owner(r)
      freeS == Free(a, "S") + alloc[r]["S"]
      freeP == Free(a, "P") + alloc[r]["P"]
      s == Min(amt, freeS)
  IN /\ state[r] = "held"
     /\ freeS + freeP >= amt
     /\ alloc' = [alloc EXCEPT ![r] = [k \in Kinds |-> IF k = "S" THEN s ELSE amt - s]]
     /\ hold' = [hold EXCEPT ![r] = amt]
     /\ UNCHANGED <<remaining, state, debit, revenue, payable, fee>>

\* Wallet.release: a held hold ends without a charge.
Release(r) ==
  /\ state[r] = "held"
  /\ alloc' = [alloc EXCEPT ![r] = Zero]
  /\ state' = [state EXCEPT ![r] = "released"]
  /\ UNCHANGED <<remaining, hold, debit, revenue, payable, fee>>

Next == \E r \in Requests :
          \/ \E amt \in 1..MaxHold : Reserve(r, amt) \/ Resize(r, amt)
          \/ \E c \in 0..MaxHold + 1 : Settle(r, c)
          \/ Release(r)

Spec == Init /\ [][Next]_vars

---------------------------------------------------------------------------
TypeOK ==
  /\ remaining \in [Accounts -> [Kinds -> 0..Paid]]
  /\ alloc \in [Requests -> [Kinds -> 0..MaxHold]]
  /\ hold \in [Requests -> 0..MaxHold]
  /\ state \in [Requests -> {"new"} \cup Live \cup Terminal]
  /\ debit \in [Requests -> [Kinds -> 0..MaxHold]]
  /\ revenue \in Nat
  /\ payable \in Nat
  /\ fee \in [Requests -> 0..MaxHold]

\* No lot goes negative and no lot is held beyond what it has.
NoOverspend == \A a \in Accounts, k \in Kinds : remaining[a][k] >= 0 /\ Free(a, k) >= 0

\* Every unit of each account's credit is in its lot or in one of its charges.
Conservation ==
  \A a \in Accounts :
    /\ remaining[a]["S"] + Spent(a, "S") = Grant
    /\ remaining[a]["P"] + Spent(a, "P") = Paid

\* Every charge is split in full: the provider's earning plus the platform fee (BILL-010).
BooksBalance == revenue + payable = SumF([r \in Requests |-> Debit(r)], Requests)

\* The platform keeps exactly the fee of each charge; the rest is owed to the provider.
FeeSplit ==
  /\ revenue = SumF(fee, Requests)
  /\ \A r \in Requests : fee[r] = Fee(Debit(r))

\* A customer never pays more than the hold.
ChargeWithinHold == \A r \in Requests : Debit(r) <= hold[r]

\* A live hold is exactly allocated; a finished request holds nothing.
HoldMatchesAllocation ==
  \A r \in Requests :
    IF state[r] \in Live THEN alloc[r]["S"] + alloc[r]["P"] = hold[r] ELSE alloc[r] = Zero

\* A settled or released request never changes again.
TerminalStable ==
  [][\A r \in Requests : state[r] \in Terminal =>
       (state'[r] = state[r] /\ debit'[r] = debit[r])]_vars
=============================================================================
