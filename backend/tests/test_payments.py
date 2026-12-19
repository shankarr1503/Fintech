"""Payments: states, idempotency, duplicates, step-up, KYC limits, AML, webhooks, reconciliation, outages."""
import asyncio
import hashlib
import hmac
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.db import db
from app.main import app
from app.services import payments

ADMIN = {"X-Admin-Key": "test-admin-key"}
SECRET = "test-webhook-secret"
_phone = iter(range(9200000001, 9200009999))


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def run(coro):
    return asyncio.run(coro)


def new_user(client, kyc=False, pin="4826"):
    phone = str(next(_phone))
    code = client.post("/api/auth/send-otp", json={"phone": phone}).json()["demo_otp"]
    res = client.post("/api/auth/verify-otp", json={"phone": phone, "otp": code, "accept_terms": "2026-10", "confirm_age": True}).json()
    h = {"Authorization": f"Bearer {res['token']}"}
    assert client.post("/api/auth/pin", json={"pin": pin}, headers=h).status_code == 200
    uid = res["user"]["id"]
    if kyc:
        pan = "ABCP" + "E" + str(1000 + int(phone[-4:]) % 9000).zfill(4) + "F"
        r = client.post("/api/kyc/submit", json={"user_id": uid, "pan": pan, "full_name": "Test User", "dob": "1990-01-01", "consent": True}, headers=h)
        assert r.json()["status"] == "verified", r.json()
    return uid, h


def step_up(client, h, pin="4826"):
    return {**h, "X-Step-Up-Token": client.post("/api/auth/pin/verify", json={"pin": pin}, headers=h).json()["step_up_token"]}


def pay(client, uid, h, amount, to="rahul@paytm", key=None, **extra):
    headers = {**h, "Idempotency-Key": key} if key else h
    return client.post("/api/upi/send-money", json={"user_id": uid, "recipient_upi": to, "amount": amount, **extra}, headers=headers)


def webhook(client, event, ts=None, secret=SECRET):
    raw = json.dumps(event).encode()
    ts = str(ts or int(time.time()))
    sig = hmac.new(secret.encode(), ts.encode() + b"." + raw, hashlib.sha256).hexdigest()
    return client.post("/api/webhooks/upi", content=raw, headers={"X-Timestamp": ts, "X-Signature": sig, "Content-Type": "application/json"})


@contextmanager
def waiting_its_turn(client, uid, h, amount, key):
    """A payment request that has reserved its key and is waiting behind another payment of the user's:
    what a running request looks like from outside until it has stored its payment. Yields the future
    holding its answer; on exit the other payment ends and the request goes through."""
    run(db.payment_locks.insert_one({"user_id": uid, "token": "other", "expires_at": datetime.utcnow() + timedelta(seconds=30)}))
    with ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(pay, client, uid, h, amount, key=key)
        try:
            while client.get(f"/api/upi/idempotency/{key}", headers=h).status_code != 200:
                assert not request.done(), request.result().json()
                time.sleep(0.02)
            yield request
        finally:
            run(db.payment_locks.delete_many({"user_id": uid, "token": "other"}))


def receive(client, uid, amount, sender="priya@okaxis"):
    """Money arriving in the user's account, as the provider's webhook reports it."""
    event = {"event_id": uuid.uuid4().hex, "type": "payment.received", "user_id": uid, "amount": amount, "from": sender, "rail_ref": f"in-{uuid.uuid4().hex[:10]}"}
    assert webhook(client, event).json() == {"received": True}


# ---------------------------------------------------------------- idempotency & duplicates

def test_same_idempotency_key_returns_the_same_payment(client):
    uid, h = new_user(client)
    key = uuid.uuid4().hex
    first = pay(client, uid, h, 300, key=key)
    again = pay(client, uid, h, 300, key=key)
    assert first.status_code == again.status_code == 200
    assert first.json()["transaction_id"] == again.json()["transaction_id"]
    assert again.headers.get("Idempotent-Replayed") == "true"
    assert run(db.upi_transactions.count_documents({"user_id": uid})) == 1
    assert pay(client, uid, h, 301, key=key).status_code == 409  # same key, different payment
    assert client.get(f"/api/upi/idempotency/{key}", headers=h).json()["transaction_id"] == first.json()["transaction_id"]


def test_accidental_duplicate_needs_confirmation(client):
    uid, h = new_user(client)
    assert pay(client, uid, h, 250).status_code == 200
    dup = pay(client, uid, h, 250)
    assert dup.status_code == 409 and "a moment ago" in dup.json()["detail"]
    assert pay(client, uid, h, 250, confirm_duplicate=True).status_code == 200


# ---------------------------------------------------------------- step-up & KYC

def test_large_payments_need_a_fresh_pin(client):
    uid, h = new_user(client)
    res = pay(client, uid, h, 2500)
    assert res.status_code == 428
    assert pay(client, uid, step_up(client, h), 2500).status_code == 200


def test_unverified_users_have_small_limits_until_kyc(client):
    uid, h = new_user(client)
    over = pay(client, uid, step_up(client, h), 6000)
    assert over.status_code == 403 and "Complete KYC" in over.json()["detail"]
    status = client.get(f"/api/kyc/status/{uid}", headers=h).json()
    assert status["tier"] == "none" and status["limits"]["per_txn"] == 5000

    pan = "ABCPE7777F"
    r = client.post("/api/kyc/submit", json={"user_id": uid, "pan": pan, "full_name": "Asha  Rao", "dob": "1992-05-17", "consent": True}, headers=h).json()
    assert r == {"status": "verified", "reason": None, "masked_pan": "XXXXX7777F"}
    stored = run(db.users.find_one({"id": uid}))["kyc"]
    assert pan not in json.dumps(stored, default=str) and stored["pan_encrypted"].startswith("v1:")
    assert pay(client, uid, step_up(client, h), 6000).status_code == 200


def test_money_received_does_not_use_up_sending_limits(client):
    uid, h = new_user(client)
    receive(client, uid, 9900)  # nearly the whole ₹10,000 daily limit, but coming in
    assert pay(client, uid, h, 500).status_code == 200
    # The KYC screen shows the same numbers the limit check uses: money sent only.
    assert client.get(f"/api/kyc/status/{uid}", headers=h).json()["used"] == {"today": 500, "this_month": 500}
    assert pay(client, uid, step_up(client, h), 4800).status_code == 200
    assert pay(client, uid, step_up(client, h), 4700).status_code == 200
    receive(client, uid, 3000)
    assert client.get(f"/api/kyc/status/{uid}", headers=h).json()["used"] == {"today": 10000, "this_month": 10000}
    # What the user sent still counts in full.
    over = pay(client, uid, h, 100)
    assert over.status_code == 403 and "daily limit" in over.json()["detail"]

@pytest.mark.parametrize(
    "body,code,msg",
    [
        ({"pan": "ABCDE1234F"}, 400, "individual PAN"),  # 4th letter must be P
        ({"pan": "ABCPE1234F", "dob": "2012-01-01"}, 400, "18 or older"),
        ({"pan": "ABCPE1234F", "consent": False}, 400, "consent"),
    ],
)
def test_kyc_validation(client, body, code, msg):
    uid, h = new_user(client)
    payload = {"user_id": uid, "pan": "ABCPE1234F", "full_name": "A Person", "dob": "1990-01-01", "consent": True, **body}
    res = client.post("/api/kyc/submit", json=payload, headers=h)
    assert res.status_code == code and msg in res.json()["detail"]


def test_kyc_name_mismatch_and_pan_reuse(client):
    uid, h = new_user(client)
    bad = client.post("/api/kyc/submit", json={"user_id": uid, "pan": "ABCPE1234X", "full_name": "A Person", "dob": "1990-01-01", "consent": True}, headers=h).json()
    assert bad["status"] == "failed" and "doesn't match" in bad["reason"]
    other, h2 = new_user(client)
    client.post("/api/kyc/submit", json={"user_id": other, "pan": "ABCPE5555F", "full_name": "B Person", "dob": "1990-01-01", "consent": True}, headers=h2)
    reuse = client.post("/api/kyc/submit", json={"user_id": uid, "pan": "ABCPE5555F", "full_name": "A Person", "dob": "1990-01-01", "consent": True}, headers=h)
    assert reuse.status_code == 409


# ---------------------------------------------------------------- AML

def test_structuring_pattern_is_held_for_review(client):
    uid, h = new_user(client, kyc=True)
    for i in range(2):
        assert pay(client, uid, step_up(client, h), 9500 + i, to=f"p{i}@okaxis").json()["status"] == "success"
    held = pay(client, uid, step_up(client, h), 9600, to="p9@okaxis")
    assert held.status_code == 202 and held.json()["status"] == "on_hold"
    alerts = client.get("/api/admin/aml/alerts", headers=ADMIN).json()
    assert any(a["user_id"] == uid and a["rules"][0]["rule"] == "structuring" for a in alerts)
    notes = client.get(f"/api/notifications/{uid}", headers=h).json()["items"]
    assert any(n["title"] == "Payment held for review" for n in notes)


def test_money_received_just_under_10k_is_not_structuring(client):
    uid, h = new_user(client, kyc=True)
    for i in range(3):
        receive(client, uid, 9500 + i)
    # Three such payments came in; the user has sent none, so the first two they send are fine.
    for i in range(2):
        res = pay(client, uid, step_up(client, h), 9600 + i, to=f"q{i}@okaxis")
        assert res.status_code == 200 and res.json()["status"] == "success"
    assert run(db.aml_alerts.count_documents({"user_id": uid})) == 0
    # The rule still fires on the third one the user sends.
    held = pay(client, uid, step_up(client, h), 9700, to="q9@okaxis")
    assert held.status_code == 202 and held.json()["status"] == "on_hold"
    alert = run(db.aml_alerts.find_one({"user_id": uid}))
    assert alert["rules"][0]["rule"] == "structuring" and alert["rules"][0]["why"].startswith("3 payments")


def test_money_received_does_not_count_towards_velocity(client):
    uid, h = new_user(client)
    for i in range(6):
        receive(client, uid, 200 + i)
    # Six payments came in within minutes; five sent on top of them is still under the rule.
    for i in range(5):
        assert pay(client, uid, h, 100 + i, to=f"v{i}@okaxis").json()["status"] == "success"
    assert run(db.aml_alerts.count_documents({"user_id": uid})) == 0
    # The sixth payment the user sends in ten minutes is flagged, and still goes through.
    sixth = pay(client, uid, h, 110, to="v9@okaxis").json()
    assert sixth["status"] == "success"
    alert = run(db.aml_alerts.find_one({"user_id": uid}))
    assert alert["txn_id"] == sixth["transaction_id"] and alert["outcome"] == "review"
    assert alert["rules"] == [{"rule": "velocity", "severity": "review", "why": "6 payments in 10 minutes"}]


def test_large_first_payment_to_new_payee_is_flagged_but_allowed(client):
    uid, h = new_user(client, kyc=True)
    res = pay(client, uid, step_up(client, h), 25000, to="newshop@okicici")
    assert res.json()["status"] == "success"
    alerts = client.get("/api/admin/aml/alerts", headers=ADMIN).json()
    assert any(a["user_id"] == uid and a["outcome"] == "review" for a in alerts)


# ---------------------------------------------------------------- states, webhooks, reconciliation

def test_declined_payment_is_failed_with_reason_and_no_coins(client):
    uid, h = new_user(client)
    res = pay(client, uid, h, 400, to="fail@coinquest").json()
    assert res["status"] == "failed" and "declined" in res["reason"]
    assert res["coins_earned"] == 0
    assert client.get(f"/api/upi/transactions/{res['transaction_id']}", headers=h).json()["status"] == "failed"


def test_pending_payment_settles_once_via_signed_webhook(client):
    uid, h = new_user(client)
    res = pay(client, uid, h, 600, to="pending@coinquest")
    assert res.status_code == 202 and res.json()["status"] == "pending"
    ref = res.json()["rail_ref"]
    event = {"event_id": uuid.uuid4().hex, "type": "payment.updated", "rail_ref": ref, "status": "success"}

    assert webhook(client, event, secret="wrong").status_code == 401
    assert webhook(client, event, ts=int(time.time()) - 3600).status_code == 400
    assert webhook(client, event).json()["applied"] is True
    assert webhook(client, event).json()["duplicate"] is True  # provider retry
    late = {**event, "event_id": uuid.uuid4().hex, "status": "failed"}
    assert webhook(client, late).json()["applied"] is False  # out of order: can't undo success

    txn = client.get(f"/api/upi/transactions/{res.json()['transaction_id']}", headers=h).json()
    assert txn["status"] == "success" and txn["coins_earned"] == 12
    notes = client.get(f"/api/notifications/{uid}", headers=h).json()["items"]
    assert sum(1 for n in notes if n["title"] == "₹600 paid") == 1


def test_timeout_stays_pending_then_reconciles(client):
    uid, h = new_user(client)
    res = pay(client, uid, h, 700, to="timeout@coinquest")
    assert res.status_code == 202 and res.json()["status"] == "pending"
    txn_id = res.json()["transaction_id"]
    run(db.upi_transactions.update_one({"id": txn_id}, {"$set": {"timestamp": datetime.utcnow() - timedelta(minutes=5)}}))
    assert client.post("/api/admin/payments/reconcile", headers=ADMIN).json()["settled"] >= 1
    assert client.get(f"/api/upi/transactions/{txn_id}", headers=h).json()["status"] == "success"


def test_rail_outage_trips_the_circuit_breaker(client):
    uid, h = new_user(client)
    try:
        for i in range(3):
            r = pay(client, uid, h, 100 + i, to="outage@coinquest")
            assert r.status_code == 503 and "haven't been charged" in r.json()["detail"]
        # Breaker open: even a healthy payee is refused fast, nothing is created.
        before = run(db.upi_transactions.count_documents({"user_id": uid}))
        assert pay(client, uid, h, 150).status_code == 503
        assert run(db.upi_transactions.count_documents({"user_id": uid})) == before
    finally:
        payments.breaker.success()
    assert pay(client, uid, h, 160).status_code == 200


def test_incoming_money_creates_credit_alert(client):
    uid, h = new_user(client)
    event = {"event_id": uuid.uuid4().hex, "type": "payment.received", "user_id": uid, "amount": 1500, "from": "priya@okaxis", "rail_ref": "998877"}
    assert webhook(client, event).status_code == 200
    notes = client.get(f"/api/notifications/{uid}", headers=h).json()["items"]
    assert any(n["kind"] == "credit" and "₹1,500" in n["title"] for n in notes)


def test_card_numbers_in_notes_are_masked(client):
    uid, h = new_user(client)
    res = pay(client, uid, h, 120, note="card 4111 1111 1111 1111 thx").json()
    stored = run(db.upi_transactions.find_one({"id": res["transaction_id"]}))
    assert "4111 1111" not in stored["note"] and "••••1111" in stored["note"]


def test_webhook_without_rail_ref_only_touches_the_named_payment(client):
    a, ha = new_user(client)
    b, hb = new_user(client)
    b_txn = pay(client, b, hb, 710, to="timeout@coinquest").json()["transaction_id"]
    a_txn = pay(client, a, ha, 720, to="timeout@coinquest").json()["transaction_id"]
    event = {"event_id": uuid.uuid4().hex, "type": "payment.updated", "txn_id": a_txn, "status": "failed"}
    assert webhook(client, event).json()["applied"] is True
    assert client.get(f"/api/upi/transactions/{a_txn}", headers=ha).json()["status"] == "failed"
    assert client.get(f"/api/upi/transactions/{b_txn}", headers=hb).json()["status"] == "pending"
    neither = {"event_id": uuid.uuid4().hex, "type": "payment.updated", "status": "success"}
    assert webhook(client, neither).status_code == 400


def test_failed_webhook_is_not_remembered_and_receipts_dedupe(client):
    uid, h = new_user(client)
    bad = {"event_id": uuid.uuid4().hex, "type": "payment.received", "user_id": uid, "amount": "nan", "rail_ref": "r-nan"}
    assert webhook(client, bad).status_code == 400
    fixed = {**bad, "amount": 250}
    assert webhook(client, fixed).json() == {"received": True}  # the retry is processed, not "duplicate"
    again = {**fixed, "event_id": uuid.uuid4().hex}
    assert webhook(client, again).json()["duplicate"] is True  # same rail_ref, new event id
    assert run(db.upi_transactions.count_documents({"rail_ref": "r-nan", "type": "upi_receive"})) == 1


def test_payments_run_one_at_a_time_per_user(client, monkeypatch):
    uid, h = new_user(client)
    monkeypatch.setattr(payments, "LOCK_WAIT_SECONDS", 0.3)
    run(db.payment_locks.insert_one({"user_id": uid, "token": "other", "expires_at": datetime.utcnow() + timedelta(seconds=30)}))
    key = uuid.uuid4().hex
    busy = pay(client, uid, h, 130, key=key)
    # Refused, not started: the app must not take this for "this payment is still being processed" and wait for it.
    assert busy.status_code == 409 and busy.json()["detail"] == "Another payment is in progress. Please wait a moment and try again."
    assert payments.IN_PROGRESS not in busy.json()["detail"]
    assert client.get(f"/api/upi/idempotency/{key}", headers=h).status_code == 404
    assert run(db.upi_transactions.count_documents({"user_id": uid})) == 0
    # A lock left behind by a crashed worker is taken over once it expires.
    run(db.payment_locks.update_one({"user_id": uid}, {"$set": {"expires_at": datetime.utcnow() - timedelta(seconds=1)}}))
    assert pay(client, uid, h, 130, key=key).status_code == 200
    assert run(db.payment_locks.find_one({"user_id": uid})) is None


def test_retry_while_the_first_request_is_running_is_told_to_wait(client):
    uid, h = new_user(client)
    key = uuid.uuid4().hex
    with waiting_its_turn(client, uid, h, 135, key) as first:
        retry = pay(client, uid, h, 135, key=key)
        # The app matches this exact sentence and then follows the payment by key.
        assert retry.status_code == 409 and retry.json()["detail"] == "This payment is still being processed"
        assert client.get(f"/api/upi/idempotency/{key}", headers=h).json() == {"status": "processing"}
        # The refusal leaves the running request's key alone, and starts no payment of its own.
        assert run(db.idempotency.count_documents({"user_id": uid, "key": key})) == 1
        assert run(db.upi_transactions.count_documents({"user_id": uid})) == 0
    # The running request was not disturbed: it goes through, once, and the key then answers with it.
    assert first.result().status_code == 200 and first.result().json()["status"] == "success"
    assert run(db.upi_transactions.count_documents({"user_id": uid})) == 1
    again = pay(client, uid, h, 135, key=key)
    assert again.json()["transaction_id"] == first.result().json()["transaction_id"] and again.json()["replayed"] is True


def test_busy_lock_refusal_cannot_be_read_as_this_payment_still_running(client, monkeypatch):
    """The app shows a pending receipt for one of these 409s and "nothing was sent" for the other."""
    uid, h = new_user(client)
    # The same key is still running: the request exists, and the app waits for its payment.
    key = uuid.uuid4().hex
    with waiting_its_turn(client, uid, h, 140, key) as first:
        running = pay(client, uid, h, 140, key=key).json()["detail"]
    assert first.result().status_code == 200
    # Another payment holds the lock: nothing exists for this key, so there is nothing to wait for.
    monkeypatch.setattr(payments, "LOCK_WAIT_SECONDS", 0.3)
    run(db.payment_locks.insert_one({"user_id": uid, "token": "other", "expires_at": datetime.utcnow() + timedelta(seconds=30)}))
    other = uuid.uuid4().hex
    locked = pay(client, uid, h, 145, to="meera@okhdfc", key=other)
    assert locked.status_code == 409
    assert client.get(f"/api/upi/idempotency/{other}", headers=h).status_code == 404
    # Both pinned word for word, because pay/amount.tsx matches them.
    assert running == payments.IN_PROGRESS == "This payment is still being processed"
    assert locked.json()["detail"] == payments.LOCK_BUSY == "Another payment is in progress. Please wait a moment and try again."
    # The app takes the lock refusal by its opening words, and waits only on the other sentence as a whole.
    assert locked.json()["detail"].startswith("Another payment is ")
    # Neither the sentence the app waits on, nor the phrase older app builds matched for it.
    assert payments.IN_PROGRESS not in locked.json()["detail"]
    assert "still being processed" not in locked.json()["detail"]


def test_key_seen_as_processing_then_gone_means_nothing_was_sent(client, monkeypatch):
    """A request waiting behind another payment already answers "processing" by key. If the app's connection
    drops then, that is all it sees; when the server gives up on the lock the key is released. The receipt
    reads "processing, then 404" as "not sent" (pay/success.tsx), so no payment may be left behind."""
    uid, h = new_user(client)
    monkeypatch.setattr(payments, "LOCK_WAIT_SECONDS", 1.5)
    run(db.payment_locks.insert_one({"user_id": uid, "token": "other", "expires_at": datetime.utcnow() + timedelta(seconds=30)}))
    key = uuid.uuid4().hex
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(pay, client, uid, h, 150, key=key)
        seen = []
        while not waiting.done():
            seen.append(client.get(f"/api/upi/idempotency/{key}", headers=h))
            if seen[-1].status_code == 200:
                break
            time.sleep(0.02)
        refused = waiting.result()
    assert seen[-1].status_code == 200 and seen[-1].json() == {"status": "processing"}
    assert refused.status_code == 409 and refused.json()["detail"] == payments.LOCK_BUSY
    gone = client.get(f"/api/upi/idempotency/{key}", headers=h)
    # Pinned word for word: the receipt takes a 404 for "not sent" only if it carries these words, so
    # that a 404 from a proxy in front of the API is never read that way (isNoPaymentForKey in api.ts).
    assert gone.status_code == 404 and gone.json()["detail"] == payments.NO_PAYMENT_FOR_KEY == "No payment was received with this key"
    assert "No payment was received" in payments.NO_PAYMENT_FOR_KEY
    assert run(db.upi_transactions.count_documents({"user_id": uid})) == 0
    # The same holds for a request that is refused once it has the lock: the key is gone, nothing is pending.
    run(db.payment_locks.delete_many({"user_id": uid}))
    key = uuid.uuid4().hex
    assert pay(client, uid, h, 150, to=f"user{uid[:4]}@coinquest", key=key).status_code == 400
    assert client.get(f"/api/upi/idempotency/{key}", headers=h).status_code == 404
    assert run(db.upi_transactions.count_documents({"user_id": uid, "status": {"$in": ["pending", "success", "on_hold"]}})) == 0


def test_unexpected_error_does_not_strand_the_idempotency_key(client, monkeypatch):
    uid, h = new_user(client)

    async def boom(txn):
        raise RuntimeError("worker died mid-call")

    monkeypatch.setattr(payments.rail, "pay", boom)
    key = uuid.uuid4().hex
    with pytest.raises(RuntimeError):
        pay(client, uid, h, 140, key=key)
    monkeypatch.undo()
    retry = pay(client, uid, h, 140, key=key)
    assert retry.status_code == 200 and retry.json()["status"] == "pending" and retry.json()["replayed"] is True


DECLINED = "The payee's bank declined this payment"


def settled_first(monkeypatch, then, became="success"):
    """Make the bank's webhook settle a payment (as paid, unless `became` says failed) before the rail
    call returns, which then does `then`: answers with that status, or raises if it is an exception."""
    async def pay_and_be_overtaken(txn):
        await payments.settle(txn["id"], became, DECLINED if became == "failed" else "", source="webhook")
        if isinstance(then, Exception):
            raise then
        return {"status": then, "rail_ref": "424242424242", "reason": DECLINED if then == "failed" else ""}

    monkeypatch.setattr(payments.rail, "pay", pay_and_be_overtaken)


@pytest.mark.parametrize("rail_says", [
    "success", "failed",
    # The rail's own call has no final answer, but the bank's webhook has already given one.
    "pending", pytest.param(payments.RailTimeout("No response from PSP"), id="timeout"),
])
def test_payment_settled_by_a_webhook_first_is_answered_with_what_it_became(client, monkeypatch, rail_says):
    """The request finds the payment already final when it comes to settle it. It must report that
    state, not crash after the money moved, and not pay the coins a second time."""
    uid, h = new_user(client)
    settled_first(monkeypatch, rail_says)
    key = uuid.uuid4().hex
    try:
        res = pay(client, uid, h, 500, key=key)
    finally:
        payments.breaker.success()  # a timeout counts towards the breaker
        monkeypatch.undo()
    assert res.status_code == 200 and res.json()["status"] == "success" and res.json()["coins_earned"] == 10
    assert res.json()["reason"] is None
    txn_id = res.json()["transaction_id"]
    # Paid for once: the same coins and rewards as a user whose payment nothing overtook.
    plain_uid, plain_h = new_user(client)
    assert pay(client, plain_uid, plain_h, 500).json()["status"] == "success"
    assert coins_and_payment_rewards(uid) == coins_and_payment_rewards(plain_uid) and coins_and_payment_rewards(uid)[1] == 1
    assert len(notes_titled(client, uid, h, "₹500 paid")) == 1 and notes_titled(client, uid, h, "Payment failed") == []
    # Nobody is told to wait for a bank that has answered, and the answer is not written over.
    assert notes_titled(client, uid, h, "Payment pending") == []
    assert run(db.upi_transactions.find_one({"id": txn_id}))["reason"] is None
    # The key holds a real answer: a retry and the app's follow-up check both get this payment.
    assert run(db.idempotency.find_one({"user_id": uid, "key": key}))["response"]["status"] == "success"
    retry = pay(client, uid, h, 500, key=key)
    assert retry.status_code == 200 and retry.json()["transaction_id"] == txn_id and retry.json()["status"] == "success"
    assert retry.json()["replayed"] is True
    assert client.get(f"/api/upi/idempotency/{key}", headers=h).json()["transaction_id"] == txn_id
    assert run(db.upi_transactions.count_documents({"user_id": uid})) == 1


@pytest.mark.parametrize("rail_says", ["pending", pytest.param(payments.RailTimeout("No response from PSP"), id="timeout")])
def test_bank_decline_is_not_overwritten_when_the_rail_call_has_no_final_answer(client, monkeypatch, rail_says):
    """A PSP can process a payment, lose its HTTP reply and still send the webhook. The webhook's
    decline and its reason are the bank's last word: the request reports them, and must not put the
    payment's reason back to "waiting for the bank"."""
    uid, h = new_user(client)
    settled_first(monkeypatch, rail_says, became="failed")
    key = uuid.uuid4().hex
    try:
        res = pay(client, uid, h, 510, key=key)
    finally:
        payments.breaker.success()
        monkeypatch.undo()
    assert res.status_code == 200 and res.json()["status"] == "failed" and res.json()["reason"] == DECLINED
    txn_id = res.json()["transaction_id"]
    stored = run(db.upi_transactions.find_one({"id": txn_id}))
    assert stored["status"] == "failed" and stored["reason"] == DECLINED and stored["settled_by"] == "webhook"
    assert status_of(client, h, txn_id)["reason"] == DECLINED
    # The key's record and its answers say the same.
    assert run(db.idempotency.find_one({"user_id": uid, "key": key}))["response"]["status"] == "failed"
    by_key = client.get(f"/api/upi/idempotency/{key}", headers=h).json()
    assert by_key["status"] == "failed" and by_key["reason"] == DECLINED and by_key["transaction_id"] == txn_id
    assert len(notes_titled(client, uid, h, "Payment failed")) == 1 and notes_titled(client, uid, h, "Payment pending") == []
    assert coins_and_payment_rewards(uid) == (0, 0)


def test_payment_still_pending_after_a_timeout_says_it_is_waiting(client):
    """The other side of the same check: nothing settled it, so it is pending and says why."""
    uid, h = new_user(client)
    key = uuid.uuid4().hex
    try:
        res = pay(client, uid, h, 520, to="timeout@coinquest", key=key)
    finally:
        payments.breaker.success()
    assert res.status_code == 202 and res.json()["status"] == "pending" and res.json()["reason"] == payments.WAITING
    assert run(db.upi_transactions.find_one({"id": res.json()["transaction_id"]}))["reason"] == payments.WAITING
    waiting = pay(client, uid, h, 525, to="pending@coinquest")
    assert waiting.status_code == 202 and waiting.json()["reason"] == payments.WAITING and waiting.json()["rail_ref"]
    assert run(db.upi_transactions.find_one({"id": waiting.json()["transaction_id"]}))["reason"] == payments.WAITING
    assert len(notes_titled(client, uid, h, "Payment pending")) == 1


def test_outage_answer_is_not_given_for_a_payment_that_settled(client, monkeypatch):
    """The outage answer ("you haven't been charged") is only given when the payment could be failed.
    If something settled it first, the rail did have it: the caller gets that state, and the key is
    not released but keeps answering with it."""
    uid, h = new_user(client)
    settled_first(monkeypatch, payments.RailUnavailable("PSP unavailable"))
    key = uuid.uuid4().hex
    try:
        res = pay(client, uid, h, 550, key=key)
    finally:
        payments.breaker.success()
        monkeypatch.undo()
    assert res.status_code == 200 and res.json()["status"] == "success" and res.json()["coins_earned"] == 11
    txn_id = res.json()["transaction_id"]
    assert run(db.upi_transactions.find_one({"id": txn_id}))["status"] == "success"
    assert client.get(f"/api/upi/idempotency/{key}", headers=h).json()["transaction_id"] == txn_id
    retry = pay(client, uid, h, 550, key=key)
    assert retry.status_code == 200 and retry.json()["transaction_id"] == txn_id and retry.json()["replayed"] is True
    assert run(db.upi_transactions.count_documents({"user_id": uid})) == 1
    assert coins_and_payment_rewards(uid)[1] == 1


def test_outage_fails_the_payment_and_frees_the_key_for_a_retry(client):
    uid, h = new_user(client)
    key = uuid.uuid4().hex
    try:
        down = pay(client, uid, h, 560, to="outage@coinquest", key=key)
    finally:
        payments.breaker.success()
    # The app tells this 503 from a proxy's by these words (pay/amount.tsx) and only then says nothing was sent.
    assert down.status_code == 503 and down.json()["detail"] == payments.UNAVAILABLE
    assert "You haven't been charged" in payments.UNAVAILABLE
    # A failed payment is all that is left, so the key is free: the app keeps it and the user tries again.
    assert [t["status"] for t in run(db.upi_transactions.find({"user_id": uid}).to_list(10))] == ["failed"]
    assert client.get(f"/api/upi/idempotency/{key}", headers=h).status_code == 404
    again = pay(client, uid, h, 560, key=key)
    assert again.status_code == 200 and again.json()["status"] == "success" and "replayed" not in again.json()
    assert client.get(f"/api/upi/idempotency/{key}", headers=h).json()["transaction_id"] == again.json()["transaction_id"]


def failing_attach(monkeypatch):
    async def attach(*args, **kwargs):
        raise RuntimeError("database went away")

    monkeypatch.setattr(payments, "idempotency_attach", attach)


def test_key_is_never_released_while_its_payment_is_stored(client, monkeypatch):
    """The server dies between storing the payment and noting it on the key. The payment is pending and
    reconciliation will settle it, so the key must answer with it: a 404 here reads as "not sent" in the
    app (pay/success.tsx), and a retry would pay a second time."""
    uid, h = new_user(client)
    failing_attach(monkeypatch)
    key = uuid.uuid4().hex
    with pytest.raises(RuntimeError):
        pay(client, uid, h, 570, key=key)
    monkeypatch.undo()
    stored = run(db.upi_transactions.find({"user_id": uid}).to_list(10))
    assert len(stored) == 1 and stored[0]["status"] == "pending"
    answer = client.get(f"/api/upi/idempotency/{key}", headers=h)
    assert answer.status_code == 200 and answer.json()["status"] == "pending" and answer.json()["transaction_id"] == stored[0]["id"]
    retry = pay(client, uid, h, 570, key=key)
    assert retry.status_code == 200 and retry.json()["transaction_id"] == stored[0]["id"] and retry.json()["replayed"] is True
    assert run(db.upi_transactions.count_documents({"user_id": uid})) == 1


def test_key_of_a_held_payment_that_was_never_attached_follows_the_decision(client, monkeypatch):
    uid, h = new_user(client, kyc=True)
    for i in range(2):
        assert pay(client, uid, step_up(client, h), 9500 + i, to=f"p{i}@okaxis").json()["status"] == "success"
    failing_attach(monkeypatch)
    key = uuid.uuid4().hex
    with pytest.raises(RuntimeError):
        pay(client, uid, step_up(client, h), 9600, to="p9@okaxis", key=key)
    monkeypatch.undo()
    held = client.get(f"/api/upi/idempotency/{key}", headers=h)
    assert held.status_code == 200 and held.json()["status"] == "on_hold"
    # Once staff release it, the key must not go on answering "on hold, no money has moved".
    alert_id = run(db.aml_alerts.find_one({"txn_id": held.json()["transaction_id"]}))["id"]
    assert decide(client, alert_id, "release").status_code == 200
    assert client.get(f"/api/upi/idempotency/{key}", headers=h).json()["status"] == "success"


def test_refusal_after_the_payment_was_stored_does_not_release_its_key(client, monkeypatch):
    """Whatever ends the request, a key is only let go when no payment is pending, on hold or paid for it."""
    from fastapi import HTTPException
    from app.services import audit

    real = audit.record

    async def record(action, *args, **kwargs):
        if action == "payment_initiated":
            raise HTTPException(status_code=503, detail="Audit log is busy")
        return await real(action, *args, **kwargs)

    uid, h = new_user(client)
    monkeypatch.setattr(audit, "record", record)
    key = uuid.uuid4().hex
    assert pay(client, uid, h, 580, key=key).status_code == 503
    monkeypatch.undo()
    stored = run(db.upi_transactions.find_one({"user_id": uid}))
    assert stored["status"] == "pending"
    answer = client.get(f"/api/upi/idempotency/{key}", headers=h)
    assert answer.status_code == 200 and answer.json()["transaction_id"] == stored["id"]
    assert pay(client, uid, h, 580, key=key).json()["transaction_id"] == stored["id"]
    assert run(db.upi_transactions.count_documents({"user_id": uid})) == 1


def test_payment_still_answers_for_its_key_when_the_key_record_is_gone(client):
    """Key records expire after 24 hours. A payment that is pending, on hold or paid goes on answering for
    its key, so "no payment with this key" never has to be taken on the record's word alone."""
    uid, h = new_user(client)
    paid, declined = uuid.uuid4().hex, uuid.uuid4().hex
    txn_id = pay(client, uid, h, 590, key=paid).json()["transaction_id"]
    assert pay(client, uid, h, 595, to="fail@coinquest", key=declined).json()["status"] == "failed"
    run(db.idempotency.delete_many({"user_id": uid}))
    answer = client.get(f"/api/upi/idempotency/{paid}", headers=h)
    assert answer.status_code == 200 and answer.json()["transaction_id"] == txn_id and answer.json()["status"] == "success"
    # Nothing is pending or paid for the other key, and somebody else's key is nobody's business.
    assert client.get(f"/api/upi/idempotency/{declined}", headers=h).status_code == 404
    _, other = new_user(client)
    assert client.get(f"/api/upi/idempotency/{paid}", headers=other).status_code == 404
    # The key is the app's own bookkeeping; payment answers don't carry it.
    assert "idempotency_key" not in answer.json() and "idempotency_key" not in client.get(f"/api/upi/transactions/{txn_id}", headers=h).json()


def test_key_finished_without_an_answer_cannot_crash_a_retry(client):
    """Older versions could finish a key with no response when a webhook settled the payment first.
    Such a key answers with the payment as it stands; if that can't be found either, the only true
    answer is that we don't know yet, never an error."""
    uid, h = new_user(client)
    key = uuid.uuid4().hex
    txn_id = pay(client, uid, h, 600, key=key).json()["transaction_id"]
    run(db.idempotency.update_one({"user_id": uid, "key": key}, {"$set": {"response": None}}))
    retry = pay(client, uid, h, 600, key=key)
    assert retry.status_code == 200 and retry.json()["transaction_id"] == txn_id and retry.json()["status"] == "success"
    assert client.get(f"/api/upi/idempotency/{key}", headers=h).json()["transaction_id"] == txn_id
    # As those versions left it: no response, and nothing that leads to the payment.
    run(db.idempotency.update_one({"user_id": uid, "key": key}, {"$unset": {"response": "", "txn_id": ""}}))
    run(db.upi_transactions.update_one({"id": txn_id}, {"$unset": {"idempotency_key": ""}}))
    retry = pay(client, uid, h, 600, key=key)
    assert retry.status_code == 409 and retry.json()["detail"] == payments.IN_PROGRESS
    assert client.get(f"/api/upi/idempotency/{key}", headers=h).json() == {"status": "processing"}
    assert run(db.upi_transactions.count_documents({"user_id": uid})) == 1


def test_payment_is_answered_when_its_key_record_could_not_be_finished(client, monkeypatch):
    """The last write of a payment request, the copy of its answer on the key's record, fails. The
    payment is final by then: the request must still answer with it, not with a 500, and the key must
    not go on saying "still being processed" for a payment that is paid."""
    async def finish(*args, **kwargs):
        raise RuntimeError("database went away")

    uid, h = new_user(client)
    monkeypatch.setattr(payments, "idempotency_finish", finish)
    key = uuid.uuid4().hex
    res = pay(client, uid, h, 610, key=key)
    monkeypatch.undo()
    assert res.status_code == 200 and res.json()["status"] == "success" and res.json()["coins_earned"] == 12
    txn_id = res.json()["transaction_id"]
    # The record is as the failed write left it; the payment answers for it.
    row = run(db.idempotency.find_one({"user_id": uid, "key": key}))
    assert row["state"] == "processing" and not row.get("response")
    by_key = client.get(f"/api/upi/idempotency/{key}", headers=h)
    assert by_key.status_code == 200 and by_key.json()["status"] == "success" and by_key.json()["transaction_id"] == txn_id
    retry = pay(client, uid, h, 610, key=key)
    assert retry.status_code == 200 and retry.json()["transaction_id"] == txn_id and retry.json()["status"] == "success"
    assert retry.json()["replayed"] is True
    assert run(db.upi_transactions.count_documents({"user_id": uid})) == 1
    assert coins_and_payment_rewards(uid)[1] == 1 and len(notes_titled(client, uid, h, "₹610 paid")) == 1


def left_processing(uid, key, attached=True):
    """Put a key's record back to how a worker killed mid-request leaves it: reserved, never finished.
    `attached=False`: killed before it could note the payment on the record, too."""
    change = {"$set": {"state": "processing"}, "$unset": {"response": "", **({} if attached else {"txn_id": ""})}}
    assert run(db.idempotency.update_one({"user_id": uid, "key": key}, change)).modified_count == 1


@pytest.mark.parametrize("attached", [True, False])
@pytest.mark.parametrize("to, status", [("rahul@paytm", "success"), ("fail@coinquest", "failed"), ("timeout@coinquest", "pending")])
def test_key_left_processing_does_not_hide_the_payment_stored_for_it(client, to, status, attached):
    """A worker killed mid-request (a deploy restart, which the proxy reports as a 502) leaves the key
    "processing" for 24 hours. The app asks by key after such an error: it must get the payment and
    its id, not "processing" until it gives up on a bank that answered long ago."""
    uid, h = new_user(client)
    key = uuid.uuid4().hex
    try:
        txn_id = pay(client, uid, h, 620, to=to, key=key).json()["transaction_id"]
    finally:
        payments.breaker.success()
    left_processing(uid, key, attached)
    by_key = client.get(f"/api/upi/idempotency/{key}", headers=h)
    if status == "failed" and not attached:
        # Nothing leads from the record to a failed payment: one with this key may belong to an earlier
        # try (payment_for_key). "Don't know yet" is then the answer, never "not sent" or an error.
        assert by_key.status_code == 200 and by_key.json() == {"status": "processing"}
        assert pay(client, uid, h, 620, to=to, key=key).json()["detail"] == payments.IN_PROGRESS
        assert run(db.upi_transactions.count_documents({"user_id": uid})) == 1
        return
    assert by_key.status_code == 200 and by_key.json()["status"] == status and by_key.json()["transaction_id"] == txn_id
    assert by_key.json()["reward"] == {} and "idempotency_key" not in by_key.json()
    retry = pay(client, uid, h, 620, to=to, key=key)
    assert retry.status_code == 200 and retry.json()["transaction_id"] == txn_id and retry.json()["status"] == status
    assert retry.json()["replayed"] is True
    assert run(db.upi_transactions.count_documents({"user_id": uid})) == 1
    if status == "pending":
        # With the id the app follows the payment itself, which is reconciled on read; the key then
        # answers with what it became, not with what it was when the worker died.
        run(db.upi_transactions.update_one({"id": txn_id}, {"$set": {"timestamp": datetime.utcnow() - timedelta(minutes=5)}}))
        assert status_of(client, h, txn_id)["status"] == "success"
        settled = client.get(f"/api/upi/idempotency/{key}", headers=h).json()
        assert settled["status"] == "success" and settled["coins_earned"] == 12
        assert coins_and_payment_rewards(uid)[1] == 1


def test_key_left_processing_follows_a_held_payment_through_its_decision(client):
    key = uuid.uuid4().hex
    uid, h, txn_id, alert_id = held_payment(client, key=key)
    left_processing(uid, key)
    held = client.get(f"/api/upi/idempotency/{key}", headers=h).json()
    assert held["status"] == "on_hold" and held["transaction_id"] == txn_id
    assert decide(client, alert_id, "release").status_code == 200
    assert client.get(f"/api/upi/idempotency/{key}", headers=h).json()["status"] == "success"
    assert run(db.upi_transactions.count_documents({"user_id": uid})) == 3


# ---------------------------------------------------------------- compliance decisions on alerts

def held_payment(client, to="p9@okaxis", key=None):
    """A verified user whose third payment just under ₹10,000 was held. Returns uid, headers, txn id, alert id."""
    uid, h = new_user(client, kyc=True)
    for i in range(2):
        assert pay(client, uid, step_up(client, h), 9500 + i, to=f"p{i}@okaxis").json()["status"] == "success"
    held = pay(client, uid, step_up(client, h), 9600, to=to, key=key)
    assert held.status_code == 202 and held.json()["status"] == "on_hold"
    txn_id = held.json()["transaction_id"]
    return uid, h, txn_id, run(db.aml_alerts.find_one({"txn_id": txn_id}))["id"]


def decide(client, alert_id, action, note="Spoke to the customer; rent paid in parts", headers=ADMIN):
    return client.post(f"/api/admin/aml/alerts/{alert_id}/decision", json={"action": action, "note": note}, headers=headers)


def status_of(client, h, txn_id):
    return client.get(f"/api/upi/transactions/{txn_id}", headers=h).json()


def notes_titled(client, uid, h, title):
    return [n for n in client.get(f"/api/notifications/{uid}", headers=h).json()["items"] if n["title"] == title]


def coins_and_payment_rewards(uid):
    user = run(db.users.find_one({"id": uid}))
    return user.get("reward_coins", 0), run(db.game_events.count_documents({"user_id": uid, "action": "payment_sent"}))


def used_today(client, uid, h):
    return client.get(f"/api/kyc/status/{uid}", headers=h).json()["used"]["today"]


def test_released_payment_is_sent_and_pays_coins_once(client):
    uid, h, txn_id, alert_id = held_payment(client)
    coins_before, rewards_before = coins_and_payment_rewards(uid)

    res = decide(client, alert_id, "release", note="  Rent paid in three parts; landlord confirmed  ")
    assert res.status_code == 200, res.json()
    body = res.json()
    assert body["payment"]["status"] == "success" and body["payment"]["rail_ref"] and "reward" not in body["payment"]
    assert body["alert"]["status"] == "closed" and body["alert"]["decision"] == "release"
    assert body["alert"]["note"] == "Rent paid in three parts; landlord confirmed" and body["alert"]["decided_at"]

    txn = status_of(client, h, txn_id)
    assert txn["status"] == "success" and txn["coins_earned"] == 192 and txn["reason"] is None
    coins_after, rewards_after = coins_and_payment_rewards(uid)
    assert coins_after >= coins_before + 192 and rewards_after == rewards_before + 1
    assert used_today(client, uid, h) == 9500 + 9501 + 9600  # counted once, as it was while held

    # Deciding it again, in any way, changes nothing; nor can a late webhook undo or repeat it.
    for action in ("release", "reject", "dismiss"):
        again = decide(client, alert_id, action)
        assert again.status_code == 409 and "already decided (release)" in again.json()["detail"]
    late = {"event_id": uuid.uuid4().hex, "type": "payment.updated", "txn_id": txn_id, "rail_ref": txn["rail_ref"], "status": "failed"}
    assert webhook(client, late).json()["applied"] is False
    assert status_of(client, h, txn_id)["status"] == "success"
    assert coins_and_payment_rewards(uid) == (coins_after, rewards_after)
    assert len(notes_titled(client, uid, h, "₹9,600 paid")) == 1
    told = notes_titled(client, uid, h, "Security check complete")
    assert len(told) == 1 and told[0]["body"].endswith("no longer on hold. It has been paid.")

    # The alert left the open queue and is listed with the closed ones.
    assert all(a["id"] != alert_id for a in client.get("/api/admin/aml/alerts", headers=ADMIN).json())
    closed = [a for a in client.get("/api/admin/aml/alerts?status=closed", headers=ADMIN).json() if a["id"] == alert_id]
    assert len(closed) == 1 and closed[0]["decision"] == "release" and closed[0]["decided_at"]

    # The decision is in the audit trail against no user: the user's own log shows the release, not the reviewer's note.
    entry = run(db.audit_logs.find_one({"action": "aml_alert_decided", "details.alert_id": alert_id}))
    assert entry["user_id"] is None and entry["details"]["decision"] == "release" and entry["details"]["outcome"] == "success"
    assert entry["details"]["subject_user_id"] == uid and "landlord" in entry["details"]["note"]
    own = client.get(f"/api/security/audit-log/{uid}", headers=h).json()
    assert "payment_released" in {e["action"] for e in own}
    assert "landlord" not in json.dumps(own) and "aml_alert_decided" not in json.dumps(own)
    assert run(db.audit_logs.find_one({"action": "payment_released", "details.txn_id": txn_id}))["ip"] == "system"


def test_rejected_held_payment_fails_frees_the_limit_and_tells_the_user(client):
    uid, h, txn_id, alert_id = held_payment(client)
    assert used_today(client, uid, h) == 9500 + 9501 + 9600  # the held amount counts towards the limit
    before = coins_and_payment_rewards(uid)

    res = decide(client, alert_id, "reject")
    assert res.status_code == 200, res.json()
    assert res.json()["payment"]["status"] == "failed" and res.json()["alert"]["decision"] == "reject"

    txn = status_of(client, h, txn_id)
    assert txn["status"] == "failed" and txn["coins_earned"] == 0 and txn["rail_ref"] is None
    assert txn["reason"] == "Stopped after a security check. No money has moved"
    assert used_today(client, uid, h) == 9500 + 9501  # a failed payment no longer uses up the limit
    assert coins_and_payment_rewards(uid) == before
    told = notes_titled(client, uid, h, "Payment cancelled")
    assert len(told) == 1 and "No money has moved" in told[0]["body"] and told[0]["data"]["txn_id"] == txn_id
    failed = run(db.audit_logs.find_one({"action": "payment_failed", "details.txn_id": txn_id}))
    assert failed["user_id"] == uid and failed["details"]["source"] == "compliance"

    # It is final: neither a second decision nor a webhook can send or settle it.
    assert decide(client, alert_id, "release").status_code == 409
    event = {"event_id": uuid.uuid4().hex, "type": "payment.updated", "txn_id": txn_id, "status": "success"}
    assert webhook(client, event).json()["applied"] is False
    assert status_of(client, h, txn_id)["status"] == "failed"
    assert coins_and_payment_rewards(uid) == before
    assert len(notes_titled(client, uid, h, "Payment cancelled")) == 1


def test_only_one_of_two_reviewers_can_decide_a_held_payment(client):
    uid, h, txn_id, alert_id = held_payment(client)
    with ThreadPoolExecutor(max_workers=4) as pool:
        codes = sorted(r.status_code for r in pool.map(lambda _: decide(client, alert_id, "release"), range(4)))
    assert codes == [200, 409, 409, 409]
    assert status_of(client, h, txn_id)["status"] == "success"
    assert len(notes_titled(client, uid, h, "₹9,600 paid")) == 1
    assert run(db.game_events.count_documents({"user_id": uid, "action": "payment_sent"})) == 3
    assert run(db.audit_logs.count_documents({"action": "aml_alert_decided", "details.alert_id": alert_id})) == 1


def test_a_decision_must_fit_the_alert(client):
    uid, h, txn_id, alert_id = held_payment(client)
    # A held payment has to be released or rejected; it can't be waved through as "dismissed".
    for action in ("dismiss", "approve"):
        res = decide(client, alert_id, action)
        assert res.status_code == 400 and "release or reject" in res.json()["detail"]
    assert decide(client, alert_id, "refund").status_code == 422
    assert decide(client, alert_id, "release", note="   ").status_code == 422  # a reason is required
    assert decide(client, alert_id, "release", note="x" * 501).status_code == 422
    assert client.post(f"/api/admin/aml/alerts/{alert_id}/decision", json={"action": "release"}, headers=ADMIN).status_code == 422
    assert decide(client, "AMLNOSUCHONE", "release").status_code == 404
    # None of those touched the payment or the alert.
    assert status_of(client, h, txn_id)["status"] == "on_hold"
    assert run(db.aml_alerts.find_one({"id": alert_id}))["status"] == "open"

    # A payment that was flagged but allowed has already gone: there is nothing to release or reject.
    uid2, h2 = new_user(client, kyc=True)
    paid = pay(client, uid2, step_up(client, h2), 25000, to="newshop@okicici").json()
    assert paid["status"] == "success"
    flagged = run(db.aml_alerts.find_one({"txn_id": paid["transaction_id"]}))["id"]
    for action in ("release", "reject", "approve"):
        res = decide(client, flagged, action)
        assert res.status_code == 400 and "dismiss" in res.json()["detail"]
    res = decide(client, flagged, "dismiss", note="Known merchant, one-off purchase")
    assert res.status_code == 200 and res.json()["alert"]["status"] == "closed" and "payment" not in res.json()
    assert status_of(client, h2, paid["transaction_id"])["status"] == "success"
    assert decide(client, flagged, "dismiss").status_code == 409


def test_decisions_need_the_admin_key(client, monkeypatch):
    from app.config import settings

    uid, h, txn_id, alert_id = held_payment(client)
    assert decide(client, alert_id, "release", headers={}).status_code == 401
    assert decide(client, alert_id, "reject", headers={"X-Admin-Key": "wrong"}).status_code == 401
    assert decide(client, alert_id, "reject", headers=h).status_code == 401  # a user's session is not a staff key
    monkeypatch.setattr(settings, "admin_api_key", "")
    assert decide(client, alert_id, "release").status_code == 404  # admin API switched off
    monkeypatch.undo()
    assert status_of(client, h, txn_id)["status"] == "on_hold"
    assert run(db.aml_alerts.find_one({"id": alert_id}))["status"] == "open"


def test_released_payment_declined_by_the_bank_ends_failed(client):
    uid, h, txn_id, alert_id = held_payment(client, to="fail@coinquest")
    before = coins_and_payment_rewards(uid)
    res = decide(client, alert_id, "release")
    assert res.status_code == 200 and res.json()["payment"]["status"] == "failed"
    assert res.json()["alert"]["status"] == "closed"  # the decision was carried out; the bank said no
    txn = status_of(client, h, txn_id)
    assert txn["status"] == "failed" and "declined" in txn["reason"] and txn["coins_earned"] == 0
    assert coins_and_payment_rewards(uid) == before
    assert used_today(client, uid, h) == 9500 + 9501
    assert len(notes_titled(client, uid, h, "Payment failed")) == 1
    told = notes_titled(client, uid, h, "Security check complete")
    assert len(told) == 1 and "didn't go through: The payee's bank declined this payment." in told[0]["body"]
    assert decide(client, alert_id, "release").status_code == 409


def test_release_during_a_rail_outage_leaves_the_payment_on_hold_for_a_retry(client, monkeypatch):
    uid, h, txn_id, alert_id = held_payment(client)

    async def down(txn):
        raise payments.RailUnavailable("PSP unavailable")

    monkeypatch.setattr(payments.rail, "pay", down)
    try:
        res = decide(client, alert_id, "release")
        assert res.status_code == 503 and "still on hold" in res.json()["detail"]
        txn = run(db.upi_transactions.find_one({"id": txn_id}))
        assert txn["status"] == "on_hold" and txn["reason"] == payments.HELD and "sent_at" not in txn
        assert run(db.aml_alerts.find_one({"id": alert_id}))["status"] == "open"
        assert notes_titled(client, uid, h, "Security check complete") == []
        assert notes_titled(client, uid, h, "Payment failed") == []

        # Breaker open: refused before the payment is touched at all.
        payments.breaker.failures, payments.breaker.opened_at = payments.breaker.threshold, time.monotonic()
        released = run(db.audit_logs.count_documents({"action": "payment_released", "details.txn_id": txn_id}))
        assert decide(client, alert_id, "release").status_code == 503
        assert run(db.audit_logs.count_documents({"action": "payment_released", "details.txn_id": txn_id})) == released
        assert run(db.upi_transactions.find_one({"id": txn_id}))["status"] == "on_hold"
    finally:
        payments.breaker.success()
        monkeypatch.undo()

    # The bank is back: staff release it again and it goes through, once.
    res = decide(client, alert_id, "release")
    assert res.status_code == 200 and res.json()["payment"]["status"] == "success"
    assert len(notes_titled(client, uid, h, "₹9,600 paid")) == 1
    assert run(db.game_events.count_documents({"user_id": uid, "action": "payment_sent"})) == 3


def failing_audit(monkeypatch, action):
    """Make the audit log refuse one kind of entry, as it does after repeated sequence collisions."""
    from app.services import audit

    real = audit.record

    async def record(act, *args, **kwargs):
        if act == action:
            raise RuntimeError("Could not append to audit log")
        return await real(act, *args, **kwargs)

    monkeypatch.setattr(audit, "record", record)


def test_release_that_breaks_before_the_bank_is_called_goes_back_on_hold(client, monkeypatch):
    key = uuid.uuid4().hex
    uid, h, txn_id, alert_id = held_payment(client, key=key)
    before = coins_and_payment_rewards(uid)
    sent = []
    real_pay = payments.rail.pay

    async def pay_spy(txn):
        sent.append(txn["id"])
        return await real_pay(txn)

    monkeypatch.setattr(payments.rail, "pay", pay_spy)
    failing_audit(monkeypatch, "payment_released")
    with pytest.raises(RuntimeError):
        decide(client, alert_id, "release")

    # Nothing was sent, so it must not be left "pending": reconciliation would ask the bank about a
    # payment the bank never got, and staff could neither release nor reject it.
    assert sent == []
    txn = run(db.upi_transactions.find_one({"id": txn_id}))
    assert txn["status"] == "on_hold" and txn["reason"] == payments.HELD and "sent_at" not in txn and not txn.get("rail_ref")
    assert run(db.aml_alerts.find_one({"id": alert_id}))["status"] == "open"
    run(db.upi_transactions.update_one({"id": txn_id}, {"$set": {"timestamp": datetime.utcnow() - timedelta(minutes=5)}}))
    client.post("/api/admin/payments/reconcile", headers=ADMIN)
    assert status_of(client, h, txn_id)["status"] == "on_hold"
    assert client.get(f"/api/upi/idempotency/{key}", headers=h).json()["status"] == "on_hold"
    assert coins_and_payment_rewards(uid) == before
    assert notes_titled(client, uid, h, "Security check complete") == []
    assert notes_titled(client, uid, h, "₹9,600 paid") == []
    assert used_today(client, uid, h) == 9500 + 9501 + 9600  # still held, still counted

    # Still the staff's to decide: a wrong action is told "release or reject", and a release now works.
    assert "release or reject" in decide(client, alert_id, "dismiss").json()["detail"]
    monkeypatch.undo()
    res = decide(client, alert_id, "release")
    assert res.status_code == 200 and res.json()["payment"]["status"] == "success" and res.json()["alert"]["status"] == "closed"
    assert status_of(client, h, txn_id)["coins_earned"] == 192
    assert len(notes_titled(client, uid, h, "₹9,600 paid")) == 1
    assert run(db.game_events.count_documents({"user_id": uid, "action": "payment_sent"})) == 3


def test_release_that_breaks_after_the_bank_was_called_is_still_a_release(client, monkeypatch):
    key = uuid.uuid4().hex
    uid, h, txn_id, alert_id = held_payment(client, key=key)

    async def boom(txn):
        raise RuntimeError("worker died mid-call")

    monkeypatch.setattr(payments.rail, "pay", boom)
    res = decide(client, alert_id, "release")
    monkeypatch.undo()

    # The bank may have it. The payment has left hold for good, so the decision stands, the alert
    # is closed, and nothing goes on saying "on hold, no money has moved".
    assert res.status_code == 200, res.json()
    assert res.json()["payment"]["status"] == "pending" and res.json()["alert"]["status"] == "closed"
    assert res.json()["alert"]["decision"] == "release"
    txn = run(db.upi_transactions.find_one({"id": txn_id}))
    assert txn["status"] == "pending" and txn["reason"] == payments.WAITING and txn["sent_at"]
    answer = client.get(f"/api/upi/idempotency/{key}", headers=h).json()
    assert answer["status"] == "pending" and "no money has moved" not in (answer["reason"] or "")
    told = notes_titled(client, uid, h, "Security check complete")
    assert len(told) == 1 and "hasn't confirmed it yet" in told[0]["body"]
    assert decide(client, alert_id, "reject").status_code == 409  # already decided; it can't be cancelled now

    # Reconciliation gives the bank two minutes from when it was sent, then settles it, once.
    held_at, sent_at = datetime.utcnow() - timedelta(hours=3), datetime.utcnow() - timedelta(minutes=5)
    run(db.upi_transactions.update_one({"id": txn_id}, {"$set": {"timestamp": held_at}}))
    client.post("/api/admin/payments/reconcile", headers=ADMIN)
    assert status_of(client, h, txn_id)["status"] == "pending"
    run(db.upi_transactions.update_one({"id": txn_id}, {"$set": {"sent_at": sent_at}}))
    assert status_of(client, h, txn_id)["status"] == "success"
    assert len(notes_titled(client, uid, h, "₹9,600 paid")) == 1
    assert run(db.game_events.count_documents({"user_id": uid, "action": "payment_sent"})) == 3


@pytest.mark.parametrize("rail_says", ["pending", pytest.param(payments.RailTimeout("No response from PSP"), id="timeout")])
def test_release_overtaken_by_the_bank_reports_what_the_bank_decided(client, monkeypatch, rail_says):
    """The released payment goes down the same road (payments.dispatch): if the bank's webhook settles
    it before the rail call comes back without a final answer, the user's notice and the key's answer
    are the bank's decision, not "sent to your bank, which hasn't confirmed it yet"."""
    key = uuid.uuid4().hex
    uid, h, txn_id, alert_id = held_payment(client, key=key)
    before = coins_and_payment_rewards(uid)
    settled_first(monkeypatch, rail_says, became="failed")
    try:
        res = decide(client, alert_id, "release")
    finally:
        payments.breaker.success()
        monkeypatch.undo()
    assert res.status_code == 200 and res.json()["payment"]["status"] == "failed" and res.json()["payment"]["reason"] == DECLINED
    assert res.json()["alert"]["status"] == "closed"
    txn = run(db.upi_transactions.find_one({"id": txn_id}))
    assert txn["status"] == "failed" and txn["reason"] == DECLINED
    told = notes_titled(client, uid, h, "Security check complete")
    assert len(told) == 1 and f"didn't go through: {DECLINED}." in told[0]["body"] and "hasn't confirmed it yet" not in told[0]["body"]
    assert notes_titled(client, uid, h, "Payment pending") == []
    by_key = client.get(f"/api/upi/idempotency/{key}", headers=h).json()
    assert by_key["status"] == "failed" and by_key["reason"] == DECLINED
    assert coins_and_payment_rewards(uid) == before


def test_release_stands_when_its_own_notice_cannot_be_sent(client, monkeypatch):
    from app.services import notify

    key = uuid.uuid4().hex
    uid, h, txn_id, alert_id = held_payment(client, key=key)
    real = notify.send

    async def send(user_id, kind, title, *args, **kwargs):
        if title == "Security check complete":
            raise RuntimeError("push provider down")
        return await real(user_id, kind, title, *args, **kwargs)

    monkeypatch.setattr(notify, "send", send)
    res = decide(client, alert_id, "release")
    monkeypatch.undo()
    # The money has gone: a notice that failed must not leave the alert open or the old answer standing.
    assert res.status_code == 200 and res.json()["payment"]["status"] == "success"
    assert run(db.aml_alerts.find_one({"id": alert_id}))["status"] == "closed"
    assert client.get(f"/api/upi/idempotency/{key}", headers=h).json()["status"] == "success"
    assert len(notes_titled(client, uid, h, "₹9,600 paid")) == 1


def test_released_payment_waiting_for_the_bank_is_not_reconciled_before_it_was_sent(client):
    uid, h, txn_id, alert_id = held_payment(client, to="pending@coinquest")
    # Held for hours before the decision.
    run(db.upi_transactions.update_one({"id": txn_id}, {"$set": {"timestamp": datetime.utcnow() - timedelta(minutes=5)}}))
    res = decide(client, alert_id, "release")
    assert res.status_code == 200 and res.json()["payment"]["status"] == "pending"
    # History must not go on saying "held ... no money has moved" once it has been sent.
    assert run(db.upi_transactions.find_one({"id": txn_id}))["reason"] == "Waiting for the bank to confirm"
    told = notes_titled(client, uid, h, "Security check complete")
    assert len(told) == 1 and "hasn't confirmed it yet" in told[0]["body"] and "paid" not in told[0]["body"]

    # Old by the time the user paid, but only just sent: reconciliation must give the bank its two minutes.
    client.post("/api/admin/payments/reconcile", headers=ADMIN)
    assert status_of(client, h, txn_id)["status"] == "pending"
    run(db.upi_transactions.update_one({"id": txn_id}, {"$set": {"sent_at": datetime.utcnow() - timedelta(minutes=5)}}))
    assert status_of(client, h, txn_id)["status"] == "success"  # reconciled on read
    assert status_of(client, h, txn_id)["coins_earned"] == 192
    assert len(notes_titled(client, uid, h, "₹9,600 paid")) == 1


def test_retry_with_the_same_key_after_a_decision_gets_the_decided_state(client):
    key = uuid.uuid4().hex
    uid, h, txn_id, alert_id = held_payment(client, key=key)
    assert client.get(f"/api/upi/idempotency/{key}", headers=h).json()["status"] == "on_hold"
    assert decide(client, alert_id, "release").status_code == 200
    # The stored answer said "on hold, no money has moved"; that is no longer true.
    assert client.get(f"/api/upi/idempotency/{key}", headers=h).json()["status"] == "success"
    replay = pay(client, uid, h, 9600, to="p9@okaxis", key=key)
    assert replay.json()["replayed"] is True and replay.json()["status"] == "success"
    assert replay.json()["transaction_id"] == txn_id and replay.json()["reason"] is None
    assert run(db.upi_transactions.count_documents({"user_id": uid})) == 3


def test_held_payment_of_a_deleted_account_can_only_be_rejected(client):
    from app.services import privacy

    uid, h, txn_id, alert_id = held_payment(client)
    run(privacy.erase(uid))
    res = decide(client, alert_id, "release")
    assert res.status_code == 400 and "reject" in res.json()["detail"]
    assert decide(client, alert_id, "reject", note="Account closed by the customer").status_code == 200
    assert run(db.upi_transactions.find_one({"id": txn_id}))["status"] == "failed"
    assert run(db.notifications.count_documents({"user_id": uid})) == 0  # nothing new stored about them


def submit_kyc(client, uid, h, pan, name):
    return client.post("/api/kyc/submit", json={"user_id": uid, "pan": pan, "full_name": name, "dob": "1990-01-01", "consent": True}, headers=h)


def kyc_under_review(client, pan):
    uid, h = new_user(client)
    res = submit_kyc(client, uid, h, pan, "Test Pep")
    assert res.json()["status"] == "review"
    alert = run(db.aml_alerts.find_one({"user_id": uid}))
    assert alert["txn_id"] is None and alert["status"] == "open" and alert["rules"][0]["rule"] == "name_screening"
    return uid, h, alert["id"]


def test_identity_check_under_review_can_be_approved(client):
    uid, h, alert_id = kyc_under_review(client, "ZZZPR0001F")
    assert pay(client, uid, h, 6000).status_code == 403  # basic limits while under review
    # It is an identity check, not a payment.
    for action in ("release", "dismiss"):
        res = decide(client, alert_id, action)
        assert res.status_code == 400 and "approve or reject" in res.json()["detail"]
    assert client.get(f"/api/kyc/status/{uid}", headers=h).json()["status"] == "review"

    res = decide(client, alert_id, "approve", note="Different date of birth from the listed person")
    assert res.status_code == 200 and res.json()["kyc_status"] == "verified" and res.json()["alert"]["status"] == "closed"
    status = client.get(f"/api/kyc/status/{uid}", headers=h).json()
    assert status["status"] == "verified" and status["tier"] == "verified" and status["verified_at"] and status["reason"] is None
    assert status["limits"]["per_day"] == 100000 and status["masked_pan"] == "XXXXX0001F"
    assert len(notes_titled(client, uid, h, "KYC complete")) == 1
    assert pay(client, uid, step_up(client, h), 6000).status_code == 200  # full limits now apply
    own = client.get(f"/api/security/audit-log/{uid}", headers=h).json()
    assert "kyc_verified" in {e["action"] for e in own} and "date of birth" not in json.dumps(own)

    for action in ("approve", "reject"):
        assert decide(client, alert_id, action).status_code == 409
    assert client.get(f"/api/kyc/status/{uid}", headers=h).json()["status"] == "verified"
    assert len(notes_titled(client, uid, h, "KYC complete")) == 1


def test_identity_check_under_review_can_be_rejected_and_resubmitted(client):
    uid, h, alert_id = kyc_under_review(client, "ZZZPR0002F")
    res = decide(client, alert_id, "reject", note="Could not rule out the match from the documents on file")
    assert res.status_code == 200 and res.json()["kyc_status"] == "failed"
    status = client.get(f"/api/kyc/status/{uid}", headers=h).json()
    assert status["status"] == "failed" and status["tier"] == "none" and status["verified_at"] is None
    # The user gets a plain reason, not the reviewer's note or anything about screening lists.
    assert status["reason"] == "We couldn't verify your identity with the details you gave. Please check them and submit again."
    told = notes_titled(client, uid, h, "Identity check not completed")
    assert len(told) == 1 and "documents on file" not in told[0]["body"]
    assert decide(client, alert_id, "approve").status_code == 409

    # No longer stuck in review: they can submit again. But compliance has just said no to this
    # account, so changing the name a little must not get it verified with nobody looking.
    again = submit_kyc(client, uid, h, "ZZZPR0002F", "Test  Pep Jr")
    assert again.status_code == 200 and again.json()["status"] == "review"
    status = client.get(f"/api/kyc/status/{uid}", headers=h).json()
    assert status["status"] == "review" and status["tier"] == "none" and status["verified_at"] is None
    assert status["limits"]["per_day"] == 10000 and "screening" not in json.dumps(status)
    assert pay(client, uid, h, 6000).status_code == 403  # still on basic limits
    assert notes_titled(client, uid, h, "KYC complete") == []
    open_alerts = run(db.aml_alerts.find({"user_id": uid, "status": "open"}).to_list(10))
    assert len(open_alerts) == 1 and open_alerts[0]["id"] != alert_id and open_alerts[0]["txn_id"] is None
    assert open_alerts[0]["rules"][0]["rule"] == "name_screening" and "rejected" in open_alerts[0]["rules"][0]["why"]
    assert submit_kyc(client, uid, h, "ZZZPR0002F", "Asha Rao").status_code == 409  # with our team again

    # The team can say no again, and the rejection is still remembered after a check that fails
    # for another reason (a PAN ending in X doesn't match the name), or with a different PAN.
    assert decide(client, open_alerts[0]["id"], "reject").json()["kyc_status"] == "failed"
    assert submit_kyc(client, uid, h, "ZZZPR0002X", "Asha Rao").json()["status"] == "failed"
    third = submit_kyc(client, uid, h, "ZZZPR0003F", "Asha Rao")
    assert third.json()["status"] == "review"
    assert client.get(f"/api/kyc/status/{uid}", headers=h).json()["tier"] == "none"

    # Only a person can verify this account now.
    newest = run(db.aml_alerts.find_one({"user_id": uid, "status": "open"}))
    res = decide(client, newest["id"], "approve", note="Passport seen; a different person from the listed one")
    assert res.status_code == 200 and res.json()["kyc_status"] == "verified"
    status = client.get(f"/api/kyc/status/{uid}", headers=h).json()
    assert status["status"] == "verified" and status["masked_pan"] == "XXXXX0003F" and status["name"] == "Asha Rao"
    assert len(notes_titled(client, uid, h, "KYC complete")) == 1
    assert run(db.aml_alerts.count_documents({"user_id": uid, "status": "open"})) == 0


def test_a_check_that_failed_at_the_provider_can_still_be_verified_on_resubmission(client):
    # Nothing to do with screening: an ordinary mismatch, corrected by the user, needs no review.
    uid, h = new_user(client)
    failed = submit_kyc(client, uid, h, "ZZZPR0004X", "Asha Rao")
    assert failed.json()["status"] == "failed" and failed.json()["reason"] == "Name doesn't match PAN records"
    assert submit_kyc(client, uid, h, "ZZZPR0004F", "Asha Rao").json()["status"] == "verified"
    assert run(db.aml_alerts.count_documents({"user_id": uid})) == 0


def test_identity_check_sent_to_review_always_has_an_alert_to_decide_it(client, monkeypatch):
    uid, h = new_user(client)
    failing_audit(monkeypatch, "kyc_review")
    with pytest.raises(RuntimeError):
        submit_kyc(client, uid, h, "ZZZPR0005F", "Test Pep")
    monkeypatch.undo()
    # The request broke part-way. If the user is in review (and so can't resubmit), staff must have
    # an alert through which to decide it.
    assert client.get(f"/api/kyc/status/{uid}", headers=h).json()["status"] == "review"
    assert submit_kyc(client, uid, h, "ZZZPR0005F", "Asha Rao").status_code == 409
    alerts = run(db.aml_alerts.find({"user_id": uid}).to_list(10))
    assert len(alerts) == 1 and alerts[0]["status"] == "open" and alerts[0]["txn_id"] is None
    listed = client.get("/api/admin/aml/alerts?kind=identity_check", headers=ADMIN).json()
    assert alerts[0]["id"] in {a["id"] for a in listed}
    res = decide(client, alerts[0]["id"], "approve", note="Different person from the listed one")
    assert res.status_code == 200 and res.json()["kyc_status"] == "verified"
    assert client.get(f"/api/kyc/status/{uid}", headers=h).json()["status"] == "verified"


# ---------------------------------------------------------------- the admin API itself

def test_admin_api_gives_nothing_away_without_the_key(client, monkeypatch):
    from app.config import settings

    uid, h, txn_id, alert_id = held_payment(client)
    decision = f"/api/admin/aml/alerts/{alert_id}/decision"
    bad_json = {"content": b"{not json", "headers": {"Content-Type": "application/json"}}

    def probes(headers):
        """Requests that would each fail validation (422) if validation came before the key check."""
        yield client.post(decision, json={}, headers=headers)
        yield client.post(decision, json={"action": "refund", "note": ""}, headers=headers)
        yield client.post(decision, content=bad_json["content"], headers={**bad_json["headers"], **headers})
        yield client.get("/api/admin/aml/alerts?status=review", headers=headers)
        yield client.get("/api/admin/aml/alerts?kind=nonsense&limit=0", headers=headers)
        yield client.post("/api/admin/sample-data/purge?apply=maybe", headers=headers)

    for headers in ({}, {"X-Admin-Key": "wrong"}, h):
        for res in probes(headers):
            assert res.status_code == 401 and res.json() == {"detail": "Invalid admin key"}
        for path in ("/api/admin/audit/verify", "/api/admin/aml/alerts"):
            assert client.get(path, headers=headers).status_code == 401
        assert client.post("/api/admin/payments/reconcile", headers=headers).status_code == 401

    # Switched off, it answers as if it weren't there, whatever is sent and even with the old key.
    monkeypatch.setattr(settings, "admin_api_key", "")
    for headers in ({}, ADMIN):
        for res in probes(headers):
            assert res.status_code == 404 and res.json() == {"detail": "Not found"}
    monkeypatch.undo()

    # With the key, the same requests are told what is wrong with them.
    for res in probes(ADMIN):
        assert res.status_code == 422
    assert status_of(client, h, txn_id)["status"] == "on_hold"
    assert run(db.aml_alerts.find_one({"id": alert_id}))["status"] == "open"


def test_alert_queue_is_oldest_first_and_every_alert_can_be_reached(client):
    def alerts(query=""):
        res = client.get(f"/api/admin/aml/alerts{query}", headers=ADMIN)
        assert res.status_code == 200, res.json()
        return res.json()

    # Three alerts older than anything else in the queue: a held payment that has waited longest,
    # then an identity check, then a flagged payment that went ahead.
    long_ago = datetime(2020, 1, 1)
    rows = [
        {"id": "AMLQUEUE0001", "txn_id": "UPIQUEUE0001", "outcome": "hold", "rules": [{"rule": "structuring", "severity": "hold", "why": "x"}]},
        {"id": "AMLQUEUE0002", "txn_id": None, "outcome": "review", "rules": [{"rule": "name_screening", "severity": "review", "why": "x"}]},
        {"id": "AMLQUEUE0003", "txn_id": "UPIQUEUE0003", "outcome": "review", "rules": [{"rule": "large_amount", "severity": "review", "why": "x"}]},
    ]
    ids = [r["id"] for r in rows]
    for i, r in enumerate(rows):
        run(db.aml_alerts.insert_one({**r, "user_id": "queue-test", "amount": 9600, "recipient": "x@okaxis", "status": "open", "created_at": long_ago + timedelta(hours=i)}))
    try:
        # Newer alerts, raised by real payments and a real identity check, come after them.
        _, _, _, held = held_payment(client)
        _, _, review = kyc_under_review(client, "ZZZPR0006F")
        uid, h = new_user(client, kyc=True)
        paid = pay(client, uid, step_up(client, h), 25000, to="newshop@okicici").json()
        flagged = run(db.aml_alerts.find_one({"txn_id": paid["transaction_id"]}))["id"]

        queue = alerts()
        assert [a["id"] for a in queue[:3]] == ids  # what has waited longest is first
        assert [a["created_at"] for a in queue] == sorted(a["created_at"] for a in queue)
        assert all("_id" not in a and a["status"] == "open" for a in queue)
        order = [a["id"] for a in queue]
        assert order.index(held) < order.index(review) < order.index(flagged)

        # Paging reaches every alert, however many are open.
        assert [a["id"] for a in alerts("?limit=2")] == ids[:2]
        assert [a["id"] for a in alerts("?limit=2&offset=2")] == [ids[2], order[3]]
        assert [a["id"] for a in alerts("?limit=1&offset=1")] == [ids[1]]
        paged = [a["id"] for start in range(0, len(order), 4) for a in alerts(f"?limit=4&offset={start}")]
        assert paged == order
        assert alerts(f"?offset={len(order)}") == []

        # What somebody is waiting on can be listed on its own, so flagged payments can't crowd it out.
        on_hold = alerts("?kind=held_payment")
        assert on_hold[0]["id"] == ids[0] and held in {a["id"] for a in on_hold}
        assert all(a["outcome"] == "hold" and a["txn_id"] for a in on_hold)
        checks = alerts("?kind=identity_check")
        assert checks[0]["id"] == ids[1] and review in {a["id"] for a in checks}
        assert all(a["txn_id"] is None for a in checks)
        went_ahead = alerts("?kind=flagged_payment")
        assert went_ahead[0]["id"] == ids[2] and flagged in {a["id"] for a in went_ahead}
        assert all(a["outcome"] == "review" and a["txn_id"] for a in went_ahead)
        assert len(on_hold) + len(checks) + len(went_ahead) == len(queue)
        assert [a["id"] for a in alerts("?kind=held_payment&limit=1")] == [ids[0]]

        for bad in ("?limit=0", "?limit=201", "?offset=-1", "?kind=other", "?status=review"):
            assert client.get(f"/api/admin/aml/alerts{bad}", headers=ADMIN).status_code == 422

        # Decided alerts leave the queue; the closed list shows the latest decision first.
        assert decide(client, flagged, "dismiss").status_code == 200
        assert decide(client, held, "reject").status_code == 200
        closed = [a["id"] for a in alerts("?status=closed")]
        assert closed[:2] == [held, flagged]
        assert [a["id"] for a in alerts("?status=closed&kind=held_payment&limit=1")] == [held]
        still_open = {a["id"] for a in alerts()}
        assert held not in still_open and flagged not in still_open and review in still_open
    finally:
        run(db.aml_alerts.delete_many({"user_id": "queue-test"}))
