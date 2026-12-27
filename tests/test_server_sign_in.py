"""Signing in: whose login it is, what EVE's token proves, and sessions that ended."""
import base64
import json

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.padding import PKCS1v15
from cryptography.hazmat.primitives.hashes import SHA256

from conftest import HOME
from homebound.sync.protocol import proof_state
from homebound_server import app as app_module
from homebound_server.auth import AuthError
from homebound_server.esi import SsoCharacter, verified_claims
from server_helpers import Harness, Socket, account, security_events, setup_map, system_op


def test_a_push_on_a_session_that_ended_is_not_applied() -> None:
    """The socket closes at the push, not at the next check 30 s later, and the edit isn't rejected (the app keeps it)."""
    harness = Harness()
    map_id, _, bob = setup_map(harness)
    socket = Socket(harness, bob, "b" * 8, protocol=3)
    socket.join(map_id)
    harness.service.db.execute("UPDATE accounts SET suspended_at='2026-01-01T00:00:00+00:00' WHERE id=?",
                               (account(harness, bob),))
    socket.send({"t": "push", "id": 5, "map": map_id, "batch_id": "late", "ops": [
        system_op(HOME.id, 5000, "b" * 8, full=False, custom_name=None, pinned=0, notes="late")]})
    assert socket.ws.receive_json() == {"t": "bye", "reason": "session_revoked"}
    assert harness.service.db.value("SELECT count(*) FROM seen_batches WHERE batch_id='late'") == 0


def test_linking_an_alt_does_not_end_a_due_login() -> None:
    """The new session after linking has the same re-login due, and the same deferral, as the one before."""
    harness = Harness()
    kira = harness.login(91000001, "Kira")
    auth, db = harness.service.auth, harness.service.db
    db.execute("UPDATE sessions SET relogin_due=1")
    auth.defer(kira)
    pending = auth.start_login(None, "app", auth.create_link_code(account(harness, kira)))
    code = auth.finish_login(pending, SsoCharacter(91000050, "Alt", "owner-alt"), None)[2]
    answer = harness.api("POST", "/api/login/exchange", kira, json={"code": code, "state": "app", "device": "pc"})
    new = answer.json()["token"]
    assert harness.api("GET", "/api/account", new).status_code == 200                  # still put off
    db.execute("UPDATE sessions SET deferred_at='2026-01-01T00:00:00+00:00'")
    assert harness.api("GET", "/api/account", new).json()["error"] == "relogin_due"


def test_a_code_without_the_apps_secret_is_worth_nothing() -> None:
    """The state in the link is only a hash; older apps, whose state isn't one, sign in as before."""
    auth = Harness().service.auth
    kira = SsoCharacter(91000001, "Kira", "owner")

    def code_for(state: str) -> str:
        return auth.finish_login(auth.start_login(None, state), kira, None)[2]
    state = proof_state("secret")
    for wrong in (None, "", "other"):
        with pytest.raises(AuthError):
            auth.exchange_code(code_for(state), state, "pc", verifier=wrong)
    assert auth.exchange_code(code_for(state), state, "pc", verifier="secret")
    assert auth.exchange_code(code_for("older-app"), "older-app", "pc")


def test_a_state_is_worth_one_question_to_eve(monkeypatch) -> None:
    """A code that EVE refuses can't be sent again and again with our application's secret."""
    service = Harness().service
    asked: list[str] = []
    monkeypatch.setattr(service.eve, "login", lambda code: asked.append(code) or 1 / 0)
    state = service.auth.start_login(None, "app")
    with pytest.raises(ZeroDivisionError):
        service.finish_sso(state, "bad")
    with pytest.raises(AuthError):
        service.finish_sso(state, "bad")
    assert asked == ["bad"]


def test_links_are_not_used_up_by_a_preview() -> None:
    """HEAD does nothing on the login pages, and no redirect trusts the Host header."""
    client = Harness().client
    for path in ("/login", "/sso/callback", "/admin/link-wallet"):
        assert client.head(path).status_code == 405
    assert client.get("/login/", headers={"host": "evil.example"}, follow_redirects=False).status_code == 404


KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


CLAIMS = {"iss": "https://login.eveonline.com", "aud": ["our-app", "EVE Online"], "exp": 2000, "sub": "CHARACTER:EVE:91000001",
          "name": "Kira", "owner": "hash"}


def part(data: bytes) -> str:
    """Return base64 as a JWT has it."""
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def signed(claims: dict, key=KEY, **header) -> str:
    """Return a token."""
    text = part(json.dumps({"alg": "RS256", "kid": "k1"} | header).encode()) + "." + part(json.dumps(claims).encode())
    return text + "." + part(key.sign(text.encode(), PKCS1v15(), SHA256()))


def test_only_eves_own_token_for_this_server_signs_in() -> None:
    """The signature, the algorithm, the issuer, the audience, the time and the subject all have to be right."""
    numbers = KEY.public_key().public_numbers()
    keys = [{"kty": "EC", "kid": "other"}, {"kty": "RSA", "kid": "k1", "e": part(numbers.e.to_bytes(3)), "n": part(numbers.n.to_bytes(256))}]
    assert verified_claims(signed(CLAIMS), keys, "our-app", 1000)["name"] == "Kira"
    assert verified_claims(signed(CLAIMS | {"iss": "login.eveonline.com"}), keys, "our-app", 1000)
    stranger = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    short = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    weak = short.public_key().public_numbers()
    with pytest.raises(ValueError, match="too short"):
        verified_claims(signed(CLAIMS, short), [keys[1] | {"n": part(weak.n.to_bytes(128))}], "our-app", 1000)
    head, _, signature = signed(CLAIMS).split(".")
    changed = ".".join((head, part(json.dumps(CLAIMS | {"sub": "CHARACTER:EVE:1"}).encode()), signature))
    wrong = [signed(CLAIMS, stranger), changed, signed(CLAIMS, alg="none"), signed(CLAIMS, alg="HS256"), signed(CLAIMS, kid="k2"),
             signed(CLAIMS | {"iss": "https://evil.example"}), signed(CLAIMS | {"aud": ["other-app", "EVE Online"]}),
             signed(CLAIMS | {"aud": "our-app"}), signed(CLAIMS | {"exp": 900}), signed(CLAIMS | {"sub": "CORPORATION:EVE:1"})]
    for token in wrong:
        with pytest.raises(ValueError):
            verified_claims(token, keys, "our-app", 1000)


def test_security_events_name_the_account_but_no_secret(caplog) -> None:
    """Sign-ins, refusals and sign-outs are logged as JSON; invite codes and tokens are not."""
    caplog.set_level("INFO", "homebound.security")
    harness = Harness()
    map_id, kira, bob = setup_map(harness)
    harness.api("POST", "/api/invites/INV-SECRET/accept", "wrong-token")
    harness.api("DELETE", f"/api/maps/{map_id}/members/1", bob)
    harness.api("POST", "/api/logout", bob, json={})
    lines = security_events(caplog)
    allowed = [line for line in lines if line["event"] == "allowed"]
    assert {(line["account"], line["method"], line["path"]) for line in allowed} >= {
        (1, "POST", "/api/maps"), (1, "POST", f"/api/maps/{map_id}/invites"), (2, "POST", "/api/invites/…/accept")}
    lines = [line for line in lines if line not in allowed]
    assert [line["event"] for line in lines] == [
        "signed_in_at_eve", "signed_in", "signed_in_at_eve", "signed_in", "refused", "refused", "signed_out"]
    assert [line["account"] for line in lines] == [None, 1, None, 2, None, 2, 2]
    assert lines[5]["code"] == "forbidden"
    assert "INV-" not in caplog.text and kira not in caplog.text and "wrong-token" not in caplog.text


def test_a_request_that_was_still_arriving_at_the_sign_out_does_nothing(monkeypatch) -> None:
    """The body can take seconds; the session is checked again when it is there."""
    harness = Harness()
    map_id, kira, _ = setup_map(harness)
    read = app_module.read_body

    async def slowly(request, *arguments):
        body = await read(request, *arguments)
        harness.service.auth.revoke(1)
        return body
    before = len(harness.service.maps.invites(map_id))
    monkeypatch.setattr(app_module, "read_body", slowly)
    assert harness.api("POST", f"/api/maps/{map_id}/invites", kira, json={"role": "manager"}).status_code == 401
    assert len(harness.service.maps.invites(map_id)) == before


def test_putting_a_login_off_is_logged_with_the_account(caplog) -> None:
    """Also when it is refused the second time."""
    harness = Harness()
    kira = harness.login(91000001, "Kira")
    harness.service.db.execute("UPDATE sessions SET relogin_due=1")
    caplog.set_level("INFO", "homebound.security")
    for _ in range(2):
        harness.api("POST", "/api/sessions/current/defer", kira)
    assert [(event["event"], event["account"]) for event in security_events(caplog)] == [("login_deferred", 1), ("refused", 1)]


def test_ended_sessions_are_deleted_after_a_month() -> None:
    """With them goes the name of the computer; sessions that work stay."""
    harness = Harness()
    kira, old = harness.login(91000001, "Kira"), harness.login(91000001, "Kira")
    harness.api("POST", "/api/logout", old, json={})
    assert harness.service.purge_old_records()["sessions"] == 0
    harness.service.db.execute("UPDATE sessions SET revoked_at='2026-01-01T00:00:00+00:00' WHERE revoked_at IS NOT NULL")
    assert harness.service.purge_old_records()["sessions"] == 1
    assert harness.api("GET", "/api/account", kira).status_code == 200


def test_refusals_on_sockets_and_devices_signed_out_are_logged(caplog) -> None:
    """A refusal once a minute for the same thing, so nobody can fill the log."""
    caplog.set_level("INFO", "homebound.security")
    harness = Harness()
    map_id, kira, bob = setup_map(harness, role="viewer")
    caplog.clear()
    link = Socket(harness, bob, "b" * 8, protocol=3)
    for number in range(3):
        link.push(map_id, [system_op(HOME.id, number + 1, "b" * 8)])
    link.close()
    harness.api("DELETE", "/api/sessions/0000000000000000", kira)
    harness.client.get("/sso/callback?state=made-up&code=x")
    lines = security_events(caplog)
    assert [(line["event"], line["account"], line.get("code")) for line in lines] == [
        ("connected", 2, None), ("refused", 2, "read_only"), ("device_signed_out", 1, None), ("allowed", 1, None), ("sign_in_refused", None, "invalid")]


def test_guessed_link_codes_and_broken_edits_are_logged(caplog) -> None:
    """They are attempts to get past a check."""
    caplog.set_level("INFO", "homebound.security")
    harness = Harness()
    map_id, kira, _ = setup_map(harness)
    caplog.clear()
    assert harness.client.get("/login?state=s&link=GUESSED").status_code == 400
    long_port = harness.client.get("/login?state=s&port=" + "9" * 5000)
    assert long_port.status_code == 400 and "bad port" in long_port.text
    link = Socket(harness, kira, "a" * 8, protocol=3)
    link.push(map_id, [{"e": "nonsense"}])
    link.close()
    lines = security_events(caplog)
    assert [(line["event"], line["code"]) for line in lines if line["event"] != "connected"] == [
        ("sign_in_refused", "unauthorized"), ("sign_in_refused", "invalid"), ("refused", "invalid")]
    assert "GUESSED" not in caplog.text
