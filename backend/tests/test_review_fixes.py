"""Regression tests for the issues found in the codebase review."""
import json
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.db import db
from app.main import app
from app.services.sample_data import SEEDED_COLLECTIONS
from tests.test_security import auth, otp_login, run


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


_phones = iter(range(9700000000, 9799999999))


def signed_in(client, phone=None):
    """A fresh user with a PIN set; returns (user_id, session token, device headers)."""
    phone = phone or str(next(_phones))
    first, dev = otp_login(client, phone)
    assert "token" in first, first
    client.post("/api/auth/pin", json={"pin": "4826"}, headers=auth(first["token"]))
    return first["user"]["id"], first["token"], dev


@pytest.mark.parametrize("n, content_type", enumerate(["application/JSON", "Application/Json; charset=utf-8", "text/plain"]))
def test_body_user_id_is_checked_whatever_the_content_type(client, n, content_type):
    _, token, _ = signed_in(client)
    victim, _, _ = signed_in(client)
    body = json.dumps({"user_id": victim, "settings": {"data_sharing": {"marketing": True}}})
    res = client.post("/api/security/update-privacy", content=body, headers=auth(token, {"Content-Type": content_type}))
    assert res.status_code == 403
    assert run(db.privacy_settings.find_one({"user_id": victim})) is None


def test_privacy_update_only_accepts_known_switches(client):
    uid, token, _ = signed_in(client)
    bad = client.post("/api/security/update-privacy", json={"user_id": uid, "settings": {"user_id": "someone-else"}}, headers=auth(token))
    assert bad.status_code == 422
    bad = client.post("/api/security/update-privacy", json={"settings": {"data_retention": {"consent_logs": "0_years"}}}, headers=auth(token))
    assert bad.status_code == 422
    ok = client.post("/api/security/update-privacy", json={"settings": {"data_sharing": {"marketing": True}}}, headers=auth(token))
    assert ok.status_code == 200
    assert run(db.privacy_settings.find_one({"user_id": uid}))["data_sharing"]["marketing"] is True


def test_production_config_fails_closed():
    from app.config import Settings, production_problems

    s = Settings()
    s.demo_mode, s.secret_key, s.field_encryption_key, s.mongo_url, s.webhook_secret = False, "", "", "", ""
    assert len(production_problems(s)) == 4
    s.secret_key, s.field_encryption_key, s.mongo_url, s.webhook_secret = "x" * 48, "k", "mongodb://db", "w"
    assert production_problems(s) == []
    s.demo_mode, s.secret_key = True, ""
    assert production_problems(s) == []


def test_demo_mode_and_https_default_to_production_values(monkeypatch):
    from app import config

    monkeypatch.delenv("DEMO_MODE", raising=False)
    monkeypatch.delenv("REQUIRE_HTTPS", raising=False)
    assert config._bool("DEMO_MODE", False) is False
    src = open(config.__file__).read()
    assert '_bool("DEMO_MODE", True)' not in src


def test_profile_never_returns_pin_or_identity_secrets(client):
    uid, token, _ = signed_in(client)
    for res in (client.get(f"/api/users/{uid}", headers=auth(token)),
                client.put(f"/api/users/{uid}", json={"name": "Asha"}, headers=auth(token))):
        assert res.status_code == 200
        body = res.json().get("user", res.json())
        text = json.dumps(body)
        assert body["id"] == uid and body["pin_set"] is True
        for secret in ("salt", "hash", "pin_attempts", "known_devices", "pan_encrypted", "dob_encrypted", "pan_hash"):
            assert secret not in text


def coins(uid):
    return run(db.users.find_one({"id": uid})).get("reward_coins", 0)


def test_card_bill_coins_are_bounded(client):
    uid, token, _ = signed_in(client)
    h = auth(token)
    for amount in (1e12, "inf", "nan", -5, 0):
        assert client.post("/api/credit-cards/pay-bill", json={"card_bank": "HDFC", "amount": amount}, headers=h).status_code == 422
    before = coins(uid)
    res = client.post("/api/credit-cards/pay-bill", json={"card_bank": "HDFC", "amount": 9_000_000}, headers=h)
    assert res.status_code == 200
    assert coins(uid) - before <= 50 + 30  # per-bill cap plus a possible quest bonus


def test_paid_off_debt_cannot_be_defeated_again(client):
    uid, token, _ = signed_in(client)
    h = auth(token)
    zero = {"name": "Card", "type": "credit_card", "principal": 1000, "outstanding": 0, "interest_rate": 30, "emi_amount": 100, "remaining_tenure": 10}
    assert client.post("/api/debts", json=zero, headers=h).status_code == 422
    debt = client.post("/api/debts", json={**zero, "user_id": uid, "outstanding": 500}, headers=h).json()
    first = client.post(f"/api/debts/{debt['id']}/pay", json={"amount": 500}, headers=h).json()
    assert first["defeated"] is True
    assert client.post(f"/api/debts/{debt['id']}/pay", json={"amount": 500}, headers=h).status_code == 409
    defeats = run(db.game_events.count_documents({"user_id": uid, "action": "boss_defeated"}))
    assert defeats == 1


def test_tiny_goals_are_refused_and_completion_pays_once(client):
    uid, token, _ = signed_in(client)
    h = auth(token)
    assert client.post("/api/savings", json={"user_id": uid, "name": "x", "target_amount": 0.01}, headers=h).status_code == 422
    goal = client.post("/api/savings", json={"user_id": uid, "name": "Trip", "target_amount": 100}, headers=h).json()
    assert client.post("/api/savings/contribute", json={"goal_id": goal["id"], "amount": 100}, headers=h).json()["completed"] is True
    run(db.savings_goals.update_one({"id": goal["id"]}, {"$set": {"current_amount": 0}}))
    client.post("/api/savings/contribute", json={"goal_id": goal["id"], "amount": 100}, headers=h)
    assert run(db.game_events.count_documents({"user_id": uid, "action": "goal_completed"})) == 1


def test_daily_cap_stops_reward_farming(client):
    uid, token, _ = signed_in(client)
    h = auth(token)
    debt = {"user_id": uid, "name": "Loan", "type": "personal_loan", "principal": 1000, "outstanding": 1000, "interest_rate": 12, "emi_amount": 100, "remaining_tenure": 10}
    before = coins(uid)
    for _ in range(10):
        client.post("/api/debts", json=debt, headers=h)
    assert coins(uid) - before == 5 * 3  # debt_added pays 5 coins, three times a day


def test_redeeming_never_overspends(client):
    from app.routers.rewards import DEALS

    uid, token, _ = signed_in(client)
    h = auth(token)
    deal = DEALS[0]
    run(db.users.update_one({"id": uid}, {"$set": {"reward_coins": deal["coins_required"]}}))
    codes = [client.post("/api/rewards/redeem", json={"user_id": uid, "deal_id": deal["id"]}, headers=h).status_code for _ in range(3)]
    assert codes == [200, 400, 400]
    assert coins(uid) >= 0


def test_checkin_pays_once_even_when_requests_race(client):
    from app.services import game

    uid, token, _ = signed_in(client)
    h = auth(token)
    run(db.game_profiles.update_one({"user_id": uid}, {"$set": {"last_checkin": None}}, upsert=True))
    run(game.claim_once(f"checkin:{uid}:{game.today_key()}"))  # as if a parallel request won the race
    assert client.post("/api/game/checkin", json={"user_id": uid}, headers=h).json()["already_checked_in"] is True


def test_spoofed_forwarded_for_does_not_reset_ip_limits(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "otp_sends_per_ip_hour", 3)
    run(db.rate_limits.delete_many({"key": {"$regex": "^otp-send:ip:"}}))
    codes = [client.post("/api/auth/send-otp", json={"phone": f"98000000{i:02d}"}, headers={"X-Forwarded-For": f"10.0.0.{i}"}).status_code for i in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    run(db.rate_limits.delete_many({"key": {"$regex": "^otp-send:ip:"}}))


def test_pin_attempts_reserved_by_parallel_guesses_lock_the_pin(client):
    uid, token, _ = signed_in(client)
    # As if five guesses were in flight at once: each reserved an attempt before comparing.
    run(db.users.update_one({"id": uid}, {"$set": {"pin_attempts": 5}}))
    res = client.post("/api/auth/pin/verify", json={"pin": "4826"}, headers=auth(token))
    assert res.status_code == 423


def test_otp_attempts_are_reserved_before_comparing(client):
    phone = "9811111111"
    code = client.post("/api/auth/send-otp", json={"phone": phone}).json()["demo_otp"]
    run(db.otp_codes.update_one({"phone": phone}, {"$set": {"attempts": 5}}))
    res = client.post("/api/auth/verify-otp", json={"phone": phone, "otp": code, "accept_terms": "2026-10", "confirm_age": True})
    assert res.status_code == 400 and "Too many" in res.json()["detail"]


def test_health_check_works_over_plain_http_when_https_is_required(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "require_https", True)
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/app-config").status_code == 403


def test_debt_plan_rolls_extra_over_and_admits_when_it_never_ends():
    from app.models import DebtStrategy
    from app.services.debt import calculate_debt_payoff

    two = [
        {"name": "small", "outstanding": 1000, "interest_rate": 0, "emi_amount": 100},
        {"name": "big", "outstanding": 150000, "interest_rate": 0, "emi_amount": 100},
    ]
    plan = calculate_debt_payoff(two, DebtStrategy.SNOWBALL, extra_payment=100000)
    assert plan["total_months"] == 2 and plan["pays_off"] is True

    stuck = [{"name": "card", "outstanding": 100000, "interest_rate": 36, "emi_amount": 1000}]
    plan = calculate_debt_payoff(stuck, DebtStrategy.AVALANCHE)
    assert plan["pays_off"] is False and plan["debt_free_date"] is None and plan["total_months"] == 360


def test_loans_are_bounded_by_eligibility_and_reject_nan(client):
    uid, token, _ = signed_in(client)
    h = auth(token)
    base = {"user_id": uid, "loan_type": "loan_against_fd", "tenure": 12, "accept_key_facts": True}
    for amount in (1e15, "NaN", "inf"):
        assert client.post("/api/loans/apply", json={**base, "amount": amount}, headers=h).status_code == 400
    assert client.post("/api/loans/quote", json={**base, "amount": 150000}, headers=h).status_code == 200


def test_model_insights_are_cleaned_before_use():
    from app.services.ai import clean_insight

    assert clean_insight({"description": "no title"}) is None
    assert clean_insight("text") is None
    cleaned = clean_insight({"title": "Cut takeout", "description": "Save ₹2,000", "category": "x", "impact_amount": float("nan"), "user_id": "victim"})
    assert cleaned == {"title": "Cut takeout", "description": "Save ₹2,000", "category": "spending", "impact_amount": None}


def test_csv_import_has_a_row_cap(client, monkeypatch):
    from app.routers import transactions

    uid, token, _ = signed_in(client)
    monkeypatch.setattr(transactions, "MAX_CSV_ROWS", 3)
    rows = "date,amount,merchant\n" + "2026-10-01,100,Shop\n" * 4
    res = client.post(f"/api/transactions/upload-csv/{uid}", files={"file": ("s.csv", rows, "text/csv")}, headers=auth(token))
    assert res.status_code == 400 and "at most 3" in res.json()["detail"]


def test_days_follow_indian_time():
    from datetime import datetime

    from app.services.game import today_key
    from app.utils import ist_day_start_utc

    # 20:00 UTC on the 1st is 01:30 IST on the 2nd.
    assert today_key(datetime(2026, 10, 1, 20, 0)) == "2026-10-02"
    assert ist_day_start_utc(datetime(2026, 10, 1, 20, 0)) == datetime(2026, 10, 1, 18, 30)


def test_kyc_under_review_cannot_be_resubmitted(client):
    uid, token, _ = signed_in(client)
    run(db.users.update_one({"id": uid}, {"$set": {"kyc": {"status": "review"}}}))
    res = client.post("/api/kyc/submit", json={"user_id": uid, "pan": "ABCPE7777F", "full_name": "Test Pep", "dob": "1990-01-01", "consent": True}, headers=auth(token))
    assert res.status_code == 409


def test_erasure_leaves_no_phone_keyed_records(client):
    from app.services import privacy

    uid, _, _ = signed_in(client)
    phone = run(db.users.find_one({"id": uid}))["phone"]
    client.post("/api/auth/send-otp", json={"phone": phone})
    run(privacy.erase(uid))
    assert run(db.otp_codes.find_one({"phone": phone})) is None
    assert run(db.rate_limits.count_documents({"key": {"$regex": phone}})) == 0


def sign_up(client, monkeypatch, demo_mode):
    """A brand-new account, created with demo mode on or off; returns (user_id, auth headers)."""
    from app.config import settings

    phone = str(next(_phones))
    # The code only comes back in the response in demo mode, so ask for it before switching.
    code = client.post("/api/auth/send-otp", json={"phone": phone}).json()["demo_otp"]
    monkeypatch.setattr(settings, "demo_mode", demo_mode)
    res = client.post("/api/auth/verify-otp", json={"phone": phone, "otp": code, "accept_terms": "2026-10", "confirm_age": True})
    assert res.status_code == 200, res.text
    uid, headers = res.json()["user"]["id"], auth(res.json()["token"])
    assert client.post("/api/auth/pin", json={"pin": "4826"}, headers=headers).status_code == 200
    return uid, headers


def test_real_accounts_start_empty(client, monkeypatch):
    uid, h = sign_up(client, monkeypatch, demo_mode=False)
    for collection in (db.transactions, db.debts, db.savings_goals):
        assert run(collection.count_documents({"user_id": uid})) == 0, collection.name
    for path in (f"/api/transactions/{uid}", f"/api/debts/{uid}", f"/api/savings/{uid}"):
        assert client.get(path, headers=h).json() == [], path

    # The screens a new user lands on still load, showing zeros instead of invented money.
    dash = client.get(f"/api/dashboard/{uid}", headers=h)
    assert dash.status_code == 200
    dash = dash.json()
    assert dash["income"] == 0 and dash["recent_transactions"] == [] and dash["category_breakdown"] == {}
    assert dash["spending"] == {"this_month": 0, "last_month": 0, "change_percentage": 0, "remaining_balance": 0}
    assert dash["debts"] == {"total": 0, "monthly_emi": 0, "count": 0}
    assert dash["savings"] == {"total_saved": 0, "total_target": 0, "progress": 0, "goals_count": 0}
    # No advice about spending habits when there is no spending to base it on.
    assert dash["recommended_action"] is None
    summary = client.get(f"/api/analytics/summary/{uid}", headers=h).json()
    assert summary["this_month_spending"] == 0 and summary["total_income"] == 0 and summary["transaction_count"] == 0
    profile = client.get(f"/api/game/profile/{uid}", headers=h)
    assert profile.status_code == 200
    assert profile.json()["xp"] == 0 and profile.json()["coins"] == 0 and len(profile.json()["quests"]) == 3
    analysis = client.get(f"/api/debts/analysis/{uid}", headers=h).json()
    assert analysis["total_debt"] == 0 and analysis["avalanche_analysis"] is None
    assert client.get(f"/api/analytics/insights/{uid}", headers=h).json() == []
    assert client.get(f"/api/analytics/expense-reduction/{uid}", headers=h).json() == []
    # Nothing left over to save from, so no savings plans (the Goals screen hides the section).
    assert client.get(f"/api/savings/suggestions/{uid}", headers=h).json() == []


def test_advice_starts_once_there_is_something_to_go_on(client, monkeypatch):
    uid, h = sign_up(client, monkeypatch, demo_mode=False)
    now = datetime.utcnow().isoformat()
    spend = {"user_id": uid, "date": now, "amount": 450, "type": "debit", "merchant": "Cafe", "category": "food"}
    assert client.post("/api/transactions", json=spend, headers=h).status_code == 200
    assert client.get(f"/api/dashboard/{uid}", headers=h).json()["recommended_action"]["type"] == "expense"
    # Spending more than came in leaves nothing to save: still no plans of zero rupees.
    assert client.get(f"/api/savings/suggestions/{uid}", headers=h).json() == []

    pay = {"user_id": uid, "date": now, "amount": 40000, "type": "credit", "merchant": "Employer", "category": "salary"}
    assert client.post("/api/transactions", json=pay, headers=h).status_code == 200
    assert client.get(f"/api/dashboard/{uid}", headers=h).json()["recommended_action"]["type"] == "savings"
    plans = client.get(f"/api/savings/suggestions/{uid}", headers=h).json()
    assert [p["type"] for p in plans] == ["safe", "moderate", "aggressive"] and all(p["amount"] > 0 for p in plans)


def test_demo_accounts_still_get_sample_data(client, monkeypatch):
    uid, h = sign_up(client, monkeypatch, demo_mode=True)
    assert run(db.transactions.count_documents({"user_id": uid})) > 0
    assert run(db.debts.count_documents({"user_id": uid})) == 4
    assert run(db.savings_goals.count_documents({"user_id": uid})) == 1
    assert client.get(f"/api/dashboard/{uid}", headers=h).json()["debts"]["count"] == 4

    # Every invented row says so, including ones added later by the demo sync, and the API passes it on.
    assert client.post(f"/api/transactions/mock-sync/{uid}", headers=h).status_code == 200
    for name in SEEDED_COLLECTIONS:
        assert run(db[name].count_documents({"user_id": uid, "sample": {"$ne": True}})) == 0, name
    assert all(d["sample"] is True for d in client.get(f"/api/debts/{uid}", headers=h).json())


def test_sample_data_is_not_added_on_a_later_sign_in(client, monkeypatch):
    from app.config import settings

    uid, _ = sign_up(client, monkeypatch, demo_mode=False)
    phone = run(db.users.find_one({"id": uid}))["phone"]
    # Even if the server is later run in demo mode, an existing account isn't filled with samples.
    monkeypatch.setattr(settings, "demo_mode", True)
    again, _ = otp_login(client, phone)
    assert again.get("mfa_required") is True
    assert run(db.transactions.count_documents({"user_id": uid})) == 0
    assert run(db.debts.count_documents({"user_id": uid})) == 0


ADMIN = {"X-Admin-Key": "test-admin-key"}
PURGE = "/api/admin/sample-data/purge"


@pytest.fixture
def other_rows_kept():
    """The purge covers the whole database: afterwards, put back what it took from other tests' accounts."""
    before = {name: run(db[name].find({}).to_list(None)) for name in SEEDED_COLLECTIONS}
    yield
    for name, rows in before.items():
        left = {r["_id"] for r in run(db[name].find({}, {"_id": 1}).to_list(None))}
        gone = [r for r in rows if r["_id"] not in left]
        if gone:
            run(db[name].insert_many(gone))


def add_own_rows(client, uid, h):
    """What a person enters themselves: a debt, a goal and a transaction."""
    debt = {"user_id": uid, "name": "Bike loan", "type": "personal_loan", "principal": 60000, "outstanding": 42000,
            "interest_rate": 11, "emi_amount": 3000, "remaining_tenure": 16}
    goal = {"user_id": uid, "name": "Trip", "target_amount": 30000}
    txn = {"user_id": uid, "date": datetime.utcnow().isoformat(), "amount": 320, "type": "debit", "merchant": "Chai stall", "category": "food"}
    for path, body in (("/api/debts", debt), ("/api/savings", goal), ("/api/transactions", txn)):
        assert client.post(path, json=body, headers=h).status_code == 200, path


def rows(uid):
    return {name: run(db[name].count_documents({"user_id": uid})) for name in SEEDED_COLLECTIONS}


def test_sample_rows_can_be_purged_once_demo_mode_is_off(client, monkeypatch, other_rows_kept):
    from app.config import settings

    uid, h = sign_up(client, monkeypatch, demo_mode=True)
    add_own_rows(client, uid, h)
    seeded = rows(uid)

    # Needs the admin key, and does nothing while the server is a demo.
    assert client.post(PURGE, params={"apply": True}).status_code == 401
    assert client.post(PURGE, params={"apply": True}, headers=ADMIN).status_code == 409
    assert rows(uid) == seeded

    monkeypatch.setattr(settings, "demo_mode", False)
    dry = client.post(PURGE, headers=ADMIN).json()
    assert dry["applied"] is False and rows(uid) == seeded
    assert all(dry["would_remove"][name] >= seeded[name] - 1 for name in SEEDED_COLLECTIONS)

    done = client.post(PURGE, params={"apply": True}, headers=ADMIN).json()
    assert done == {"applied": True, "removed": dry["would_remove"]}
    # Only what the person entered is left, and the screens now show just that.
    assert rows(uid) == {"transactions": 1, "debts": 1, "savings_goals": 1}
    assert run(db.transactions.count_documents({"sample": True})) == 0
    assert [d["name"] for d in client.get(f"/api/debts/{uid}", headers=h).json()] == ["Bike loan"]
    assert [g["name"] for g in client.get(f"/api/savings/{uid}", headers=h).json()] == ["Trip"]
    assert client.get(f"/api/dashboard/{uid}", headers=h).json()["debts"] == {"total": 42000, "monthly_emi": 3000, "count": 1}


def test_purge_can_reach_accounts_seeded_before_rows_were_flagged(client, monkeypatch, other_rows_kept):
    from app.config import settings

    uid, h = sign_up(client, monkeypatch, demo_mode=True)
    # An account from before the flag: seeded in the same instant it was created, rows unmarked.
    joined = datetime.utcnow() - timedelta(days=40)
    run(db.users.update_one({"id": uid}, {"$set": {"created_at": joined}}))
    for name in SEEDED_COLLECTIONS:
        run(db[name].update_many({"user_id": uid}, {"$unset": {"sample": ""}, "$set": {"created_at": joined + timedelta(milliseconds=40)}}))
    add_own_rows(client, uid, h)  # entered today, long after sign-up
    seeded = rows(uid)

    monkeypatch.setattr(settings, "demo_mode", False)
    # Unmarked rows are left alone unless asked for.
    client.post(PURGE, params={"apply": True}, headers=ADMIN)
    assert rows(uid) == seeded

    dry = client.post(PURGE, params={"untagged_signup_rows": True}, headers=ADMIN).json()["would_remove"]
    assert rows(uid) == seeded and all(dry[name] >= seeded[name] - 1 for name in SEEDED_COLLECTIONS)
    client.post(PURGE, params={"apply": True, "untagged_signup_rows": True}, headers=ADMIN)
    assert rows(uid) == {"transactions": 1, "debts": 1, "savings_goals": 1}
    assert [d["name"] for d in client.get(f"/api/debts/{uid}", headers=h).json()] == ["Bike loan"]
