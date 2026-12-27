"""Who may do what: every API route and socket message, as every kind of user (OWASP API1, API3 and API5).

The table below is the rule. A route that is missing from it fails ``test_every_route_is_in_the_table``, so a new one
can't be added without saying who may use it.
"""
import pytest
from starlette.routing import Route

from conftest import HOME
from homebound_server.esi import SsoCharacter
from server_helpers import Harness, Socket, account, system_op

USERS = ("owner", "manager", "editor", "viewer", "removed", "stranger", "suspended", "nobody")
MEMBERS, MANAGERS = {"owner", "manager", "editor", "viewer"}, {"owner", "manager"}
SIGNED_IN = MEMBERS | {"removed", "stranger"}
PUBLIC = set(USERS)
CHARACTERS = {name: 91000100 + number for number, name in enumerate(USERS[:-1])}

# (method, route) -> who may use it, and the body. "{map}" is the map of the owner, "{target}" an editor on it.
TABLE: dict[tuple[str, str], tuple[set[str], dict | None]] = {
    ("POST", "/api/logout"): (SIGNED_IN, {}),
    ("GET", "/api/sessions"): (SIGNED_IN, None),
    ("DELETE", "/api/sessions/{session}"): (SIGNED_IN, None),
    ("GET", "/api/account"): (SIGNED_IN, None),
    ("POST", "/api/account/delete"): (SIGNED_IN, {"confirm": "DELETE"}),
    ("GET", "/api/account/export"): (SIGNED_IN, None),
    ("POST", "/api/account/characters"): (SIGNED_IN, {}),
    ("DELETE", "/api/account/characters/{char_id:int}"): (set(), None),           # nobody but its own account
    ("POST", "/api/maps"): (SIGNED_IN, {"name": "Second", "client_id": "aaaaaaaa"}),   # paid by the owner, a trial for the rest
    ("GET", "/api/maps/{map_id}"): (MEMBERS, None),
    ("POST", "/api/maps/{map_id}/delete"): ({"owner"}, {}),
    ("POST", "/api/maps/{map_id}/invites"): (MANAGERS, {"role": "viewer"}),
    ("DELETE", "/api/maps/{map_id}/invites/{code}"): (MANAGERS, None),
    ("PATCH", "/api/maps/{map_id}/members/{account:int}"): (MANAGERS, {"role": "viewer"}),
    ("DELETE", "/api/maps/{map_id}/members/{account:int}"): (MANAGERS, None),
    ("POST", "/api/maps/{map_id}/access"): (MANAGERS, {"kind": "char", "value": "91000101"}),
    ("DELETE", "/api/maps/{map_id}/access/{kind}/{subject:int}"): (MANAGERS, None),
    ("GET", "/api/billing/quote"): (SIGNED_IN, None),
}
# No session and no map to protect, or its own rules, tested where they are named.
ELSEWHERE = {"/login", "/dev/sso", "/sso/callback", "/admin/link-wallet", "/api/login/exchange",   # test_server.py
             "/api/sessions/current/defer",                                                       # test_server.py
             "/api/maps/{map_id}/corp", "/api/maps/{map_id}/corp-join",                           # test_who_may_use_a_corp_map
             "/api/invites/{code}/accept",                                                        # test_server.py
             "/api/health", "/api/static-data/wormhole-data.json"}                                # public


class World:
    """A map with one account of every kind."""

    def __init__(self) -> None:
        """Sign everyone in and give them their place."""
        self.harness = harness = Harness()
        self.tokens = {name: self.sign_in(char_id, name.title()) for name, char_id in CHARACTERS.items()}
        self.tokens["nobody"] = "not-a-token"
        self.accounts = {name: account(harness, self.tokens[name])
                         for name in CHARACTERS}
        harness.credit(self.tokens["owner"], 1e10)
        self.map_id = harness.make_map(self.tokens["owner"], [system_op(HOME.id, 1, "aaaaaaaa", notes="secret")])
        for name in ("manager", "editor", "viewer", "removed", "suspended"):
            self.add(name, "editor" if name in ("removed", "suspended") else name)
        self.target = self.sign_in(91000900, "Target")
        self.accounts["target"] = account(harness, self.target)
        self.tokens["target"] = self.target
        self.add("target", "editor")
        self.invite = self.new_invite("viewer")
        path = f"/api/maps/{self.map_id}/members/{self.accounts['removed']}"
        assert harness.api("DELETE", path, self.tokens["owner"]).status_code == 200
        harness.service.db.execute("UPDATE accounts SET suspended_at='2026-01-01T00:00:00+00:00' WHERE id=?",
                                   (self.accounts["suspended"],))

    def sign_in(self, char_id: int, name: str) -> str:
        """Return a session for a new account, without the browser round trip (it is limited per address)."""
        auth = self.harness.service.auth
        return auth.create_session(auth.attach_character(SsoCharacter(char_id, name, f"owner-{char_id}"), None, None), "test")

    def new_invite(self, role: str) -> str:
        """Return a new invite code of the owner's."""
        return self.harness.api("POST", f"/api/maps/{self.map_id}/invites", self.tokens["owner"],
                                json={"role": role}).json()["code"]

    def add(self, name: str, role: str) -> None:
        """Put someone on the map."""
        response = self.harness.api("POST", f"/api/invites/{self.new_invite(role)}/accept", self.tokens[name])
        assert response.json()["role"] == role

    def path(self, route: str) -> str:
        """Fill in a route: the owner's map, its invite, and things that belong to the target."""
        session = self.harness.service.auth.session(self.target)["token_hash"][:16]
        for part, value in (("{map_id}", self.map_id), ("{session}", session), ("{char_id:int}", 91000900),
                            ("{account:int}", self.accounts["target"]), ("{code}", self.invite), ("{kind}", "char"),
                            ("{subject:int}", 1)):
            route = route.replace(part, str(value))
        return route


def test_every_route_is_in_the_table() -> None:
    """A new route needs a rule."""
    routes = [route for route in Harness().client.app.routes if isinstance(route, Route)]
    assert {route.path for route in routes} == {path for _, path in TABLE} | ELSEWHERE
    listed = {(method, route.path) for route in routes for method in route.methods - {"HEAD"} if route.path not in ELSEWHERE}
    assert listed == set(TABLE)


@pytest.mark.parametrize(("method", "route"), TABLE, ids=[f"{method} {route}" for method, route in TABLE])
def test_only_those_who_may(method, route) -> None:
    """Everyone the table doesn't name is refused, with a code that fits, and changes nothing."""
    allowed, body = TABLE[method, route]
    for name in USERS:
        world = World()
        before = world.harness.service.db.all("SELECT account_id, role FROM members ORDER BY account_id")
        response = world.harness.api(method, world.path(route), world.tokens[name], **({"json": body} if body is not None else {}))
        if name in allowed:
            assert response.status_code == 200, (name, response.text)
            continue
        assert response.status_code in ((401,) if name in ("suspended", "nobody") else (400, 403)), (name, response.text)
        assert "secret" not in response.text and world.invite not in response.text
        assert world.harness.service.db.all("SELECT account_id, role FROM members ORDER BY account_id") == before
        assert world.harness.service.maps.map(world.map_id) is not None


def corp_world(switch: bool) -> World:
    """Make the map a corp map: the owner is the CEO, the stranger and the removed member are in the corp."""
    world = World()
    service = world.harness.service
    service.corps.remember_corp(98000001, {"name": "Hole Dwellers", "ceo_id": CHARACTERS["owner"]})
    service.billing.credit(service.maps.payer_for_corp(98000001), 1e10)
    for name in ("owner", "stranger", "removed"):
        service.db.execute("UPDATE characters SET corp_id=98000001 WHERE char_id=?", (CHARACTERS[name],))
    service.db.execute("UPDATE maps SET corp_join=?, payer_id=? WHERE id=?",
                       (int(switch), service.maps.payer_for_corp(98000001), world.map_id))
    return world


@pytest.mark.parametrize(("route", "switch", "allowed"), [
    ("corp", False, MANAGERS), ("corp-join", True, {"owner", "stranger", "removed"}), ("corp-join", False, set())])
def test_who_may_use_a_corp_map(route, switch, allowed) -> None:
    """Managers turn joining on; then the corp's characters may join, and nobody else."""
    for name in USERS:
        world = corp_world(switch)
        service = world.harness.service
        before = service.db.all("SELECT account_id, role FROM members ORDER BY account_id")
        response = world.harness.api("POST", f"/api/maps/{world.map_id}/{route}", world.tokens[name], json={"corp_join": True})
        assert (response.status_code == 200) == (name in allowed), (name, response.text)
        if name not in allowed:
            assert response.status_code in ((401,) if name in ("suspended", "nobody") else (400, 403)), (name, response.text)
            assert service.db.all("SELECT account_id, role FROM members ORDER BY account_id") == before
            assert bool(service.db.value("SELECT corp_join FROM maps WHERE id=?", (world.map_id,))) == switch


def test_other_peoples_things_stay_theirs() -> None:
    """Signing out a device or unlinking a character by an ID that is somebody else's does nothing."""
    world = World()
    harness, owner = world.harness, world.tokens["owner"]
    assert harness.api("DELETE", world.path("/api/sessions/{session}"), owner).json() == {"revoked": 0}
    assert harness.api("DELETE", world.path("/api/account/characters/{char_id:int}"), owner).status_code == 400
    assert account(harness, world.target) == world.accounts["target"]
    export = harness.api("GET", "/api/account/export", world.tokens["stranger"]).text
    assert "secret" not in export and world.map_id not in export


@pytest.mark.parametrize("name", USERS)
def test_the_socket_follows_the_same_rules(name) -> None:
    """Only members see a map, only those who may edit change it, and presence needs one's own character."""
    world = World()
    socket = Socket(world.harness, world.tokens[name], "c" * 8, protocol=3)
    if name in ("suspended", "nobody"):
        assert socket.welcome == {"t": "error", "re": 1, "code": "unauthorized"}
        socket.close()
        return
    joined = socket.join(world.map_id)
    assert joined["t"] == ("snapshot" if name in MEMBERS else "error")
    assert ("secret" in str(joined)) is (name in MEMBERS)
    answer = socket.push(world.map_id, [system_op(HOME.id, 1000, "c" * 8, full=False, custom_name=None, pinned=0, notes="changed")])
    can_edit = name in MEMBERS - {"viewer"}
    assert (answer["t"], answer.get("code")) == (("ack", None) if can_edit else (
        "reject", "read_only" if name == "viewer" else "not_member"))
    notes = world.harness.service.hub.state(world.map_id).get("system", HOME.id).fields["notes"]
    assert notes == ("changed" if can_edit else "secret")
    socket.send({"t": "presence", "map": world.map_id, "char_id": 91000900, "system_id": HOME.id})
    socket.send({"t": "ping", "id": 99})
    socket.until("pong")
    assert world.harness.service.hub.presence_entries(world.map_id) == []
    socket.close()
