"""
Access rules for the chat API. Run with: python -m pytest tests

The database is the in-memory dev store, Auth0 is a local signing key, and the
model/vector-store modules are stubbed, so nothing external is contacted.
"""
import hashlib
import json
import os
import sys
import time
import types
from pathlib import Path
from unittest.mock import MagicMock

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

ROOT = Path(__file__).resolve().parent.parent
DOMAIN = "auth.test"
AUDIENCE = "https://api.test"

os.environ.update(
    ENVIRONMENT="development",
    AUTH_OPTIONAL="1",
    GOOGLE_GEMINI_API_KEY="test",
    MONGODB_URI="mongodb://127.0.0.1:1",
    AUTH0_DOMAIN=DOMAIN,
    AUTH0_AUDIENCE=AUDIENCE,
)
os.chdir(ROOT)  # main.py mounts ./static
sys.path.insert(0, str(ROOT))
for name, attr in (
    ("vector_store", "VectorStore"),
    ("rag_system", "RAGSystem"),
    ("web_search", "WebSearchService"),
):
    stub = types.ModuleType(name)
    setattr(stub, attr, MagicMock())
    sys.modules[name] = stub

import database  # noqa: E402

database.MongoClient = MagicMock(side_effect=lambda *a, **k: MagicMock())
database.Database.init_db = lambda self: None

import risk  # noqa: E402

risk.gemini_complete = MagicMock()

import auth0_utils  # noqa: E402
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)

ALICE = "google-oauth2|alice"
MALLORY = "google-oauth2|mallory"


def jwk(key, kid):
    return {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())), "kid": kid, "use": "sig"}


def bearer(sub, key=KEY, kid="k1", **claims):
    payload = {
        "sub": sub,
        "iss": f"https://{DOMAIN}/",
        "aud": AUDIENCE,
        "exp": time.time() + 600,
        **claims,
    }
    token = jwt.encode(payload, key, algorithm="RS256", headers={"kid": kid})
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def auth0(monkeypatch):
    """Fake Auth0: `profiles` maps a sub to its /userinfo answer."""
    state = types.SimpleNamespace(profiles={}, keys=[jwk(KEY, "k1")], jwks_calls=0, down=False)

    def fake_get(url, headers=None, timeout=None):
        response = MagicMock(status_code=200)
        if url.endswith("/jwks.json"):
            state.jwks_calls += 1
            response.json.return_value = {"keys": list(state.keys)}
        else:
            assert url == f"https://{DOMAIN}/userinfo"
            if state.down:
                raise auth0_utils.requests.ConnectionError()
            token = headers["Authorization"][7:]
            sub = jwt.decode(token, options={"verify_signature": False})["sub"]
            response.json.return_value = {"sub": sub, **state.profiles[sub]}
        return response

    monkeypatch.setattr(auth0_utils.requests, "get", fake_get)
    monkeypatch.setattr(auth0_utils, "_last_jwks_refresh", 0.0)
    auth0_utils.get_jwks.cache_clear()
    yield state
    auth0_utils.get_jwks.cache_clear()


@pytest.fixture
def client(auth0, monkeypatch, tmp_path):
    store = str(tmp_path / "db.json")
    main.db.users = database._InMemoryCollection("users", store)
    main.db.conversations = database._InMemoryCollection("chats", store)
    main.risk_sessions.clear()
    monkeypatch.setattr(main, "risk_extractor", None)
    main.rag_system.generate_response = lambda **k: {"response": "hello"}
    main.rag_system.generate_response_stream = lambda **k: iter(["hello"])
    main.rag_system.detect_sensitive_content = lambda m: (False, None)

    auth0.profiles[ALICE] = {"email": "alice@example.com", "email_verified": True}
    auth0.profiles[MALLORY] = {"email": "mallory@example.com", "email_verified": True}
    c = TestClient(main.app)
    register(c, ALICE, "alice@example.com")
    register(c, MALLORY, "mallory@example.com")
    main.db.store_conversation(ALICE, "default", [{"role": "user", "content": "private"}])
    return c


def register(c, sub, email, **kw):
    return c.post(
        "/api/auth/callback",
        json={"sub": sub, "name": "Name", "email": email},
        headers=kw.pop("headers", bearer(sub)),
    )


PRIVATE_ROUTES = [
    ("GET", "/api/user/{id}"),
    ("GET", "/api/conversation/{id}"),
    ("GET", "/api/conversation/{id}/default"),
    ("DELETE", "/api/conversation/{id}/default"),
    ("GET", "/api/risk/{id}"),
    ("POST", "/api/risk/{id}/reset"),
]
CHAT_ROUTES = ["/api/chat", "/api/chat/stream"]


@pytest.mark.parametrize("method,path", PRIVATE_ROUTES)
def test_private_routes_only_serve_their_owner(client, method, path):
    url = path.format(id=ALICE)
    assert client.request(method, url).status_code == 401
    assert client.request(method, url, headers=bearer(ALICE, OTHER_KEY)).status_code == 401
    assert client.request(method, url, headers=bearer(ALICE, exp=1)).status_code == 401
    assert client.request(method, url, headers=bearer(ALICE, aud="x")).status_code == 401
    assert client.request(method, url, headers=bearer(MALLORY)).status_code == 403
    assert main.db.get_conversation(ALICE, "default")[0]["content"] == "private"
    assert client.request(method, url, headers=bearer(ALICE)).status_code == 200


def test_every_route_taking_a_user_id_is_covered():
    """A new /{user_id} route must be added to PRIVATE_ROUTES, and so be protected."""
    found = {
        (m, r.path.replace("{user_id}", "{id}").replace("{conversation_id}", "default"))
        for r in main.app.routes
        if "{user_id}" in r.path
        for m in r.methods
    }
    assert found == set(PRIVATE_ROUTES)


@pytest.mark.parametrize("path", CHAT_ROUTES)
def test_chat_uses_the_token_not_the_body(client, path):
    body = {"user_id": ALICE, "message": "hi"}
    assert client.post(path, json=body).status_code == 401
    assert client.post(path, json=body, headers=bearer(ALICE, OTHER_KEY)).status_code == 401
    assert client.post(path, json=body, headers=bearer("google-oauth2|new")).status_code == 404

    assert client.post(path, json=body, headers=bearer(MALLORY)).status_code == 200
    assert len(main.db.get_conversation(ALICE, "")) == 1
    assert len(main.db.get_conversation(MALLORY, "")) == 2

    assert client.post(path, json=body, headers=bearer(ALICE)).status_code == 200
    assert len(main.db.get_conversation(ALICE, "")) == 3


@pytest.mark.parametrize("path", CHAT_ROUTES)
def test_guests_can_chat_without_a_token(client, path):
    guest = client.post("/api/user/anonymous").json()["user_id"]
    assert main.is_guest_id(guest) and len(guest) == len("anonymous_") + 32
    assert client.post(path, json={"user_id": guest, "message": "hi"}).status_code == 200
    assert len(client.get(f"/api/conversation/{guest}").json()["conversation"]) == 2
    assert client.get(f"/api/risk/{guest}").status_code == 200
    unknown = "anonymous_" + "0" * 32
    assert client.get(f"/api/risk/{unknown}").status_code == 404


def test_guest_ids_issued_before_this_change_still_work():
    assert main.is_guest_id("anonymous_0123456789ab")
    for other in (ALICE, "legacy:a@b.co", "anonymous_", "anonymous_x|y", "", None):
        assert not main.is_guest_id(other)


def test_profile_requires_a_valid_token(client):
    assert register(client, ALICE, "a@example.com", headers={}).status_code == 401
    assert register(client, ALICE, "a@example.com", headers=bearer(ALICE, OTHER_KEY)).status_code == 401
    assert client.get("/api/auth/callback").status_code == 405


def test_identity_comes_from_auth0_not_the_body(client, auth0):
    new = "google-oauth2|new"
    auth0.profiles[new] = {"email": "new@example.com", "email_verified": True}
    response = client.post(
        "/api/auth/callback",
        json={"sub": ALICE, "name": "New", "email": "alice@example.com"},
        headers=bearer(new),
    )
    assert response.json() == {"user_id": new, "name": "New", "email": "new@example.com"}
    assert main.db.get_user(ALICE)["email"] == "alice@example.com"

    # Updating an existing profile can't move it to another email either
    assert register(client, MALLORY, "alice@example.com").json()["email"] == "mallory@example.com"
    assert main.db.get_user(ALICE)


@pytest.mark.parametrize("flag", [{"email_verified": False}, {}])
def test_unverified_email_cannot_claim_a_profile(client, auth0, flag):
    new = "auth0|new"
    auth0.profiles[new] = {"email": "ALICE@example.com", **flag}
    assert register(client, new, "alice@example.com").status_code == 409
    assert main.db.get_user(ALICE) and not main.db.get_user(new)


def test_verified_email_relinks_the_owners_profile(client, auth0):
    new = "auth0|alice2"
    auth0.profiles[new] = {"email": "alice@example.com", "email_verified": True}
    assert register(client, new, "alice@example.com").status_code == 200
    assert main.db.get_user(new) and not main.db.get_user(ALICE)


def test_new_profile_waits_for_auth0(client, auth0):
    auth0.down = True
    assert register(client, "auth0|new", "x@example.com").status_code == 503
    assert register(client, ALICE, "alice@example.com").status_code == 200


def test_signing_key_rotation(client, auth0):
    assert client.get("/api/user/me", headers=bearer(ALICE)).status_code == 200
    auth0.keys = [jwk(OTHER_KEY, "k2")]
    assert client.get("/api/user/me", headers=bearer(ALICE, OTHER_KEY, "k2")).status_code == 200
    calls = auth0.jwks_calls
    for _ in range(5):
        assert client.get("/api/user/me", headers=bearer(ALICE, OTHER_KEY, "nope")).status_code == 401
    assert auth0.jwks_calls == calls


def test_chat_page_versions_its_script_by_content(client):
    digest = hashlib.sha256((ROOT / "static" / "script.js").read_bytes()).hexdigest()[:12]
    assert f"/static/script.js?v={digest}" in client.get("/").text
