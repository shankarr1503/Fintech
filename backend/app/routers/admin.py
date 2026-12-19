"""Operations endpoints for compliance staff. Disabled unless ADMIN_API_KEY is set."""
import hmac
from typing import Annotated, Any, Callable, Dict, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.routing import APIRoute
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, StringConstraints

from ..config import settings
from ..db import db
from ..services import aml, audit, payments
from ..services.sample_data import purge_sample_data


def _check(key: str | None):
    if not settings.admin_api_key:
        raise HTTPException(status_code=404, detail="Not found")
    if not key or not hmac.compare_digest(key, settings.admin_api_key):
        raise HTTPException(status_code=401, detail="Invalid admin key")


class AdminRoute(APIRoute):
    """Checks X-Admin-Key before anything else happens on an admin route.

    As a parameter of each handler the key was checked only after the request had been validated, so
    a caller with no key (or with the admin API switched off) could read the 422 to learn that an
    endpoint exists and what it accepts. Here it runs before the body is even parsed."""

    def get_route_handler(self) -> Callable:
        handler = super().get_route_handler()

        async def guarded(request: Request):
            _check(request.headers.get("x-admin-key"))
            return await handler(request)

        return guarded


# The dependency checks nothing (AdminRoute has already); it lists the header in the API docs.
router = APIRouter(
    prefix="/admin", tags=["admin"], route_class=AdminRoute,
    dependencies=[Depends(APIKeyHeader(name="X-Admin-Key", auto_error=False))],
)


@router.get("/audit/verify")
async def verify_audit_chain():
    """Recompute the audit hash chain; reports the first tampered entry, if any."""
    return await audit.verify_chain()


ALERT_KINDS: Dict[str, Dict[str, Any]] = {
    "held_payment": {"outcome": "hold"},  # waits for release or reject
    "identity_check": {"txn_id": None},  # a KYC name-screening review: approve or reject
    "flagged_payment": {"outcome": "review", "txn_id": {"$ne": None}},  # went ahead; only to be dismissed
}
ALERTS_PAGE = 200


@router.get("/aml/alerts")
async def aml_alerts(
    status: Literal["open", "closed"] = "open",
    kind: Optional[Literal["held_payment", "identity_check", "flagged_payment"]] = None,
    limit: Annotated[int, Query(ge=1, le=ALERTS_PAGE)] = ALERTS_PAGE,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    """Payments and identity checks flagged for the compliance team: the open queue, or with
    status=closed the decided ones (each with its decision, note and decided_at).

    This list is how staff find what to decide, so nothing may drop off the end of it. The open
    queue comes oldest first: what has waited longest, and is closest to the time the user was
    promised, is on the first page. `kind` narrows it to what somebody is waiting on (held payments,
    identity checks) or to flagged payments that went ahead; `limit` and `offset` page through the
    rest. Closed alerts come most recently decided first."""
    query = {"status": status, **ALERT_KINDS.get(kind or "", {})}
    order = [("created_at", 1), ("id", 1)] if status == "open" else [("decided_at", -1), ("id", 1)]
    rows = await db.aml_alerts.find(query).sort(order).skip(offset).limit(limit).to_list(limit)
    for r in rows:
        r.pop("_id", None)
    return rows


class AlertDecision(BaseModel):
    action: Literal["release", "reject", "approve", "dismiss"]
    # Why the reviewer decided this way. Kept on the alert and in the audit trail; never shown to the user.
    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)]


@router.post("/aml/alerts/{alert_id}/decision")
async def decide_aml_alert(alert_id: str, body: AlertDecision, request: Request):
    """Decide an open alert, which closes it. Without this a held payment or an identity check under
    review never moves on.

    A held payment: release (send it to the bank) or reject (cancel it; no money has moved).
    An identity check under review: approve or reject (the user can then submit again, and that
    submission comes back here for review rather than being verified automatically).
    A flagged payment that went ahead: dismiss. An alert that is already closed answers 409."""
    return await aml.decide(alert_id, body.action, body.note, request)


@router.post("/payments/reconcile")
async def reconcile():
    """Settle payments stuck in pending (run on a schedule, e.g. every minute)."""
    return {"settled": await payments.reconcile_stale()}


@router.post("/sample-data/purge")
async def purge_samples(apply: bool = False, untagged_signup_rows: bool = False):
    """Remove seeded sample transactions, debts and savings goals from a database that has left demo mode.

    A dry run unless apply=true. untagged_signup_rows=true also covers accounts seeded before sample rows were flagged."""
    if settings.demo_mode:
        raise HTTPException(status_code=409, detail="Demo mode is on, and sample data belongs there. Nothing was removed.")
    counts = await purge_sample_data(apply=apply, untagged_signup_rows=untagged_signup_rows)
    return {"applied": apply, "removed" if apply else "would_remove": counts}
