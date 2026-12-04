"""Single sign-on, against a mock OpenID Connect provider (synthetic; no real identity provider is used)."""
import base64
import hashlib
import json
import time
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from sqlalchemy import func, select

from property_check import db, sso
from property_check.models import AuditEntry, User, UserIdentity

from .conftest import fresh_code

ISS = "https://idp.example.test"
CLIENT_ID = "property-check-test"
SECRET_ENV = "PC_SSO_TESTIDP_CLIENT_SECRET"
CONFIG = f"""
enabled = true
[[providers]]
id = "testidp"
type = "oidc"
display_name = "Test Bank sign-in"
organisation = "Test Bank (synthetic)"
issuer = "{ISS}"
client_id = "{CLIENT_ID}"
client_secret_env = "{SECRET_ENV}"
allowed_email_domains = ["example.test"]
trust_idp_mfa = TRUST
"""


class MockIdP:
    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = json.loads(RSAAlgorithm.to_jwk(self.key.public_key()))
        self.jwk = {**jwk, "kid": "k1", "alg": "RS256", "use": "sig"}
        self.codes: dict[str, dict] = {}
        self.challenge = None
        self.token_requests = []

    def id_token(self, claims: dict, key=None, alg="RS256", headers=None) -> str:
        now = int(time.time())
        base = {"iss": ISS, "aud": CLIENT_ID, "iat": now, "exp": now + 300}
        return jwt.encode({**base, **claims}, key or self.key, algorithm=alg, headers=headers or {"kid": "k1"})

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == ISS + "/.well-known/openid-configuration":
            return httpx.Response(200, json={"issuer": ISS, "authorization_endpoint": ISS + "/authorize",
                                             "token_endpoint": ISS + "/token", "jwks_uri": ISS + "/jwks"})
        if url == ISS + "/jwks":
            return httpx.Response(200, json={"keys": [self.jwk]})
        if url == ISS + "/token":
            form = parse_qs(request.content.decode())
            self.token_requests.append(form)
            verifier = form["code_verifier"][0]
            pkce = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            if form["client_secret"][0] != "synthetic-client-secret" or pkce != self.challenge:
                return httpx.Response(400, json={"error": "invalid_grant"})
            token = self.codes.pop(form["code"][0], None)
            if token is None:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"id_token": token, "access_token": "at", "token_type": "Bearer"})
        return httpx.Response(404)


@pytest.fixture
def idp(monkeypatch, tmp_path):
    mock = MockIdP()

    def configure(trust_mfa=False):
        f = tmp_path / "sso.toml"
        f.write_text(CONFIG.replace("TRUST", "true" if trust_mfa else "false"))
        monkeypatch.setenv("PC_SSO_CONFIG", str(f))
    configure()
    mock.configure = configure
    monkeypatch.setenv(SECRET_ENV, "synthetic-client-secret")
    monkeypatch.setattr(sso, "http_client", lambda: httpx.Client(transport=httpx.MockTransport(mock.handler)))
    return mock


def _start(client, idp):
    client.cookies.clear()
    r = client.get("/api/auth/sso/testidp/start", follow_redirects=False)
    assert r.status_code == 302, r.text
    loc = urlparse(r.headers["location"])
    assert f"{loc.scheme}://{loc.netloc}{loc.path}" == ISS + "/authorize"
    q = {k: v[0] for k, v in parse_qs(loc.query).items()}
    assert q["code_challenge_method"] == "S256" and q["response_type"] == "code" and "openid" in q["scope"]
    idp.challenge = q["code_challenge"]
    return q


def _claims(email, nonce, **extra):
    return {"sub": f"sub-{email}", "email": email, "email_verified": True, "nonce": nonce, **extra}


def _callback(client, state, code="c1"):
    return client.get("/api/auth/sso/testidp/callback", params={"code": code, "state": state})


def _failures():
    with db.session() as s:
        return s.scalar(select(func.count()).select_from(AuditEntry).where(AuditEntry.action == "sso_failed"))


def test_sso_is_off_by_default(client):
    assert client.get("/api/auth/sso/providers").json() == {"providers": []}
    r = client.get("/api/auth/sso/anything/start", follow_redirects=False)
    assert r.status_code == 200 and "isn" in r.text and "location" not in r.headers


def test_provider_listed_only_with_its_secret(client, idp, monkeypatch):
    assert client.get("/api/auth/sso/providers").json()["providers"] == [{"id": "testidp", "name": "Test Bank sign-in"}]
    monkeypatch.delenv(SECRET_ENV)
    assert client.get("/api/auth/sso/providers").json()["providers"] == []


def test_full_sign_in_links_the_existing_user(client, idp, make_user):
    email = make_user("bank")
    q = _start(client, idp)
    idp.codes["c1"] = idp.id_token(_claims(email, q["nonce"]))
    r = _callback(client, q["state"])
    assert r.status_code == 200 and 'url=/"' in r.text
    me = client.get("/api/me")
    assert me.status_code == 200 and me.json()["user"]["email"] == email
    assert idp.token_requests and idp.token_requests[0]["redirect_uri"][0].endswith("/api/auth/sso/testidp/callback")
    with db.session() as s:
        uid = s.scalar(select(User.id).where(User.email == email))
        assert s.get(UserIdentity, ("testidp", f"sub-{email}")).user_id == uid
        assert s.scalar(select(AuditEntry).where(AuditEntry.action == "login_sso", AuditEntry.user_id == uid))
    # The state is single-use.
    idp.codes["c1"] = idp.id_token(_claims(email, q["nonce"]))
    client.cookies.set("pc_sso", q["state"], path="/api/auth/sso")
    before = _failures()
    _callback(client, q["state"])
    assert _failures() == before + 1


def test_state_must_match_the_browser_that_started(client, idp, make_user):
    email = make_user("bank")
    q = _start(client, idp)
    idp.codes["c1"] = idp.id_token(_claims(email, q["nonce"]))
    client.cookies.set("pc_sso", "someone-elses-state", path="/api/auth/sso")
    r = _callback(client, q["state"])
    assert 'url=/#login' in r.text
    client.cookies.delete("pc_sso", path="/api/auth/sso")
    assert client.get("/api/me").status_code == 401


@pytest.mark.parametrize("case", ["other_key", "wrong_audience", "wrong_issuer", "expired", "wrong_nonce",
                                  "hs256", "alg_none", "unverified_email", "unknown_email", "other_domain"])
def test_bad_id_tokens_and_identities_are_refused(client, idp, make_user, case):
    email = make_user("bank")
    q = _start(client, idp)
    claims = _claims(email, q["nonce"])
    if case == "other_key":
        token = idp.id_token(claims, key=rsa.generate_private_key(public_exponent=65537, key_size=2048))
    elif case == "wrong_audience":
        token = idp.id_token({**claims, "aud": "another-app"})
    elif case == "wrong_issuer":
        token = idp.id_token({**claims, "iss": "https://evil.example.test"})
    elif case == "expired":
        token = idp.id_token({**claims, "exp": int(time.time()) - 3600, "iat": int(time.time()) - 7200})
    elif case == "wrong_nonce":
        token = idp.id_token({**claims, "nonce": "replayed"})
    elif case == "hs256":
        token = jwt.encode({**claims, "iss": ISS, "aud": CLIENT_ID, "exp": int(time.time()) + 300,
                            "iat": int(time.time())}, "guessable", algorithm="HS256", headers={"kid": "k1"})
    elif case == "alg_none":
        enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
        token = enc({"alg": "none", "kid": "k1"}) + "." + enc({**claims, "iss": ISS, "aud": CLIENT_ID,
                                                             "exp": int(time.time()) + 300, "iat": int(time.time())}) + "."
    elif case == "unverified_email":
        token = idp.id_token({**claims, "email_verified": False})
    elif case == "unknown_email":
        token = idp.id_token({**claims, "sub": "new-person", "email": "nobody-here@example.test"})
    else:
        token = idp.id_token({**claims, "sub": "x", "email": email.replace("example.test", "elsewhere.test")})
    idp.codes["c1"] = token
    before = _failures()
    r = _callback(client, q["state"])
    assert r.status_code == 200 and "url=/#login" in r.text
    assert client.get("/api/me").status_code == 401
    assert _failures() == before + 1
    with db.session() as s:
        assert s.scalar(select(func.count()).select_from(User).where(User.email == "nobody-here@example.test")) == 0


@pytest.mark.parametrize("role,org", [("admin", None), ("citizen", None)])
def test_admins_and_users_outside_the_organisation_cannot_use_it(client, idp, make_user, role, org):
    email = make_user(role, org=org)
    q = _start(client, idp)
    idp.codes["c1"] = idp.id_token(_claims(email, q["nonce"]))
    assert "url=/#login" in _callback(client, q["state"]).text
    assert client.get("/api/me").status_code == 401


def test_two_factor_still_applies_unless_the_provider_asserts_it(client, idp, make_user):
    email = make_user("bank", mfa=True)
    q = _start(client, idp)
    idp.codes["c1"] = idp.id_token(_claims(email, q["nonce"], amr=["pwd", "mfa"]))
    r = _callback(client, q["state"])
    assert "url=/#mfa" in r.text and client.get("/api/me").status_code == 401
    assert client.post("/api/auth/mfa", json={"code": fresh_code(email)}).status_code == 200
    assert client.get("/api/me").json()["session"]["mfa_verified"]
    # With trust_idp_mfa the provider's multi-factor assertion is enough.
    idp.configure(trust_mfa=True)
    q = _start(client, idp)
    idp.codes["c1"] = idp.id_token(_claims(email, q["nonce"], amr=["pwd", "mfa"]))
    assert 'url=/"' in _callback(client, q["state"]).text
    me = client.get("/api/me").json()
    assert me["session"]["mfa_verified"]


def test_configuration_is_strict():
    base = {"id": "x-idp", "type": "oidc", "organisation": "Org", "issuer": "https://i.example",
            "client_id": "c", "client_secret_env": "PC_SSO_X", "allowed_email_domains": ["example"]}
    assert sso.parse({"enabled": True, "providers": [base]}).providers["x-idp"].issuer == "https://i.example"
    for bad in ({**base, "client_secret": "inline"}, {**base, "issuer": "http://i.example"},
                {**base, "client_secret_env": "DB_PASSWORD"}, {**base, "allowed_email_domains": []},
                {**base, "id": "Bad Id"}, {**base, "unexpected": 1}, {**base, "type": "kerberos"}):
        with pytest.raises(ValueError):
            sso.parse({"enabled": True, "providers": [bad]})
    saml = sso.parse({"enabled": True, "providers": [{"id": "gov-saml", "type": "saml", "organisation": "Org",
                                                      "allowed_email_domains": ["gov.example"]}]})
    assert saml.providers["gov-saml"].unavailable and sso.usable(saml) == []
