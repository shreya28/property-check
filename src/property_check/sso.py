"""
Organisation single sign-on (SSO). Disabled until an identity provider is configured in
config/sso.toml (or PC_SSO_CONFIG). No organisation credentials or endpoints ship with this code.

Supported provider types
- oidc:   OpenID Connect authorisation-code flow with PKCE (S256), state and nonce. The ID token's
          signature is checked against the provider's published keys (JWKS), and its issuer,
          audience, expiry and nonce are checked. Discovery: <issuer>/.well-known/openid-configuration.
- oauth2: plain OAuth 2.0 authorisation-code flow with PKCE, identity read from a userinfo endpoint,
          for providers without OpenID Connect.
- saml:   recognised in configuration but refused at start-up. SAML responses must be verified with
          a vetted XML-signature library (for example python3-saml with xmlsec); hand-written XML
          signature checks are a classic source of authentication bypasses. Add an adapter
          implementing Provider.finish() with such a library before enabling one.

Safety rules
- Users are never created by SSO. An identity is linked only to an existing, active user who
  already belongs to the provider's organisation and whose email domain the provider is allowed
  to vouch for. Administrator accounts can't sign in through SSO (password + two-factor only).
- The email must be verified by the provider (email_verified claim) unless the provider config
  explicitly says the provider only issues verified emails.
- Two-factor: roles that need it must still pass it, unless trust_idp_mfa is set and the provider
  asserts multi-factor in the `amr` claim.
- Client secrets are never in the file: client_secret_env names a secret read through secretstore.
"""
import base64
import hashlib
import os
import re
import secrets
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import secretstore
from .models import LoginChallenge, Organisation, User, UserIdentity

DEFAULT_FILE = "config/sso.toml"
TYPES = ("oidc", "oauth2", "saml")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")
ALLOWED_ALGS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384")
CHALLENGE_MINUTES = 10
MFA_AMR = {"mfa", "otp", "hwk", "swk", "fido", "sc"}
_KEYS = {"id", "type", "display_name", "organisation", "issuer", "client_id", "client_secret_env",
         "allowed_email_domains", "scopes", "trust_idp_mfa", "email_verified_by_provider",
         "authorization_endpoint", "token_endpoint", "userinfo_endpoint", "email_field", "subject_field",
         "idp_entity_id", "idp_sso_url", "idp_certificate_file", "sp_entity_id", "enabled"}


class SSOError(Exception):
    """Shown to the user generically; `reason` goes to the security log."""
    def __init__(self, reason: str, message: str = "Single sign-on didn't work. Try again or use your password."):
        super().__init__(reason)
        self.reason, self.message = reason, message


@dataclass
class Provider:
    id: str
    type: str
    display_name: str
    organisation: str
    client_id: str = ""
    client_secret_env: str = ""
    issuer: str = ""
    allowed_email_domains: list[str] = field(default_factory=list)
    scopes: list[str] = field(default_factory=lambda: ["openid", "email", "profile"])
    trust_idp_mfa: bool = False
    email_verified_by_provider: bool = False
    authorization_endpoint: str = ""
    token_endpoint: str = ""
    userinfo_endpoint: str = ""
    email_field: str = "email"
    subject_field: str = "sub"
    enabled: bool = True
    unavailable: str = ""          # why a configured provider can't be used (e.g. SAML adapter missing)

    def public(self) -> dict:
        return {"id": self.id, "name": self.display_name}


@dataclass
class SSOConfig:
    enabled: bool = False
    providers: dict[str, Provider] = field(default_factory=dict)


def _https(url: str, what: str, pid: str) -> str:
    p = urlparse(url)
    if p.scheme != "https" or not p.netloc:
        raise ValueError(f"sso provider {pid}: {what} must be an https URL")
    return url.rstrip("/") if what == "issuer" else url


def parse(data: dict) -> SSOConfig:
    unknown = set(data) - {"enabled", "providers"}
    if unknown:
        raise ValueError(f"unknown keys in sso config: {', '.join(sorted(unknown))}")
    cfg = SSOConfig(enabled=bool(data.get("enabled", False)))
    for raw in data.get("providers", []) or []:
        bad = set(raw) - _KEYS
        if bad:
            raise ValueError(f"unknown keys in sso provider: {', '.join(sorted(bad))}")
        pid = str(raw.get("id", ""))
        if not ID_RE.match(pid):
            raise ValueError(f"sso provider id {pid!r} must be lower-case letters, digits and hyphens")
        if pid in cfg.providers:
            raise ValueError(f"duplicate sso provider id {pid}")
        ptype = raw.get("type", "")
        if ptype not in TYPES:
            raise ValueError(f"sso provider {pid}: type must be one of {', '.join(TYPES)}")
        for k in ("client_secret", "password", "private_key"):
            if k in raw:
                raise ValueError(f"sso provider {pid}: put secrets in a secrets manager, not the file")
        p = Provider(id=pid, type=ptype, display_name=str(raw.get("display_name") or pid),
                     organisation=str(raw.get("organisation", "")), enabled=bool(raw.get("enabled", True)))
        if not p.organisation:
            raise ValueError(f"sso provider {pid}: organisation is required (users must already belong to it)")
        p.allowed_email_domains = [d.lower().lstrip("@") for d in raw.get("allowed_email_domains", [])]
        if not p.allowed_email_domains:
            raise ValueError(f"sso provider {pid}: allowed_email_domains is required")
        p.trust_idp_mfa = bool(raw.get("trust_idp_mfa", False))
        p.email_verified_by_provider = bool(raw.get("email_verified_by_provider", False))
        if ptype == "saml":
            p.unavailable = ("SAML 2.0 needs an adapter built on a vetted XML-signature library "
                             "(e.g. python3-saml with xmlsec). None is installed, so this provider stays off.")
            cfg.providers[pid] = p
            continue
        p.client_id = str(raw.get("client_id", ""))
        p.client_secret_env = str(raw.get("client_secret_env", ""))
        if not p.client_id or not p.client_secret_env:
            raise ValueError(f"sso provider {pid}: client_id and client_secret_env are required")
        if not p.client_secret_env.startswith("PC_SSO_"):
            raise ValueError(f"sso provider {pid}: client_secret_env must start with PC_SSO_")
        p.scopes = list(raw.get("scopes", p.scopes))
        if ptype == "oidc":
            p.issuer = _https(str(raw.get("issuer", "")), "issuer", pid)
            if "openid" not in p.scopes:
                p.scopes.insert(0, "openid")
        else:
            for k in ("authorization_endpoint", "token_endpoint", "userinfo_endpoint"):
                setattr(p, k, _https(str(raw.get(k, "")), k, pid))
            p.email_field = str(raw.get("email_field", "email"))
            p.subject_field = str(raw.get("subject_field", "sub"))
        cfg.providers[pid] = p
    return cfg


def load(path: str | None = None) -> SSOConfig:
    p = Path(path or os.environ.get("PC_SSO_CONFIG") or DEFAULT_FILE)
    if not p.exists():
        return SSOConfig()
    with open(p, "rb") as f:
        return parse(tomllib.load(f))


def usable(cfg: SSOConfig) -> list[Provider]:
    if not cfg.enabled:
        return []
    return [p for p in cfg.providers.values() if p.enabled and not p.unavailable
            and secretstore.source(p.client_secret_env)]


def get_provider(cfg: SSOConfig, pid: str) -> Provider:
    for p in usable(cfg):
        if p.id == pid:
            return p
    raise SSOError(f"unknown or disabled provider {pid[:40]}", "That sign-in option isn't available.")


# ---------------------------------------------------------------------------- HTTP
def http_client() -> httpx.Client:
    """Overridden in tests with a mock transport. No redirects: endpoints must be exact."""
    return httpx.Client(timeout=10.0, follow_redirects=False)


def _get_json(url: str, **kw) -> dict:
    with http_client() as c:
        r = c.get(url, **kw)
    if r.status_code != 200:
        raise SSOError(f"GET {urlparse(url).netloc}{urlparse(url).path} returned {r.status_code}")
    return r.json()


def _endpoints(p: Provider) -> dict:
    if p.type == "oauth2":
        return {"authorization_endpoint": p.authorization_endpoint, "token_endpoint": p.token_endpoint,
                "userinfo_endpoint": p.userinfo_endpoint}
    doc = _get_json(p.issuer + "/.well-known/openid-configuration")
    if doc.get("issuer", "").rstrip("/") != p.issuer:
        raise SSOError("discovery document issuer does not match the configured issuer")
    for k in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        if urlparse(doc.get(k, "")).scheme != "https":
            raise SSOError(f"discovery document {k} is missing or not https")
    return doc


# ---------------------------------------------------------------------------- flow
def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def start(db: Session, p: Provider, redirect_uri: str, client_ip: str) -> tuple[str, str]:
    """Begin a sign-in. Returns (state, authorisation URL). The caller commits and sets the state cookie."""
    from .auth import sha
    ep = _endpoints(p)
    state, nonce, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    db.add(LoginChallenge(token_hash=sha(state), kind="sso",
                          expires_at=datetime.now(timezone.utc) + timedelta(minutes=CHALLENGE_MINUTES),
                          data={"provider": p.id, "nonce": nonce, "verifier": verifier, "ip": client_ip,
                                "redirect_uri": redirect_uri}))
    params = {"response_type": "code", "client_id": p.client_id, "redirect_uri": redirect_uri,
              "scope": " ".join(p.scopes), "state": state,
              "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest()), "code_challenge_method": "S256"}
    if p.type == "oidc":
        params["nonce"] = nonce
    return state, ep["authorization_endpoint"] + "?" + urlencode(params)


def _id_token_claims(p: Provider, ep: dict, id_token: str, nonce: str) -> dict:
    import jwt
    try:
        header = jwt.get_unverified_header(id_token)
    except jwt.PyJWTError:
        raise SSOError("ID token is malformed") from None
    alg = header.get("alg")
    if alg not in ALLOWED_ALGS:      # never "none", never a symmetric algorithm keyed by public data
        raise SSOError(f"ID token algorithm {alg!r} is not allowed")
    jwks = _get_json(ep["jwks_uri"])
    keys = [k for k in jwks.get("keys", []) if k.get("kid") == header.get("kid")] or \
           ([] if header.get("kid") else jwks.get("keys", []))
    if not keys:
        raise SSOError("no published key matches the ID token")
    last = None
    for k in keys:
        try:
            key = jwt.PyJWK.from_dict(k, algorithm=alg).key
            claims = jwt.decode(id_token, key=key, algorithms=[alg], audience=p.client_id, issuer=p.issuer,
                                options={"require": ["exp", "iat", "iss", "aud", "sub"]}, leeway=60)
            break
        except jwt.PyJWTError as e:
            last = e
    else:
        raise SSOError(f"ID token rejected: {type(last).__name__}")
    if claims.get("nonce") != nonce:
        raise SSOError("ID token nonce does not match")
    azp = claims.get("azp")
    if isinstance(claims.get("aud"), list) and len(claims["aud"]) > 1 and azp != p.client_id:
        raise SSOError("ID token azp does not match the client")
    return claims


def finish(db: Session, p: Provider, state: str, code: str) -> tuple[User, dict]:
    """Complete a sign-in: returns the linked user and the identity claims. Raises SSOError."""
    from .auth import sha
    ch = db.get(LoginChallenge, sha(state))
    if ch is None or ch.kind != "sso" or ch.data.get("provider") != p.id:
        raise SSOError("unknown or reused state")
    data = dict(ch.data)
    db.delete(ch)                       # single use, whatever happens next
    db.flush()
    if ch.expires_at < datetime.now(timezone.utc):
        raise SSOError("sign-in took too long", "The sign-in took too long. Try again.")
    secret = secretstore.get(p.client_secret_env)
    if not secret:
        raise SSOError("client secret is not configured")
    ep = _endpoints(p)
    with http_client() as c:
        r = c.post(ep["token_endpoint"], data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": data["redirect_uri"],
            "client_id": p.client_id, "client_secret": secret, "code_verifier": data["verifier"]},
            headers={"Accept": "application/json"})
    if r.status_code != 200:
        raise SSOError(f"token endpoint returned {r.status_code}")
    tokens = r.json()
    if p.type == "oidc":
        if not tokens.get("id_token"):
            raise SSOError("no ID token in the token response")
        claims = _id_token_claims(p, ep, tokens["id_token"], data["nonce"])
        subject, email = str(claims["sub"]), str(claims.get("email", ""))
    else:
        if not tokens.get("access_token"):
            raise SSOError("no access token in the token response")
        claims = _get_json(ep["userinfo_endpoint"], headers={"Authorization": f"Bearer {tokens['access_token']}"})
        subject, email = str(claims.get(p.subject_field, "")), str(claims.get(p.email_field, ""))
    if not subject:
        raise SSOError("the provider returned no subject")
    return _link(db, p, subject, email.strip().lower(), claims), claims


def _link(db: Session, p: Provider, subject: str, email: str, claims: dict) -> User:
    org = db.scalar(select(Organisation).where(Organisation.name == p.organisation))
    if org is None or not org.is_active:
        raise SSOError("the provider's organisation is missing or suspended")
    ident = db.get(UserIdentity, (p.id, subject[:255]))
    if ident is not None:
        user = db.get(User, ident.user_id)
    else:
        if not email or "@" not in email:
            raise SSOError("the provider returned no email")
        if email.rsplit("@", 1)[1] not in p.allowed_email_domains:
            raise SSOError("email domain not allowed for this provider")
        if not p.email_verified_by_provider and claims.get("email_verified") is not True:
            raise SSOError("the provider did not confirm the email is verified")
        user = db.scalar(select(User).where(User.email == email))
        if user is None:
            raise SSOError("no account for this email", "There's no Property Check account for you yet. "
                                                        "Ask your organisation's administrator.")
        ident = UserIdentity(provider=p.id, subject=subject[:255], user_id=user.id)
        db.add(ident)
    if user is None or not user.is_active or user.erased_at:
        raise SSOError("account inactive")
    if user.role == "admin":
        raise SSOError("administrator accounts can't use SSO", "Administrators sign in with a password and "
                                                                "two-factor authentication.")
    if user.organisation_id != org.id:
        raise SSOError("user does not belong to the provider's organisation")
    ident.last_login_at = datetime.now(timezone.utc)
    return user


def idp_asserted_mfa(p: Provider, claims: dict) -> bool:
    amr = claims.get("amr") or []
    return p.trust_idp_mfa and isinstance(amr, list) and bool(MFA_AMR & {str(a).lower() for a in amr})
