------------------------------ MODULE Refunds ------------------------------
(***************************************************************************)
(* Paid credit, refunds and disputes on one account (#297 slice 7).       *)
(* A paid lot funds request holds. A refund and a dispute reserve credit  *)
(* on the same lot, so the three can never together exceed what is left. *)
(* The refund leaves through an outbox. The worker can crash after the   *)
(* processor call and before it records the result, and the processor   *)
(* forgets idempotency keys after a window, so a retry looks the refund  *)
(* up by IE's own reference before it creates one. A dispute with a      *)
(* shortfall (credit already spent) stops paid admission.                *)
(* paid/wallet.py and paid/payments.py implement each action.            *)
(***************************************************************************)
EXTENDS Integers

Paid == 3          \* the first confirmed payment
TopUpAmt == 1      \* a later payment
RefundAmt == 1
DisputeAmt == 2
MaxHold == 2

VARIABLES rem, topped, hold, spent, refund, outbox, procKnows, procMoved,
          procResult, keyLive, dispute, dhold, short, lostFromLot, blocked
vars == <<rem, topped, hold, spent, refund, outbox, procKnows, procMoved,
          procResult, keyLive, dispute, dhold, short, lostFromLot, blocked>>

Min(a, b) == IF a < b THEN a ELSE b
Max(a, b) == IF a > b THEN a ELSE b
RefundHold == IF refund = "pending" THEN RefundAmt ELSE 0
Refunded == IF refund = "succeeded" THEN RefundAmt ELSE 0
Credited == Paid + (IF topped THEN TopUpAmt ELSE 0)
Free == rem - hold - RefundHold - dhold

Init ==
  /\ rem = Paid /\ topped = FALSE /\ hold = 0 /\ spent = 0
  /\ refund = "none" /\ outbox = "none"
  /\ procKnows = FALSE /\ procMoved = 0 /\ procResult = "none" /\ keyLive = TRUE
  /\ dispute = "none" /\ dhold = 0 /\ short = 0 /\ lostFromLot = 0 /\ blocked = FALSE

\* A second confirmed payment (BILL-021: each payment credits once).
TopUp ==
  /\ ~topped
  /\ topped' = TRUE
  /\ rem' = rem + TopUpAmt
  /\ UNCHANGED <<hold, spent, refund, outbox, procKnows, procMoved, procResult, keyLive,
                 dispute, dhold, short, lostFromLot, blocked>>

\* Wallet.reserve: a paid request holds credit. A blocked account cannot.
Reserve(a) ==
  /\ hold = 0
  /\ ~blocked
  /\ Free >= a
  /\ hold' = a
  /\ UNCHANGED <<rem, topped, spent, refund, outbox, procKnows, procMoved, procResult, keyLive,
                 dispute, dhold, short, lostFromLot, blocked>>

Settle(c) ==
  /\ hold > 0
  /\ rem' = rem - c
  /\ spent' = spent + c
  /\ hold' = 0
  /\ UNCHANGED <<topped, refund, outbox, procKnows, procMoved, procResult, keyLive,
                 dispute, dhold, short, lostFromLot, blocked>>

Release ==
  /\ hold > 0
  /\ hold' = 0
  /\ UNCHANGED <<rem, topped, spent, refund, outbox, procKnows, procMoved, procResult, keyLive,
                 dispute, dhold, short, lostFromLot, blocked>>

\* PaymentService.request_refund: hold free paid credit and queue the outbox row, one transaction.
HoldRefund ==
  /\ refund = "none"
  /\ ~blocked
  /\ Free >= RefundAmt
  /\ refund' = "pending"
  /\ outbox' = "queued"
  /\ UNCHANGED <<rem, topped, hold, spent, procKnows, procMoved, procResult, keyLive,
                 dispute, dhold, short, lostFromLot, blocked>>

\* The processor's idempotency window ends.
KeyExpire ==
  /\ keyLive
  /\ keyLive' = FALSE
  /\ UNCHANGED <<rem, topped, hold, spent, refund, outbox, procKnows, procMoved, procResult,
                 dispute, dhold, short, lostFromLot, blocked>>

\* OutboxWorker: the processor call. On a retry the worker first looks the
\* refund up by IE's refund ID, so a refund the processor already made is found
\* even after its idempotency key has expired.
SendRefund(ok) ==
  /\ outbox = "queued"
  /\ IF procKnows
     THEN UNCHANGED <<procKnows, procMoved, procResult>>
     ELSE /\ procKnows' = TRUE
          /\ procResult' = IF ok THEN "ok" ELSE "fail"
          /\ procMoved' = IF ok THEN 1 ELSE 0
  /\ UNCHANGED <<rem, topped, hold, spent, refund, outbox, keyLive,
                 dispute, dhold, short, lostFromLot, blocked>>

\* The worker records the call. A crash before this step leaves the row queued.
RecordSend ==
  /\ outbox = "queued"
  /\ procKnows
  /\ outbox' = "done"
  /\ UNCHANGED <<rem, topped, hold, spent, refund, procKnows, procMoved, procResult, keyLive,
                 dispute, dhold, short, lostFromLot, blocked>>

\* A signed processor event or the call's own result. Compare-and-set on pending.
FinishRefund ==
  /\ refund = "pending"
  /\ procResult # "none"
  /\ refund' = IF procResult = "ok" THEN "succeeded" ELSE "failed"
  /\ rem' = rem - (IF procResult = "ok" THEN RefundAmt ELSE 0)
  /\ UNCHANGED <<topped, hold, spent, outbox, procKnows, procMoved, procResult, keyLive,
                 dispute, dhold, short, lostFromLot, blocked>>

\* A chargeback. The free part of the lot is held; the rest is a shortfall
\* that stops paid admission (D19). It never draws on another account.
DisputeOpen ==
  /\ dispute = "none"
  /\ LET h == Min(DisputeAmt, Max(Free, 0))
     IN /\ dhold' = h
        /\ short' = DisputeAmt - h
        /\ blocked' = (DisputeAmt - h > 0)
  /\ dispute' = "open"
  /\ UNCHANGED <<rem, topped, hold, spent, refund, outbox, procKnows, procMoved, procResult,
                 keyLive, lostFromLot>>

DisputeWon ==
  /\ dispute = "open"
  /\ dispute' = "won"
  /\ dhold' = 0 /\ short' = 0 /\ blocked' = FALSE
  /\ UNCHANGED <<rem, topped, hold, spent, refund, outbox, procKnows, procMoved, procResult,
                 keyLive, lostFromLot>>

\* The cardholder keeps the money: the held part leaves the lot, the shortfall
\* is IE's loss. An account with a shortfall stays blocked for an operator.
DisputeLost ==
  /\ dispute = "open"
  /\ dispute' = "lost"
  /\ rem' = rem - dhold
  /\ lostFromLot' = dhold
  /\ dhold' = 0
  /\ UNCHANGED <<topped, hold, spent, refund, outbox, procKnows, procMoved, procResult,
                 keyLive, short, blocked>>

Next ==
  \/ TopUp \/ Release \/ HoldRefund \/ KeyExpire \/ RecordSend \/ FinishRefund
  \/ DisputeOpen \/ DisputeWon \/ DisputeLost
  \/ \E a \in 1..MaxHold : Reserve(a)
  \/ \E c \in 0..MaxHold : c <= hold /\ Settle(c)
  \/ \E ok \in BOOLEAN : SendRefund(ok)

Spec == Init /\ [][Next]_vars

---------------------------------------------------------------------------
TypeOK ==
  /\ rem \in 0..(Paid + TopUpAmt) /\ hold \in 0..MaxHold
  /\ refund \in {"none", "pending", "succeeded", "failed"}
  /\ outbox \in {"none", "queued", "done"}
  /\ procMoved \in 0..2
  /\ dispute \in {"none", "open", "won", "lost"}

\* Request holds, the pending refund and the dispute hold never exceed the lot.
NoOverspend == rem >= 0 /\ Free >= 0

\* Every unit is in the lot, a charge, a refund or a lost dispute.
Conservation == rem + spent + Refunded + lostFromLot = Credited

\* Money leaves through the processor at most once, and the ledger agrees with it.
RefundExactlyOnce ==
  /\ procMoved <= 1
  /\ refund = "succeeded" => procMoved = 1
  /\ refund = "failed" => procMoved = 0

\* A dispute on spent credit stops paid admission.
BlockedWhenShort == (dispute \in {"open", "lost"} /\ short > 0) => blocked

\* A blocked account starts no new paid request.
NoNewSpendWhileBlocked == [][blocked => hold' <= hold]_vars
=============================================================================
