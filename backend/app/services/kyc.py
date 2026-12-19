"""KYC tiers and the identity-verification provider adapter.

Tiers follow the spirit of RBI's minimum-KYC rules: unverified users get small
limits; full KYC (PAN verified against the name, plus Aadhaar e-KYC consent)
unlocks normal UPI limits.

`SandboxKycProvider` stands in for a real provider (e.g. a PAN verification /
DigiLocker / Aadhaar e-KYC API). Swap it via `get_provider()` in production.
"""
import re
import uuid
from datetime import date, datetime
from typing import Dict, Optional

from ..db import db
from ..utils import ist_day_start_utc, ist_month_start_utc
from . import audit, notify

PAN_RE = re.compile(r"^[A-Z]{3}P[A-Z]\d{4}[A-Z]$")  # 4th letter P = individual

TIERS: Dict[str, Dict[str, int]] = {
    # per transaction, per day, per calendar month (₹)
    "none": {"per_txn": 5_000, "per_day": 10_000, "per_month": 10_000},
    "verified": {"per_txn": 100_000, "per_day": 100_000, "per_month": 1_000_000},
}

# Sandbox name-screening list (stand-in for a sanctions/PEP database).
SCREENING_LIST = {"SANCTIONED PERSON", "TEST PEP"}

# Shown to the user while an identity check waits for compliance staff.
NEEDS_REVIEW = "Needs a manual check by our compliance team"
# Shown to the user when compliance turns down a name-screening review. Deliberately says nothing
# about screening lists or why: the user can check their details and submit again.
REVIEW_REJECTED = "We couldn't verify your identity with the details you gave. Please check them and submit again."


def mask_pan(pan: str) -> str:
    return "XXXXX" + pan[5:9] + pan[9]


def age_on(dob: date, today: Optional[date] = None) -> int:
    today = today or date.today()
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


class SandboxKycProvider:
    """Deterministic test behaviour, like a payment sandbox's magic values:
    - PAN ending in 'X' -> name doesn't match PAN records
    - names on SCREENING_LIST -> sent to manual review
    - everything else -> verified
    """

    name = "sandbox"

    async def verify(self, pan: str, full_name: str, dob: date) -> Dict[str, str]:
        ref = f"KYC{uuid.uuid4().hex[:10].upper()}"
        if pan.endswith("X"):
            return {"status": "failed", "reason": "Name doesn't match PAN records", "ref": ref}
        if full_name.upper() in SCREENING_LIST:
            return {"status": "review", "reason": NEEDS_REVIEW, "ref": ref}
        return {"status": "verified", "reason": "", "ref": ref}


def get_provider():
    return SandboxKycProvider()


def tier_of(user: dict) -> str:
    return "verified" if user.get("kyc", {}).get("status") == "verified" else "none"


async def notify_verified(user_id: str):
    await notify.send(user_id, "security", "KYC complete", "Your identity is verified. Your payment limits are now ₹1,00,000 a day.")


async def open_review(user_id: str, ref: str, why: str):
    """Put an identity check in the compliance queue. The alert is the only handle staff have on a
    review (aml.decide), so it must exist before the user's status says "review"."""
    await db.aml_alerts.insert_one({
        "id": f"AML{ref[3:]}", "user_id": user_id, "txn_id": None, "amount": 0, "recipient": None,
        "outcome": "review", "rules": [{"rule": "name_screening", "severity": "review", "why": why}],
        "status": "open", "created_at": datetime.utcnow(),
    })


async def decide_review(user_id: str, approve: bool) -> Optional[str]:
    """Compliance decided a name-screening review: review -> verified, or review -> failed so the
    user can submit again. Atomic on the status. Returns the new status, or None if the user isn't
    under review.

    A rejection is remembered on the record (`screening_rejected_at`): the provider screens the name
    as typed, so without it the user could submit again with the name changed a little and be
    verified with nobody looking. Later submissions go back to review instead (routers/kyc.py)."""
    now = datetime.utcnow().isoformat()
    if approve:
        change = {"kyc.status": "verified", "kyc.reason": None, "kyc.verified_at": now}
    else:
        change = {"kyc.status": "failed", "kyc.reason": REVIEW_REJECTED, "kyc.screening_rejected_at": now}
    user = await db.users.find_one_and_update({"id": user_id, "kyc.status": "review"}, {"$set": change}, return_document=True)
    if not user:
        return None
    record = user["kyc"]
    # In the user's own trail, so no request: the reviewer's IP and device aren't the user's.
    await audit.record("kyc_" + record["status"], user_id, {"ref": record.get("provider_ref"), "pan": record.get("masked_pan"), "source": "compliance"})
    if approve:
        await notify_verified(user_id)
    else:
        await notify.send(user_id, "security", "Identity check not completed", REVIEW_REJECTED)
    return record["status"]


async def spent_since(user_id: str, since: datetime) -> float:
    """Money the user has sent or committed to send (completed, pending or held) since `since`."""
    total = 0.0
    # Limits are on money going out. Incoming payments ("upi_receive") share this collection
    # and must not use up what the user can send.
    async for t in db.upi_transactions.find({
        "user_id": user_id,
        "type": "upi_send",
        "timestamp": {"$gte": since},
        "status": {"$in": ["success", "pending", "on_hold"]},
    }):
        total += t.get("amount", 0)
    return total


async def usage(user: dict) -> Dict[str, float]:
    # Limits reset at midnight in India, not at 05:30 (UTC midnight).
    day, month = ist_day_start_utc(), ist_month_start_utc()
    return {"today": await spent_since(user["id"], day), "this_month": await spent_since(user["id"], month)}


async def check_limits(user: dict, amount: float) -> Optional[str]:
    """Return a user-facing reason if this payment exceeds the user's KYC tier limits."""
    tier = tier_of(user)
    limits = TIERS[tier]
    used = await usage(user)
    hint = " Complete KYC to raise your limits." if tier == "none" else ""
    if amount > limits["per_txn"]:
        return f"₹{limits['per_txn']:,} is the most you can send in one payment.{hint}"
    if used["today"] + amount > limits["per_day"]:
        return f"This would take you over your ₹{limits['per_day']:,} daily limit.{hint}"
    if used["this_month"] + amount > limits["per_month"]:
        return f"This would take you over your ₹{limits['per_month']:,} monthly limit.{hint}"
    return None
