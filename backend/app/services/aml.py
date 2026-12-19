"""Anti-money-laundering transaction monitoring.

A small, explainable rule engine run before every outgoing payment. Each rule
returns a severity:
- "review": the payment goes ahead and an alert is raised for compliance staff
- "hold":   the payment is not sent; it waits for compliance review

Alerts land in `aml_alerts` (see GET /api/admin/aml/alerts) and stay "open"
until compliance staff decide them (`decide`, POST /api/admin/aml/alerts/{id}/decision).
That decision is the only way a held payment, or an identity check sent to
review, moves on. A real deployment would also file Suspicious Transaction
Reports with FIU-IND from this queue.
"""
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from fastapi import HTTPException, Request

from ..db import db
from . import audit, kyc, payments, pci

LARGE_AMOUNT = 50_000
NEW_PAYEE_LARGE = 20_000
STRUCTURING_BAND = (9_000, 10_000)  # many payments just under a round threshold
STRUCTURING_COUNT = 3
VELOCITY_COUNT = 6
VELOCITY_WINDOW = timedelta(minutes=10)


async def evaluate(user: dict, amount: float, recipient: str) -> Dict:
    now = datetime.utcnow()
    uid = user["id"]
    hits: List[Dict[str, str]] = []
    # These rules look at what the user sends. Money received sits in the same collection as
    # "upi_receive" and must never count as the user's own payments.
    sent = {"user_id": uid, "type": "upi_send"}

    recent = await db.upi_transactions.count_documents({**sent, "timestamp": {"$gte": now - VELOCITY_WINDOW}})
    if recent + 1 >= VELOCITY_COUNT:
        hits.append({"rule": "velocity", "severity": "review", "why": f"{recent + 1} payments in 10 minutes"})

    if amount >= LARGE_AMOUNT:
        hits.append({"rule": "large_amount", "severity": "review", "why": f"Single payment of ₹{amount:,.0f}"})

    lo, hi = STRUCTURING_BAND
    if lo <= amount < hi:
        near = await db.upi_transactions.count_documents({
            **sent, "timestamp": {"$gte": now - timedelta(hours=24)}, "amount": {"$gte": lo, "$lt": hi},
        })
        if near + 1 >= STRUCTURING_COUNT:
            hits.append({"rule": "structuring", "severity": "hold", "why": f"{near + 1} payments just under ₹10,000 in 24 hours"})

    if amount >= NEW_PAYEE_LARGE:
        paid_before = await db.upi_transactions.count_documents({**sent, "recipient": recipient, "status": "success"})
        if not paid_before:
            hits.append({"rule": "new_payee_large", "severity": "review", "why": f"First payment to {recipient} is ₹{amount:,.0f}"})

    outcome = "hold" if any(h["severity"] == "hold" for h in hits) else "review" if hits else "allow"
    return {"outcome": outcome, "hits": hits}


async def raise_alert(user_id: str, txn_id: str, amount: float, recipient: str, result: Dict) -> str:
    alert_id = f"AML{uuid.uuid4().hex[:10].upper()}"
    await db.aml_alerts.insert_one({
        "id": alert_id,
        "user_id": user_id,
        "txn_id": txn_id,
        "amount": amount,
        "recipient": recipient,
        "outcome": result["outcome"],
        "rules": result["hits"],
        "status": "open",
        "created_at": datetime.utcnow(),
    })
    return alert_id


# ---------------------------------------------------------------- compliance decisions

RAIL_DOWN = "UPI is unavailable at the bank right now. The payment is still on hold and this alert is still open. Release it again in a few minutes."


def allowed_actions(alert: Dict[str, Any], user: Optional[dict], txn: Optional[dict]) -> List[str]:
    """What staff can do with an open alert depends on what it is about, as things stand now."""
    if alert.get("txn_id"):
        if txn and txn["status"] == "on_hold":
            # A deleted account can't send money any more: its held payment can only be cancelled.
            return ["release", "reject"] if user else ["reject"]
        return ["dismiss"]  # flagged but allowed ("review"), so the payment has already gone ahead
    screening = any(r.get("rule") == "name_screening" for r in alert.get("rules", []))
    if screening and user and user.get("kyc", {}).get("status") == "review":
        return ["approve", "reject"]
    return ["dismiss"]  # nothing left to decide, e.g. the account was deleted


async def _open_alert(alert_id: str) -> Dict[str, Any]:
    alert = await db.aml_alerts.find_one({"id": alert_id})
    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found")
    if alert["status"] != "open":
        raise HTTPException(status_code=409, detail=f"This alert was already decided ({alert.get('decision')}).")
    return alert


async def decide(alert_id: str, action: str, note: str, request: Optional[Request] = None) -> Dict[str, Any]:
    """Carry out a compliance decision on an open alert, then close the alert.

    release  a held payment goes to the bank like any other (payments.release_hold)
    reject   a held payment is cancelled, or an identity check under review fails (if the user
             submits again, that check comes back for review: see kyc.decide_review)
    approve  an identity check under review is verified
    dismiss  reviewed, nothing to do: the payment had gone ahead

    A decision that can't be carried out changes nothing and leaves the alert open, so it can be
    decided again. That includes a release while the rail is down, and one that breaks before the
    payment has reached the rail: the payment is back on hold (payments.release_hold)."""
    uid = (await _open_alert(alert_id))["user_id"]
    # One decision at a time per user, and never alongside a payment of theirs. A second reviewer
    # waits here, then finds the alert closed.
    async with payments.user_lock(uid):
        alert = await _open_alert(alert_id)
        user = await db.users.find_one({"id": uid})
        txn = await db.upi_transactions.find_one({"id": alert["txn_id"]}) if alert.get("txn_id") else None
        allowed = allowed_actions(alert, user, txn)
        if action not in allowed:
            raise HTTPException(status_code=400, detail=f"'{action}' doesn't apply to this alert. It can be decided with: {' or '.join(allowed)}.")

        result: Dict[str, Any] = {}
        if txn and action in ("release", "reject"):
            try:
                payment = await (payments.release_hold if action == "release" else payments.reject_hold)(txn["id"])
            except payments.RailUnavailable:
                raise HTTPException(status_code=503, detail=RAIL_DOWN)
            if payment is None:
                # The atomic move found the payment already off hold. Never close an alert on a move that didn't happen.
                raise HTTPException(status_code=409, detail="This payment is no longer on hold")
            result["payment"] = {k: v for k, v in payment.items() if k != "reward"}
        elif action in ("approve", "reject"):
            status = await kyc.decide_review(uid, approve=action == "approve")
            if status is None:
                raise HTTPException(status_code=409, detail="This identity check is no longer under review")
            result["kyc_status"] = status

        note = pci.mask_card_numbers(note)
        closed = await db.aml_alerts.find_one_and_update(
            {"id": alert_id, "status": "open"},
            {"$set": {"status": "closed", "decision": action, "note": note, "decided_at": datetime.utcnow()}},
            return_document=True,
        )
        # Recorded against no user: the user's own security log (and data export) must not show the
        # reviewer's note, IP or device.
        outcome = result["payment"]["status"] if "payment" in result else result.get("kyc_status")
        await audit.record(
            "aml_alert_decided", None,
            {"alert_id": alert_id, "decision": action, "note": note, "subject_user_id": uid, "txn_id": alert.get("txn_id"), "outcome": outcome},
            request,
        )
    closed.pop("_id", None)
    return {"alert": closed, **result}
