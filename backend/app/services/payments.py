"""Payment orchestration: limits, AML, the payment rail, idempotency and settlement.

Transaction states:
    on_hold  -> stopped by AML rules, waiting for compliance review (never sent)
    pending  -> sent to the rail, waiting for the bank's final answer
    success  -> money moved (terminal)
    failed   -> money did not move (terminal)

A payment reaches a terminal state exactly once (an atomic pending -> final
update), so a webhook arriving twice, late, or out of order can't pay coins or
send alerts twice.

A held payment leaves on_hold only by a compliance decision (services/aml.py):
released, it becomes pending and takes the same road to the bank as any other
payment (`dispatch`); rejected, it becomes failed without ever being sent.
Both moves are atomic on the status, so two reviewers can't decide it twice.

`SandboxUpiRail` stands in for a UPI PSP/bank partner (e.g. via a payment
aggregator's UPI API). It has magic payee IDs for testing, like card sandboxes:
    fail@coinquest     -> declined by the payee's bank
    pending@coinquest  -> stays pending until a webhook or reconciliation
    timeout@coinquest  -> the rail times out (we mark pending, then reconcile)
    outage@coinquest   -> the rail is down (counts towards the circuit breaker)
"""
import asyncio
import hashlib
import json
import logging
import random
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any, AsyncIterator, Dict, Optional

from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError

from ..db import db
from . import audit, game, notify

logger = logging.getLogger(__name__)

RECONCILE_AFTER = timedelta(minutes=2)
DUPLICATE_WINDOW = timedelta(seconds=90)


class RailTimeout(Exception):
    pass


class RailUnavailable(Exception):
    pass


class SandboxUpiRail:
    name = "sandbox-upi"

    async def pay(self, txn: Dict[str, Any]) -> Dict[str, str]:
        payee = txn["recipient"].lower()
        rrn = str(random.randint(10**11, 10**12 - 1))  # UPI retrieval reference number
        if payee == "outage@coinquest":
            raise RailUnavailable("PSP unavailable")
        if payee == "timeout@coinquest":
            raise RailTimeout("No response from PSP")
        if payee == "fail@coinquest":
            return {"status": "failed", "rail_ref": rrn, "reason": "The payee's bank declined this payment"}
        if payee == "pending@coinquest":
            return {"status": "pending", "rail_ref": rrn, "reason": ""}
        return {"status": "success", "rail_ref": rrn, "reason": ""}

    async def status(self, txn: Dict[str, Any]) -> Dict[str, str]:
        """Status enquiry used by reconciliation. The sandbox settles stuck payments as successful."""
        return {"status": "success", "reason": ""}


class CircuitBreaker:
    """Stop calling a failing rail for a while instead of piling up timeouts.

    Per API instance, which is the usual design: each instance learns about an
    outage from its own failures.
    """

    def __init__(self, threshold: int = 3, cooldown: float = 30.0):
        self.threshold, self.cooldown = threshold, cooldown
        self.failures, self.opened_at = 0, 0.0

    @property
    def open(self) -> bool:
        if self.failures < self.threshold:
            return False
        if time.monotonic() - self.opened_at > self.cooldown:
            self.failures = self.threshold - 1  # half-open: let one request through
            return False
        return True

    def success(self):
        self.failures = 0

    def failure(self):
        self.failures += 1
        if self.failures >= self.threshold:
            self.opened_at = time.monotonic()


rail = SandboxUpiRail()
breaker = CircuitBreaker()

UNAVAILABLE = "UPI is temporarily unavailable at the bank. You haven't been charged. Please try again in a minute."
WAITING = "Waiting for the bank to confirm"
# Reasons stored on the payment and shown in the app's history. A held or rejected payment was never
# sent to the rail, which is how we know no money moved. (Failure reasons end without a full stop:
# the receipt and the "Payment failed" alert add their own.)
HELD = "Held for a routine security check. We'll update you within 24 hours; no money has moved."
HOLD_REJECTED = "Stopped after a security check. No money has moved"


# ---------------------------------------------------------------- per-user payment lock

LOCK_TTL = timedelta(seconds=60)  # longer than any rail call; a crashed worker's lock expires
LOCK_WAIT_SECONDS = 5.0
# Gave up waiting for the lock: nothing was created for this request and its key is released. The app
# matches the opening words (pay/amount.tsx) and says nothing was sent. It must never read like IN_PROGRESS
# below, which makes the app wait for a payment: keep "still being processed" out of it, since app builds
# that matched only that phrase would show a pending receipt for a payment that does not exist.
LOCK_BUSY = "Another payment is in progress. Please wait a moment and try again."


@asynccontextmanager
async def user_lock(user_id: str) -> AsyncIterator[None]:
    """Run one payment at a time per user.

    Limit, duplicate and AML checks read the user's earlier payments; without this, parallel
    requests all see the same history and together pass limits none of them could alone."""
    token = uuid.uuid4().hex
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        now = datetime.utcnow()
        try:
            await db.payment_locks.insert_one({"user_id": user_id, "token": token, "expires_at": now + LOCK_TTL})
            break
        except DuplicateKeyError:
            # Take over a lock whose holder died (the TTL monitor only sweeps once a minute).
            await db.payment_locks.delete_one({"user_id": user_id, "expires_at": {"$lt": now}})
            if time.monotonic() > deadline:
                raise HTTPException(status_code=409, detail=LOCK_BUSY)
            await asyncio.sleep(0.1)
    try:
        yield
    finally:
        await db.payment_locks.delete_one({"user_id": user_id, "token": token})


# ---------------------------------------------------------------- idempotency

# An earlier request with the same key is still running and has not stored a payment yet (once it has,
# a retry is answered with that payment: idempotency_answer). The app matches this exact sentence
# (pay/amount.tsx) and then waits for that payment by key instead of paying again, so no other refusal
# may contain it or its "still being processed".
IN_PROGRESS = "This payment is still being processed"
# Nothing is pending, on hold or paid for this key (GET /upi/idempotency/{key}, a 404). The app's receipt
# says "not sent, no money left your account" on these words and on nothing less (pay/success.tsx): a 404
# from anything in front of the API says nothing about the payment.
NO_PAYMENT_FOR_KEY = "No payment was received with this key"


def body_hash(body: Dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


async def idempotency_begin(user_id: str, key: Optional[str], fingerprint: str) -> Optional[Dict[str, Any]]:
    """Reserve `key`. Returns the answer of an earlier request with this key, if it has one: its stored
    response, or the payment it stored (idempotency_answer). Refuses with IN_PROGRESS while it has none."""
    if not key:
        return None
    if not 8 <= len(key) <= 64:
        raise HTTPException(status_code=400, detail="Idempotency-Key must be 8-64 characters")
    try:
        await db.idempotency.insert_one({
            "user_id": user_id, "key": key, "fingerprint": fingerprint, "state": "processing",
            "created_at": datetime.utcnow(), "expires_at": datetime.utcnow() + timedelta(hours=24),
        })
        return None
    except DuplicateKeyError:
        prior = await db.idempotency.find_one({"user_id": user_id, "key": key})
        if prior["fingerprint"] != fingerprint:
            raise HTTPException(status_code=409, detail="This Idempotency-Key was already used for a different payment")
        answer = await idempotency_answer(prior)
        if answer is None:
            raise HTTPException(status_code=409, detail=IN_PROGRESS)
        return {**answer, "replayed": True}


async def idempotency_answer(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """What a key's record answers with, or None while there is nothing to answer with yet.

    A finished record holds the response that was sent.

    A record still "processing" answers with the payment its request stored, as that payment stands
    now. Usually that is a moment inside a running request. But a request can end without finishing
    its record (the worker was killed mid-request, or the write that finishes the record failed), and
    the record then stays "processing" until it expires. The payment must not be hidden behind it: the
    app would wait for a bank that has long answered, and never learn the payment's id to follow it by.
    Until a payment is stored there is nothing to report, and the request is still on its way to one
    or to a refusal.

    Earlier versions could finish a record with no response (a webhook had settled the payment before
    the request did): that one answers with the payment as it stands too. If no payment can be found,
    "we don't know yet" is the only true answer, so it reads as still processing rather than as an
    error or as "nothing was sent"."""
    if row["state"] != "processing" and row.get("response"):
        return row["response"]
    txn = await _payment_of(row)
    return as_response(txn) if txn else None


async def payment_for_key(user_id: str, key: str) -> Optional[Dict[str, Any]]:
    """The payment made with this key that is pending, on hold or paid, if there is one.

    A payment carries its key from the moment it is stored (routers/upi.py), so it can be found
    without the key's record. Failed payments are left out: after a bank outage the key is released
    and the app tries again with it, so a failed payment with this key may belong to an earlier try."""
    return await db.upi_transactions.find_one(
        {"user_id": user_id, "idempotency_key": key, "status": {"$ne": "failed"}}, sort=[("timestamp", -1)],
    )


async def _payment_of(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The payment this key's request stored: the one noted on the record (idempotency_attach), or,
    if the request broke before it could be noted, the one that carries the key."""
    txn = await db.upi_transactions.find_one({"id": row["txn_id"]}) if row.get("txn_id") else None
    return txn or await payment_for_key(row["user_id"], row["key"])


async def idempotency_finish(user_id: str, key: Optional[str], response: Dict[str, Any]):
    if key:
        await db.idempotency.update_one({"user_id": user_id, "key": key}, {"$set": {"state": "done", "response": response}})


async def idempotency_attach(user_id: str, key: Optional[str], txn_id: str):
    """Note the payment on the key's record, so a decision on a held payment can update the key's answer
    (idempotency_refresh). The payment is found without this (_payment_of), so failing here can't orphan it."""
    if key:
        await db.idempotency.update_one({"user_id": user_id, "key": key}, {"$set": {"txn_id": txn_id}})


async def _let_go(user_id: str, key: Optional[str], free_if_failed: bool):
    """End a request that did not finish normally. Its key is released only if no payment is pending, on
    hold or paid for it; otherwise the key is finished with that payment, so retries and the app's
    follow-up check get it instead of "no payment with this key"."""
    if not key:
        return
    row = await db.idempotency.find_one({"user_id": user_id, "key": key, "state": "processing"})
    if not row:
        return
    txn = await _payment_of(row)
    if txn and not (free_if_failed and txn["status"] == "failed"):
        await db.idempotency.update_one(
            {"user_id": user_id, "key": key, "state": "processing"},
            {"$set": {"state": "done", "response": as_response(txn), "txn_id": txn["id"]}},
        )
    else:
        await db.idempotency.delete_one({"user_id": user_id, "key": key, "state": "processing"})


async def idempotency_crashed(user_id: str, key: Optional[str]):
    """After an unexpected error: answer retries with the payment if one was stored, else free the key."""
    await _let_go(user_id, key, free_if_failed=False)


async def idempotency_abort(user_id: str, key: Optional[str]):
    """Release the key of a refused request so the client can retry, e.g. after the rail was down.

    A key is never released while a payment is pending, on hold or paid for it: if the request stored
    one after all, the key is finished with that payment instead (_let_go). A payment that failed
    because the rail was down doesn't hold the key: no money moved, and the app retries with the same
    key. The app's receipt relies on this: a key that answered "processing" (it is reserved before the
    wait for the user's lock) and then 404 is shown as "not sent, no money left your account"
    (pay/success.tsx)."""
    await _let_go(user_id, key, free_if_failed=True)


async def idempotency_refresh(user_id: str, txn_id: str, response: Dict[str, Any]):
    """A held payment was decided after its request had been answered "on hold, no money has moved".
    A retry with the same key must get the decided state, not that old answer."""
    await db.idempotency.update_many({"user_id": user_id, "txn_id": txn_id, "state": "done"}, {"$set": {"response": response}})


# ---------------------------------------------------------------- settlement

def public(txn: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "transaction_id": txn["id"],
        "status": txn["status"],
        "amount": txn["amount"],
        "recipient": txn["recipient"],
        "note": txn.get("note", ""),
        "rail_ref": txn.get("rail_ref"),
        "reason": txn.get("reason"),
        "coins_earned": txn.get("coins_earned", 0),
        "created_at": txn["timestamp"].isoformat() if isinstance(txn.get("timestamp"), datetime) else txn.get("timestamp"),
        "updated_at": txn["updated_at"].isoformat() if isinstance(txn.get("updated_at"), datetime) else txn.get("updated_at"),
    }


def as_response(txn: Dict[str, Any]) -> Dict[str, Any]:
    """A stored payment in the shape of a payment response. No reward: whoever settled it reported that."""
    return {**public(txn), "reward": {}}


async def stored(txn_id: str) -> Dict[str, Any]:
    """The payment as it stands now, for a caller that found it already settled by something else."""
    return as_response(await db.upi_transactions.find_one({"id": txn_id}))


async def settle(txn_id: str, status: str, reason: str = "", source: str = "rail") -> Optional[Dict[str, Any]]:
    """Move a pending payment to success/failed exactly once and apply side effects.

    Returns None if it is no longer pending: a webhook or reconciliation got there first. A caller that
    goes on to answer for the payment must then report what is stored (`stored`), never its own result."""
    assert status in ("success", "failed")
    now = datetime.utcnow()
    txn = await db.upi_transactions.find_one_and_update(
        {"id": txn_id, "status": "pending"},
        {"$set": {"status": status, "reason": reason or None, "updated_at": now, "settled_by": source}},
        return_document=True,
    )
    if not txn:
        return None
    reward: Dict[str, Any] = {}
    if status == "success":
        coins = int(txn["amount"] / 50)
        await db.upi_transactions.update_one({"id": txn_id}, {"$set": {"coins_earned": coins}})
        await db.users.update_one({"id": txn["user_id"]}, {"$inc": {"reward_coins": coins}})
        txn["coins_earned"] = coins
        reward = await game.award(txn["user_id"], "payment_sent")
        await notify.send(txn["user_id"], "debit", f"₹{txn['amount']:,.0f} paid", f"To {txn['recipient']}. UPI ref {txn.get('rail_ref')}.", {"txn_id": txn_id})
    else:
        await notify.send(
            txn["user_id"], "debit", "Payment failed",
            f"₹{txn['amount']:,.0f} to {txn['recipient']} didn't go through: {reason}. If money left your account, your bank reverses it by the next working day.",
            {"txn_id": txn_id},
        )
    await audit.record(f"payment_{status}", txn["user_id"], {"txn_id": txn_id, "amount": txn["amount"], "source": source, "reason": reason})
    return {**public(txn), "reward": reward}


async def _waiting(txn_id: str) -> Optional[Dict[str, Any]]:
    """The rail gave no final answer: note on the payment that it is waiting for the bank, and return
    it as the response. Only if it is still pending. None if something has settled it meanwhile (a
    webhook can arrive before the rail call returns or times out): its status and reason are then the
    bank's final word, which must be reported and never written over."""
    txn = await db.upi_transactions.find_one_and_update(
        {"id": txn_id, "status": "pending"}, {"$set": {"reason": WAITING}}, return_document=True,
    )
    return as_response(txn) if txn else None


async def dispatch(txn: Dict[str, Any]) -> Dict[str, Any]:
    """Send a stored `pending` payment to the rail and apply its answer. The one road to the bank,
    for a payment the user has just made and for a held one that compliance released.

    Raises RailUnavailable when the rail took nothing. What becomes of the payment then is the
    caller's call: a new payment fails while the user is still looking at it; a released one goes
    back on hold for staff to retry."""
    txn_id, uid, amount, recipient = txn["id"], txn["user_id"], txn["amount"], txn["recipient"]
    try:
        answer = await rail.pay(txn)
        breaker.success()
    except RailUnavailable:
        breaker.failure()
        raise
    except RailTimeout:
        breaker.failure()
        # Money may or may not have moved: keep it pending and let the webhook / reconciliation decide.
        return await _waiting(txn_id) or await stored(txn_id)

    await db.upi_transactions.update_one({"id": txn_id}, {"$set": {"rail_ref": answer["rail_ref"]}})
    if answer["status"] == "pending":
        waiting = await _waiting(txn_id)
        if not waiting:
            # The bank's final answer overtook this one: report it, and don't tell the user to wait.
            return await stored(txn_id)
        await notify.send(uid, "debit", "Payment pending", f"₹{amount:,.0f} to {recipient} is waiting for the bank to confirm.", {"txn_id": txn_id})
        return waiting
    # None: a webhook settled it between the rail's answer and ours; report what it decided.
    return await settle(txn_id, answer["status"], answer.get("reason", "")) or await stored(txn_id)


# ---------------------------------------------------------------- compliance decisions on held payments
# Both run under user_lock (see aml.decide) and are atomic on the status, like settle.

async def _back_on_hold(txn_id: str) -> Optional[Dict[str, Any]]:
    """Undo a release that never reached the rail: pending -> on_hold, atomically, so a payment that
    something else has settled meanwhile is left alone. Returns the payment as it was, or None."""
    return await db.upi_transactions.find_one_and_update(
        {"id": txn_id, "status": "pending"},
        {"$set": {"status": "on_hold", "reason": HELD, "updated_at": datetime.utcnow()}, "$unset": {"sent_at": ""}},
    )


def _release_notice(result: Dict[str, Any]) -> str:
    """What became of a released payment, in the notice itself: the user shouldn't have to go and
    find an old payment in their history to learn it."""
    if result["status"] == "success":
        return "It has been paid."
    if result["status"] == "failed":
        why = f": {result['reason']}" if result.get("reason") else ""
        return f"It was sent to the bank but didn't go through{why}. If money left your account, your bank reverses it by the next working day."
    return "It has been sent to your bank, which hasn't confirmed it yet. Your payment history shows the latest status; please don't pay again."


async def release_hold(txn_id: str) -> Optional[Dict[str, Any]]:
    """Compliance cleared a held payment: on_hold -> pending exactly once, then on to the rail.
    Returns None if the payment isn't on hold.

    The payment is only ever left in a state somebody can act on:
    - Until the rail has been called, anything that goes wrong puts it back on hold and is raised
      (RailUnavailable for a bank outage, the error itself otherwise). The user did nothing wrong and
      isn't there to retry, so it must not fail, and it must not sit in `pending` unsent, where
      reconciliation would ask the bank about a payment the bank never got. Staff release it again.
    - Once the rail has been called, the release has happened and this returns the payment as it
      stands, even if something broke after that: the payment is pending or settled, and a pending
      one is settled by the bank's webhook or by reconciliation, like any other."""
    if breaker.open:
        raise RailUnavailable("circuit breaker open")
    now = datetime.utcnow()
    txn = await db.upi_transactions.find_one_and_update(
        {"id": txn_id, "status": "on_hold"},
        # `timestamp` stays the moment the user paid: limits already count it from then.
        {"$set": {"status": "pending", "reason": WAITING, "updated_at": now, "sent_at": now}},
        return_document=True,
    )
    if not txn:
        return None
    uid, details = txn["user_id"], {"txn_id": txn_id, "amount": txn["amount"]}
    try:
        # Entries in the user's own trail carry no request: the reviewer's IP and device aren't the user's.
        await audit.record("payment_released", uid, details)
    except BaseException:  # a cancelled request included: nothing has been sent yet
        await _back_on_hold(txn_id)
        raise
    try:
        result = await dispatch(txn)
    except RailUnavailable:
        # The rail took nothing.
        if await _back_on_hold(txn_id):
            await audit.record("payment_on_hold", uid, {**details, "why": "rail_unavailable"})
            raise
        # Something settled it after all (a webhook), so the rail did have it: report that state.
        result = await stored(txn_id)
    except Exception:
        # The rail was called and we don't know what it did, or its answer was being applied. Either
        # way the payment has left hold; say what is stored rather than leave the hold's old answers
        # ("no money has moved") standing.
        logger.exception("Release of %s broke after the payment was sent to the rail", txn_id)
        result = await stored(txn_id)
    try:
        # Their own notice, as the hold had: settle's "paid"/"failed" is a debit alert the user may
        # have switched off, and a timeout sends nothing.
        await notify.send(
            uid, "security", "Security check complete",
            f"₹{txn['amount']:,.0f} to {txn['recipient']} passed our check and is no longer on hold. {_release_notice(result)}",
            {"txn_id": txn_id},
        )
    except Exception:
        logger.exception("Could not tell the user that %s was released", txn_id)
    await idempotency_refresh(uid, txn_id, result)
    return result


async def reject_hold(txn_id: str) -> Optional[Dict[str, Any]]:
    """Compliance refused a held payment: on_hold -> failed exactly once. It was never sent, so no
    money moved, and as a failed payment it stops counting towards the user's limits.
    Returns None if the payment isn't on hold."""
    txn = await db.upi_transactions.find_one_and_update(
        {"id": txn_id, "status": "on_hold"},
        {"$set": {"status": "failed", "reason": HOLD_REJECTED, "updated_at": datetime.utcnow(), "settled_by": "compliance"}},
        return_document=True,
    )
    if not txn:
        return None
    uid = txn["user_id"]
    # The account may have been deleted while the payment was held (the record is kept by law):
    # then there is nobody to tell, and nothing new about them should be stored.
    if await db.users.find_one({"id": uid}):
        await notify.send(
            uid, "security", "Payment cancelled",
            f"₹{txn['amount']:,.0f} to {txn['recipient']} was on hold for a security check and has been cancelled. No money has moved.",
            {"txn_id": txn_id},
        )
    await audit.record("payment_failed", uid, {"txn_id": txn_id, "amount": txn["amount"], "source": "compliance", "reason": HOLD_REJECTED})
    result = {**public(txn), "reward": {}}
    await idempotency_refresh(uid, txn_id, result)
    return result


async def reconcile_stale(user_id: Optional[str] = None) -> int:
    """Ask the rail about payments stuck in pending (e.g. a webhook never arrived)."""
    cutoff = datetime.utcnow() - RECONCILE_AFTER
    # A payment released from hold is old by `timestamp` the moment it is sent. Go by `sent_at` for
    # those, or we'd ask the rail about a payment still on its way there and settle it on that answer.
    query: Dict[str, Any] = {"status": "pending", "timestamp": {"$lte": cutoff}, "sent_at": {"$not": {"$gt": cutoff}}}
    if user_id:
        query["user_id"] = user_id
    settled = 0
    async for txn in db.upi_transactions.find(query):
        try:
            answer = await rail.status(txn)
        except (RailTimeout, RailUnavailable):
            continue
        if answer["status"] in ("success", "failed") and await settle(txn["id"], answer["status"], answer.get("reason", ""), source="reconcile"):
            settled += 1
    return settled


def new_txn_id() -> str:
    return f"UPI{uuid.uuid4().hex[:12].upper()}"
