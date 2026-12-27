"""Rights that ended stay ended: old invites and access lists."""
import threading
from datetime import timedelta

import pytest

from conftest import HOME
from homebound.sync.protocol import MAX_MESSAGE_BYTES
from homebound_server import app as app_module
from homebound_server.auth import AuthError
from homebound_server.db import iso, utc_now
from homebound_server.hub import Connection
from server_helpers import Harness, Socket, account, security_events, setup_map


def invite(harness, map_id, token, role="editor", uses=5) -> str:
    """Return a new invite code."""
    return harness.api("POST", f"/api/maps/{map_id}/invites", token, json={"role": role, "uses": uses}).json()["code"]


def add_manager(harness, map_id, kira, char_id=91000003, name="Mo") -> str:
    """Put another manager on the map and return their session."""
    token = harness.login(char_id, name)
    assert harness.api("POST", f"/api/invites/{invite(harness, map_id, kira, 'manager')}/accept", token).status_code == 200
    return token


def test_a_removed_member_cannot_come_back_with_an_old_code() -> None:
    """Neither with a code they made nor with one they saw; a new one from the owner works."""
    harness = Harness()
    map_id, kira, _ = setup_map(harness)
    mo = add_manager(harness, map_id, kira)
    codes = [invite(harness, map_id, mo), invite(harness, map_id, kira, "manager")]
    assert harness.api("DELETE", f"/api/maps/{map_id}/members/{account(harness, mo)}", kira).status_code == 200
    for code in codes:
        assert harness.api("POST", f"/api/invites/{code}/accept", mo).status_code == 400
    assert harness.api("POST", f"/api/invites/{invite(harness, map_id, kira)}/accept", mo).json()["role"] == "editor"


def test_a_demoted_manager_cannot_promote_themselves_again() -> None:
    """The invites for higher roles end with the demotion; those for the new role and below stay."""
    harness = Harness()
    map_id, kira, _ = setup_map(harness)
    mo = add_manager(harness, map_id, kira)
    codes = {role: invite(harness, map_id, kira, role) for role in ("manager", "editor", "viewer")}
    path = f"/api/maps/{map_id}/members/{account(harness, mo)}"
    assert harness.api("PATCH", path, kira, json={"role": "viewer"}).status_code == 200
    answers = {role: harness.api("POST", f"/api/invites/{code}/accept", mo) for role, code in codes.items()}
    assert {role: answer.status_code for role, answer in answers.items()} == {"manager": 400, "editor": 400, "viewer": 200}
    assert answers["viewer"].json()["role"] == "viewer"
    # a promotion ends nothing
    code = invite(harness, map_id, kira, "manager")
    assert harness.api("PATCH", path, kira, json={"role": "editor"}).status_code == 200
    assert harness.api("POST", f"/api/invites/{code}/accept", mo).json()["role"] == "manager"


def test_a_manager_who_leaves_takes_no_code_along() -> None:
    """Managers see every code, so leaving ends them; an editor who leaves ends none."""
    harness = Harness()
    map_id, kira, bob = setup_map(harness)
    mo = add_manager(harness, map_id, kira)
    code = invite(harness, map_id, kira)
    assert harness.api("DELETE", f"/api/maps/{map_id}/members/{account(harness, bob)}", bob).status_code == 200
    assert code in str(harness.api("GET", f"/api/maps/{map_id}", kira).json()["invites"])
    assert harness.api("DELETE", f"/api/maps/{map_id}/members/{account(harness, mo)}", mo).status_code == 200
    assert harness.api("GET", f"/api/maps/{map_id}", kira).json()["invites"] == []


def test_the_access_list_is_no_way_around_the_manager_rule() -> None:
    """A manager's entry or removal that would take another manager off is refused and undone; the owner may."""
    harness = Harness()
    map_id, kira, bob = setup_map(harness)
    mo = add_manager(harness, map_id, kira)
    path = f"/api/maps/{map_id}/access"
    entry = {"kind": "char", "value": "91000003"}
    roles = lambda: sorted(member["role"] for member in harness.api("GET", f"/api/maps/{map_id}", kira).json()["members"])  # noqa: E731
    assert harness.api("PATCH", f"/api/maps/{map_id}/members/{account(harness, bob)}", kira,
                       json={"role": "manager"}).status_code == 200
    assert harness.api("POST", path, mo, json=entry).json()["error"] == "forbidden"
    assert harness.api("GET", f"/api/maps/{map_id}", kira).json()["access"] == []
    assert roles() == ["manager", "manager", "owner"]
    assert harness.api("POST", path, kira, json=entry).json()["removed"] == 1       # the owner takes bob off
    assert harness.api("DELETE", f"{path}/char/91000003", mo).json() == {"removed": 0}   # empty again: open to all


def test_a_name_lookup_at_eve_holds_nobody_up(monkeypatch) -> None:
    """It runs beside the event loop, which every edit goes through."""
    harness = Harness()
    map_id, kira, _ = setup_map(harness)
    threads = []
    monkeypatch.setattr(harness.service.eve, "names", lambda ids: threads.append(threading.get_ident()) or {})
    monkeypatch.setattr(harness.service.access, "add", lambda *_: threads.append(threading.get_ident()) or [])
    assert harness.api("POST", f"/api/maps/{map_id}/access", kira, json={"kind": "char", "value": "91000001"}).status_code == 200
    assert len(set(threads)) == 2
    too_big = {"kind": "char", "value": "9" * 30}
    assert harness.api("POST", f"/api/maps/{map_id}/access", kira, json=too_big).json()["error"] == "invalid"
    assert harness.api("DELETE", f"/api/maps/{map_id}/access/char/{'9' * 30}", kira).status_code == 400


def test_a_manager_dropped_by_the_access_list_loses_the_invites_too() -> None:
    """They know the codes of the invites they made."""
    harness = Harness()
    map_id, kira, _ = setup_map(harness)
    mo = add_manager(harness, map_id, kira)
    for char_id in ("91000003", "91000002"):
        assert harness.api("POST", f"/api/maps/{map_id}/access", kira, json={"kind": "char", "value": char_id}).status_code == 200
    invite(harness, map_id, mo)
    assert harness.api("DELETE", f"/api/maps/{map_id}/access/char/91000003", kira).status_code == 200
    assert harness.service.maps.role(map_id, account(harness, mo)) is None
    assert harness.service.maps.invites(map_id) == []


@pytest.mark.parametrize("wrong", [{"name": ["x"]}, {"ops": {"a": 1}}, {"corp": True, "char_id": [1]}, {"client_id": 12345678},
                                   {"corp": "false", "char_id": 91000001}])       # as a yes the last one is "forbidden"
def test_a_new_map_of_the_wrong_types_is_refused(wrong) -> None:
    """With an answer, not an error in the server."""
    harness = Harness()
    kira = harness.login(91000001, "Kira")
    reply = harness.api("POST", "/api/maps", kira, json={"name": "X", "client_id": "a" * 8, "ops": [], **wrong})
    assert (reply.status_code, reply.json()["error"]) == (400, "invalid")


def test_nobody_becomes_the_owner_while_the_hourly_check_removes_them(monkeypatch) -> None:
    """The owner leaves in another thread between the check and the removal: that has to wait, or the map ends up without anyone."""
    harness = Harness()
    map_id, kira, bob = setup_map(harness, role="manager")
    service, owner = harness.service, account(harness, kira)
    service.db.execute("INSERT INTO map_access (map_id, kind, subject_id, name, added_by, added_at) VALUES (?,?,?,?,?,?)",
                       (map_id, "char", 91000001, "Kira", owner, "2026-01-01T00:00:00+00:00"))
    check, left = service.access._unallowed, threading.Event()
    leaving = threading.Thread(target=lambda: (service.maps.leave(map_id, owner), left.set()))

    def owner_leaves_now(checked: str) -> list[int]:
        gone = check(checked)
        leaving.start()
        assert not left.wait(0.2)
        return gone
    monkeypatch.setattr(service.access, "_unallowed", owner_leaves_now)
    assert service.corps.remove_leavers() == [(map_id, account(harness, bob))]
    leaving.join(5)
    assert left.is_set()


def test_presence_for_a_character_of_someone_else_is_logged(caplog) -> None:
    """Like every other refusal."""
    caplog.set_level("INFO", "homebound.security")
    harness = Harness()
    map_id, _, bob = setup_map(harness)
    link = Socket(harness, bob, "b" * 8, protocol=3)
    link.join(map_id)
    caplog.clear()
    link.send({"t": "presence", "map": map_id, "char_id": 91000001, "system_id": HOME.id})
    assert link.until("error")["code"] == "forbidden"
    link.close()
    assert [event["code"] for event in security_events(caplog)] == ["forbidden"]


def test_a_new_ceo_ends_the_old_ones_invites_for_managers() -> None:
    """Only an owner may make managers, and the old CEO is one no longer. The other invites stay."""
    harness = Harness()
    harness.eve.corps |= {91000001: 98000001, 91000002: 98000001}
    harness.eve.corp_info[98000001] = {"name": "Hole Dwellers", "ceo_id": 91000001}
    old, _ = harness.login(91000001, "Old"), harness.login(91000002, "New")
    harness.service.billing.credit(harness.service.maps.payer_for_corp(98000001), 1e9)
    map_id = harness.make_map(old, name="Corp", corp=True, char_id=91000001)
    codes = {role: invite(harness, map_id, old, role) for role in ("manager", "editor", "viewer")}
    harness.eve.corp_info[98000001] = {"name": "Hole Dwellers", "ceo_id": 91000002}
    harness.service.poll_affiliations()
    assert {each["role"]: each["code"] for each in harness.service.maps.invites(map_id)} == {
        role: codes[role] for role in ("editor", "viewer")}


def test_a_former_ceo_who_is_a_viewer_again_leaves_no_invites() -> None:
    """A viewer may invite nobody, so the invites for editors end too."""
    harness = Harness()
    map_id, ceo, viewer = corp_map(harness)
    assert harness.api("POST", "/api/account/delete", ceo, json={"confirm": "DELETE"}).status_code == 200
    for role in ("editor", "viewer"):
        invite(harness, map_id, viewer, role)
    harness.login(91000001, "Ceo")
    harness.service.poll_affiliations()
    assert harness.service.maps.role(map_id, account(harness, viewer)) == "viewer"
    assert [each["role"] for each in harness.service.maps.invites(map_id)] == ["viewer"]


def corp_map(harness: Harness) -> tuple[str, str, str]:
    """Return a corp map that a member joined by the switch: (map, the CEO's token, the member's token)."""
    harness.eve.corps |= {91000001: 98000001, 91000002: 98000001}
    harness.eve.corp_info[98000001] = {"name": "Hole Dwellers", "ceo_id": 91000001}
    ceo, member = harness.login(91000001, "Ceo"), harness.login(91000002, "Member")
    harness.service.billing.credit(harness.service.maps.payer_for_corp(98000001), 1e9)
    map_id = harness.make_map(ceo, name="Corp", corp=True, char_id=91000001)
    harness.api("POST", f"/api/maps/{map_id}/corp", ceo, json={"corp_join": True})
    assert harness.api("POST", f"/api/maps/{map_id}/corp-join", member).json()["role"] == "viewer"
    return map_id, ceo, member


def test_who_inherits_a_corp_map_as_a_viewer_is_one_again_under_the_next_ceo() -> None:
    """The CEO deletes the account, the viewer who joined by the switch gets the map, and then the CEO is back."""
    harness = Harness()
    map_id, ceo, viewer = corp_map(harness)
    role = lambda: harness.service.maps.role(map_id, account(harness, viewer))      # noqa: E731
    assert harness.api("POST", "/api/account/delete", ceo, json={"confirm": "DELETE"}).status_code == 200
    assert role() == "owner"
    harness.service.poll_affiliations()
    harness.login(91000001, "Ceo")
    harness.service.poll_affiliations()
    assert role() == "viewer"


def test_broken_requests_and_messages_are_logged(caplog) -> None:
    """Each kind once per socket, so that nobody can fill the log."""
    harness = Harness()
    _, kira, _ = setup_map(harness)
    caplog.set_level("INFO", "homebound.security")
    link = Socket(harness, kira, "a" * 8)

    def codes() -> list[str]:
        found = [event["code"] for event in security_events(caplog) if "code" in event]
        caplog.clear()
        return found
    codes()
    for _ in range(3):
        link.ws.send_text("{")
        link.ws.send_text('"' + "x" * MAX_MESSAGE_BYTES + '"')
        link.until("error")
        link.until("error")
    link.close()
    assert codes() == ["invalid", "too_large"]
    assert harness.api("POST", "/api/maps", kira, json={"client_id": "a" * 8, "corp": 0}).status_code == 400
    assert harness.api("POST", "/api/account/delete", kira, content=b" " * (app_module.MAX_BODY_BYTES + 1)).status_code == 413
    assert harness.client.post("/api/login/exchange", json={"code": ["x"]}).status_code == 400
    assert codes() == ["invalid", "too_large", "invalid"]


def test_leaving_for_good_is_logged(caplog) -> None:
    """Both sign every device out."""
    harness = Harness()
    kira = harness.login(91000001, "Kira")
    code = harness.api("POST", "/api/account/characters", kira).json()["link_code"]
    kira = harness.login(91000003, "Alt", link=code, token=kira)
    caplog.set_level("INFO", "homebound.security")
    assert harness.api("DELETE", "/api/account/characters/91000003", kira).status_code == 200
    kira = harness.login(91000001, "Kira")
    assert harness.api("POST", "/api/account/delete", kira, json={"confirm": "DELETE"}).status_code == 200
    events = [event["event"] for event in security_events(caplog)]
    assert events == ["character_removed", "allowed", "signed_in_at_eve", "signed_in", "account_deleted", "allowed"]


@pytest.mark.parametrize("change", [{"protocol": True}, {"app": ["1.0.8"]}, {"client_id": 12345678}])
def test_a_hello_with_values_of_another_type_is_refused(change) -> None:
    """They aren't turned into the right type."""
    harness = Harness()
    token = harness.login(91000001, "Kira")
    with harness.client.websocket_connect("/ws") as socket:
        socket.send_json({"t": "hello", "id": 1, "token": token, "protocol": 3, "app": "1.0.8", "client_id": "a" * 8} | change)
        assert socket.receive_json()["t"] == "error"


def test_a_member_removed_during_a_join_gets_nothing_more(monkeypatch) -> None:
    """The job removes them between the check of the role and the answer."""
    harness = Harness()
    map_id, _, bob = setup_map(harness)
    hub, maps = harness.service.hub, harness.service.maps
    account_id, sent = account(harness, bob), []
    link = Connection(account_id, "b" * 8, sent.append)
    hub.connected(link)
    role = maps.role

    def role_then_remove(*arguments):
        found = role(*arguments)
        if not job.ident:
            job.start()
            job.join(0.2)
        return found
    job = threading.Thread(target=lambda: maps.leave(map_id, account_id))
    monkeypatch.setattr(maps, "role", role_then_remove)
    hub.join(link, map_id, 0)
    job.join(5)
    assert link.id not in hub.subscribers.get(map_id, {})


def test_a_login_state_works_once_when_it_comes_twice_at_once(monkeypatch) -> None:
    """Two callbacks run in two worker threads."""
    harness = Harness()
    auth = harness.service.auth
    harness.service.db.execute("INSERT INTO pending_logins (state, client_state, created_at) VALUES ('s', 'c', ?)", (iso(utc_now()),))
    require, results = auth.require_pending, []

    def take() -> None:
        try:
            auth.take_pending("s")
            results.append("taken")
        except AuthError:
            results.append("refused")
    other = threading.Thread(target=take)

    def require_then_other(state):
        found = require(state)
        if not other.ident:
            other.start()
            other.join(0.2)
        return found
    monkeypatch.setattr(auth, "require_pending", require_then_other)
    take()
    other.join(5)
    assert sorted(results) == ["refused", "taken"]


@pytest.mark.parametrize("steps", [
    ("npc", "poll", "login", "home", "poll", "login", "npc", "poll", "sold", "buyer", "poll"),
    ("npc", "poll", "login", "sold", "poll", "buyer", "poll"),
    ("npc", "login", "poll", "sold", "poll", "buyer", "poll"),
], ids=["an earlier visit", "a login just before the sale", "a login before the poll"])
def test_a_sold_character_never_opens_the_buyers_corp_map(steps, monkeypatch) -> None:
    """The seller keeps the account and a second character; the buyer never signs in to Homebound."""
    monkeypatch.setattr(app_module, "LOGINS_PER_MINUTE", 100)
    harness = Harness()
    home, buyers, sold, main, ceo = 98000001, 98000002, 91000001, 91000003, 91000009
    harness.eve.corps |= {sold: home, main: home, ceo: buyers}
    harness.eve.corp_info[buyers] = {"name": "Buyers", "ceo_id": ceo}
    token = harness.login(main, "Main")
    code = harness.api("POST", "/api/account/characters", token).json()["link_code"]
    harness.login(sold, "Sold", link=code, token=token)
    owner = harness.login(ceo, "Ceo")
    harness.service.billing.credit(harness.service.maps.payer_for_corp(buyers), 1e10)
    map_id = harness.make_map(owner, name="Corp", corp=True, char_id=ceo)
    assert harness.api("POST", f"/api/maps/{map_id}/corp", owner, json={"corp_join": True}).status_code == 200
    for step in steps:
        if step == "poll":
            harness.service.poll_affiliations()
        elif step == "login":
            harness.login(sold, "Sold")
        elif step == "sold":
            harness.eve.owner_hashes[sold] = "buyer"
        else:
            harness.eve.corps[sold] = {"npc": 1000044, "home": home, "buyer": buyers}[step]
    token = harness.login(main, "Main")
    assert harness.api("POST", f"/api/maps/{map_id}/corp-join", token).status_code == 403


def test_who_inherits_a_corp_map_stays_a_viewer_with_an_own_invite_too() -> None:
    """Accepting an invite they made themselves as the owner for a while gives no rank for later."""
    harness = Harness()
    map_id, ceo, viewer = corp_map(harness)
    assert harness.api("POST", "/api/account/delete", ceo, json={"confirm": "DELETE"}).status_code == 200
    code = invite(harness, map_id, viewer, "viewer")
    assert harness.api("POST", f"/api/invites/{code}/accept", viewer).json()["role"] == "owner"
    harness.login(91000001, "Ceo")
    harness.service.poll_affiliations()
    assert harness.service.maps.role(map_id, account(harness, viewer)) == "viewer"


def test_a_manager_who_inherits_a_corp_map_stays_a_manager_under_the_next_ceo() -> None:
    """They joined by the switch, but the owner gave them the rank."""
    harness = Harness()
    map_id, ceo, member = corp_map(harness)
    account_id = account(harness, member)
    assert harness.api("PATCH", f"/api/maps/{map_id}/members/{account_id}", ceo, json={"role": "manager"}).status_code == 200
    harness.api("POST", "/api/account/delete", ceo, json={"confirm": "DELETE"})
    assert harness.service.maps.role(map_id, account_id) == "owner"
    harness.login(91000001, "Ceo")
    harness.service.poll_affiliations()
    assert harness.service.maps.role(map_id, account_id) == "manager"


def test_a_map_deleted_while_the_ceo_changes_gets_no_members(monkeypatch) -> None:
    """A member of a deleted map would also stop the daily clean-up."""
    harness = Harness()
    map_id, _, member = corp_map(harness)
    corps, maps = harness.service.corps, harness.service.maps
    harness.eve.corp_info[98000001] = {"name": "Hole Dwellers", "ceo_id": 91000002}
    listed = corps.corp_map_ids

    def delete_after_the_list():
        found = listed()
        if maps.map(map_id):
            maps.delete(map_id)
        return found
    monkeypatch.setattr(corps, "corp_map_ids", delete_after_the_list)
    harness.service.db.execute("UPDATE corporations SET ceo_id=91000002 WHERE corp_id=98000001")
    corps.apply_ceo(98000001)
    db = harness.service.db
    assert db.value("SELECT count(*) FROM members WHERE map_id=?", (map_id,)) == 0
    db.execute("INSERT INTO members (map_id, account_id, role, joined_at) VALUES (?,?,'owner',?)",       # from an older server
               (map_id, account(harness, member), iso(utc_now())))
    harness.service.purge_old_records(utc_now() + timedelta(days=400))
    assert db.value("SELECT count(*) FROM maps WHERE id=?", (map_id,)) == 0


def test_someone_removed_while_they_act_changes_nothing(monkeypatch) -> None:
    """The job removes the manager between the check of the role and the change: then the removal waits, and ends the invite."""
    harness = Harness()
    map_id, _, bob = setup_map(harness, role="manager")
    maps, bobs = harness.service.maps, account(harness, bob)
    require = maps.require_role

    def require_then_remove(*arguments):
        found = require(*arguments)
        if not job.ident:
            job.start()
            job.join(0.2)
        return found
    job = threading.Thread(target=lambda: maps.leave(map_id, bobs))
    monkeypatch.setattr(maps, "require_role", require_then_remove)
    maps.create_invite(map_id, bobs, "editor")
    job.join(5)
    assert maps.role(map_id, bobs) is None and maps.invites(map_id) == []


def test_other_requests_that_break_a_rule_are_logged(caplog) -> None:
    """Not only those without the right to do it."""
    harness = Harness()
    map_id, kira, _ = setup_map(harness)
    caplog.set_level("INFO", "homebound.security")
    for path, body in ((f"/api/maps/{map_id}/invites", {"role": "editor", "uses": 100_000}), ("/api/account/delete", {})):
        assert harness.api("POST", path, kira, json=body).status_code == 400
    link = Socket(harness, kira, "a" * 8)
    link.send({"t": "ping", "id": "x" * (app_module.MAX_HELLO_BYTES + 1)})
    link.until("error")
    link.close()
    events = security_events(caplog)
    assert [(event["event"], event["code"]) for event in events if event["event"] != "connected"] == [("refused", "invalid")] * 3


def test_opening_a_map_is_logged(caplog) -> None:
    """Who saw which map."""
    harness = Harness()
    map_id, _, bob = setup_map(harness)
    link = Socket(harness, bob, "b" * 8)
    caplog.set_level("INFO", "homebound.security")
    link.join(map_id)
    link.close()
    events = security_events(caplog)
    assert [(event["event"], event["account"], event.get("map")) for event in events if event["event"] != "allowed"] == [
        ("joined", account(harness, bob), map_id)]


def test_payment_details_stay_out_of_the_log(caplog) -> None:
    """They are in the database, for the owner of the server."""
    harness = Harness()
    caplog.set_level("INFO")
    harness.service.events.unmatched_donation(91000001, 123456789.0, "for my alt Secret Name")
    assert "unmatched_donation" in caplog.text
    assert "Secret Name" not in caplog.text and "123456789" not in caplog.text


def test_the_last_position_of_an_unlinked_character_goes_with_the_member() -> None:
    """The account no longer has the character when it leaves the map."""
    harness = Harness()
    map_id, _, bob = setup_map(harness)
    link = Socket(harness, bob, "b" * 8, protocol=3)
    link.join(map_id)
    link.send({"t": "presence", "map": map_id, "char_id": 91000002, "system_id": HOME.id})
    link.until("presence")
    hub, bobs = harness.service.hub, account(harness, bob)
    harness.service.db.execute("DELETE FROM characters WHERE char_id=91000002")
    assert hub.presence_entries(map_id)
    harness.service.maps.leave(map_id, bobs)
    assert hub.presence_entries(map_id) == []
    link.close()
