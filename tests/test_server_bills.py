"""Bills: whose they are, and that no payment gets lost."""
import threading
from datetime import timedelta

import pytest

from homebound_server.db import iso, utc_now
from server_helpers import Harness, account, setup_map


def test_a_quote_shows_a_manager_only_the_map_they_manage() -> None:
    """The owner's other maps, their IDs and the owner's total stay out of it."""
    harness = Harness()
    map_id, kira, _ = setup_map(harness)
    harness.credit(kira, 1e10)
    other = harness.make_map(kira)
    code = harness.api("POST", f"/api/maps/{map_id}/invites", kira, json={"role": "manager"}).json()["code"]
    mo = harness.login(91000003, "Mo")
    harness.api("POST", f"/api/invites/{code}/accept", mo)
    quote = harness.api("GET", f"/api/billing/quote?map={map_id}&seats=20", mo).json()
    assert set(quote["prices"]) == {map_id} and quote["after"] == quote["prices"][map_id]
    assert other in harness.api("GET", f"/api/billing/quote?map={map_id}&seats=20", kira).json()["prices"]


def test_a_payment_during_a_charge_is_not_lost() -> None:
    """Charging reads and writes the balance in one go; a payment of another thread waits."""
    harness = Harness()
    _, kira, _ = setup_map(harness)
    service = harness.service
    payer = service.maps.payer_for_account(1)
    before, total = service.billing.row(payer)["balance_isk"], service.billing.total
    paying: list[threading.Thread] = []

    def total_while_paying(payer_id):
        if not paying:
            paying.append(threading.Thread(target=lambda: service.db.execute(
                "UPDATE billing SET balance_isk = balance_isk + 500 WHERE payer_id=?", (payer,))))
            paying[0].start()
            paying[0].join(0.2)
        return total(payer_id)
    service.billing.total = total_while_paying
    service.billing.settle(payer)
    paying[0].join(5)
    assert service.db.value("SELECT balance_isk FROM billing WHERE payer_id=?", (payer,)) == pytest.approx(before + 500, abs=1)


def test_a_price_is_only_given_for_a_possible_number_of_seats() -> None:
    """Neither less than none nor more than there are players."""
    harness = Harness()
    kira = harness.login(91000001, "Kira")
    codes = [harness.api("GET", f"/api/billing/quote?new_map_seats={seats}", kira).status_code for seats in ("5", "-5", "1000000000", "x")]
    assert codes == [200, 400, 400, 400]


def test_a_missed_payment_counts_once_when_two_threads_look(monkeypatch) -> None:
    """The wallet job and a member who joins may see it at the same moment; a second strike would cost the days of grace."""
    harness = Harness()
    map_id, _, _ = setup_map(harness)
    service = harness.service
    payer = service.db.value("SELECT payer_id FROM maps WHERE id=?", (map_id,))
    late = utc_now() + timedelta(days=400)
    strike, states = service.billing._strike, []
    other = threading.Thread(target=lambda: states.append(service.billing.evaluate(payer, late)))

    def other_looks_now(*arguments) -> None:
        if not other.ident:
            other.start()
            other.join(0.2)
            assert other.is_alive() and not states               # it waits
        strike(*arguments)
    monkeypatch.setattr(service.billing, "_strike", other_looks_now)
    first = service.billing.evaluate(payer, late)
    other.join(5)
    assert states == [first]
    assert service.db.value("SELECT max(count) FROM payment_strikes") == 1


def test_invites_that_ended_are_deleted() -> None:
    """By the daily job; the others stay."""
    harness = Harness()
    map_id, kira, bob = setup_map(harness)
    for uses in (1, 5):
        code = harness.api("POST", f"/api/maps/{map_id}/invites", kira, json={"role": "viewer", "uses": uses, "hours": 24}).json()["code"]
        harness.api("POST", f"/api/invites/{code}/accept", harness.login(91000030 + uses, f"New {uses}"))
    harness.service.purge_old_records()
    assert [row["uses_left"] for row in harness.service.db.all("SELECT uses_left FROM invites WHERE map_id=? AND role='viewer'", (map_id,))] == [4]
    harness.service.purge_old_records(utc_now() + timedelta(days=2))
    assert harness.service.db.value("SELECT count(*) FROM invites WHERE role='viewer'") == 0


def test_a_payment_during_a_status_check_does_not_break_it(monkeypatch) -> None:
    """The wallet job pays the bill between looking at the state and reading the dates."""
    harness = Harness()
    map_id, _, _ = setup_map(harness)
    billing, db = harness.service.billing, harness.service.db
    payer = db.value("SELECT payer_id FROM maps WHERE id=?", (map_id,))
    db.execute("UPDATE billing SET balance_isk=0, trial_until=NULL, paid_until=? WHERE payer_id=?",
               (iso(utc_now() - timedelta(days=20)), payer))
    evaluate = billing.evaluate
    paying = threading.Thread(target=lambda: billing.credit(payer, 1e9))

    def evaluate_then_pay(payer_id, now=None) -> str:
        state = evaluate(payer_id, now)
        if not paying.ident:
            paying.start()
            paying.join(0.2)
        return state
    monkeypatch.setattr(billing, "evaluate", evaluate_then_pay)
    assert billing.status(map_id, 1)["state"] == "read_only"
    paying.join(5)
    assert billing.status(map_id, 1)["state"] == "active"


def test_a_huge_balance_stops_nothing() -> None:
    """Its end would be after the last date Python knows."""
    harness = Harness()
    map_id, kira, _ = setup_map(harness)
    harness.credit(kira, 1e18)
    assert harness.service.billing.status(map_id, 1)["paid_until"].startswith("21")


def test_a_deleted_account_leaves_no_map_name_or_billing_behind() -> None:
    """After the 12 months the privacy policy names. The names of other deleted maps go after 12 months too."""
    harness = Harness()
    _, kira, bob = setup_map(harness)
    harness.credit(bob, 1e9)
    theirs = harness.make_map(bob, name="Bob's old one", client_id="b" * 8)
    assert harness.api("POST", f"/api/maps/{theirs}/delete", bob).status_code == 200
    db, payer = harness.service.db, harness.service.maps.payer_for_account(1)
    for map_id in [row["id"] for row in db.all("SELECT id FROM maps WHERE payer_id=?", (payer,))]:
        harness.service.maps.delete(map_id)
    assert harness.api("POST", "/api/account/delete", kira, json={"confirm": "DELETE"}).status_code == 200
    harness.service.purge_old_records(utc_now() + timedelta(days=300))
    assert db.value("SELECT count(*) FROM maps") == 2
    harness.service.purge_old_records(utc_now() + timedelta(days=400))
    assert [db.value(f"SELECT count(*) FROM {table}") for table in ("maps", "accounts")] == [0, 1]
    assert db.value("SELECT count(*) FROM billing WHERE payer_id=?", (payer,)) == 0
    assert db.value("SELECT count(*) FROM payers WHERE id=?", (payer,)) == 0


@pytest.mark.parametrize("corp_id, state", [(1000044, "warning"), (98000001, "read_only")], ids=["NPC corp", "player corp"])
def test_a_missed_payment_counts_for_a_player_corp_only(corp_id, state) -> None:
    """The members of an NPC corp are strangers: one who doesn't pay costs the others nothing."""
    harness = Harness()
    harness.eve.corps |= {91000001: corp_id, 91000002: corp_id}
    _, kira, bob = setup_map(harness)
    harness.credit(bob, 1e9)
    harness.make_map(bob, name="Bob's", client_id="b" * 8)
    db, billing = harness.service.db, harness.service.billing
    first, second = (harness.service.maps.payer_for_account(account(harness, token)) for token in (kira, bob))
    for payer in (first, second):
        db.execute("UPDATE billing SET balance_isk=0, trial_until=NULL, paid_until=? WHERE payer_id=?",
                   (iso(utc_now() - timedelta(hours=1)), payer))
    assert billing.evaluate(first) == "warning"
    assert billing.evaluate(second) == state
    db.execute("UPDATE billing SET lapsed_at=NULL WHERE payer_id=?", (first,))
    assert billing.evaluate(first) == "read_only"           # their own second miss still counts
