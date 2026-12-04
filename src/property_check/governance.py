"""
Privacy governance: the data inventory, the versioned privacy policy, and purpose checks.

The data inventory (CATEGORIES) is code: what each category of data is, where it is stored,
how it is classified and which retention actions are ever allowed for it. Those limits are
safety rails. For example, official registry records can only ever be retained, whatever
the policy says.

The policy (purposes, name-search limits, retention periods, notice, processing record) is
configuration: config/privacy.toml proposes it, and the version in force is a row in
governance_policies. Rows are immutable; a change is a new version with a reason, and it is
audited. Nothing in this module is legal advice. See docs/PRIVACY.md.
"""
import getpass
import hashlib
import json
import os
import re
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from . import audit
from .models import ORG_KINDS, ROLES, AuditEntry, GovernancePolicy, Organisation, PrivacyIncident, PrivacyRequest, User

DEFAULT_FILE = "config/privacy.toml"
CLASSIFICATIONS = {
    "personal": "Personal data of identifiable people",
    "personal_third_party": "Personal data of people who are not users (owners, borrowers)",
    "restricted": "Security or compliance records, administrators only",
    "internal": "Operational data without personal content",
}
RETENTION_ACTIONS = {
    "retain": "Keep; never changed automatically. Flagged for review after the period.",
    "redact": "Remove personal content after the period; the record that the event happened stays.",
    "archive_redact": "Write an encrypted archive, then redact.",
    "delete": "Delete after the period.",
    "archive_delete": "Write an encrypted archive, then delete.",
}
AUDIT_REDACTION = ("retain", "redact", "archive_redact")


@dataclass(frozen=True)
class Category:
    key: str
    label: str
    classification: str
    store: str
    description: str
    allowed_actions: tuple[str, ...] = ("retain",)
    legal_note: str = ""
    audit_actions: tuple[str, ...] = ()    # for categories stored in audit_log


CATEGORIES: dict[str, Category] = {c.key: c for c in (
    Category("account_data", "User accounts", "personal", "users",
             "Name, email, role and organisation of each user. Changed only through an erasure or "
             "correction request.", legal_note="Erasure deactivates and pseudonymises the account."),
    Category("search_history", "Search history", "personal", "audit_log (search, search_denied)",
             "What each user searched for, with purpose and reference. Queries can be a third party's name.",
             AUDIT_REDACTION, audit_actions=("search", "search_denied")),
    Category("report_access", "Report access history", "personal", "audit_log (view_report, report_denied)",
             "Which property reports each user opened, and why.", AUDIT_REDACTION,
             audit_actions=("view_report", "report_denied")),
    Category("auth_events", "Authentication and security events", "personal",
             "audit_log (login, login_failed, logout, failed two-factor codes, rate limits, alerts)",
             "Sign-ins, failed sign-ins (with the email tried), sign-outs, failed two-factor codes, rate-limit "
             "hits and automatic security alerts, with IP address.",
             AUDIT_REDACTION, audit_actions=("login", "login_failed", "logout", "mfa_failed", "mfa_recovery_used",
                                             "login_sso", "sso_failed", "session_suspicious", "rate_limited",
                                             "access_denied_burst", "credential_stuffing", "unusual_search",
                                             "unusual_reports", "account_locked", "admin_route_denied")),
    Category("admin_audit", "Administrative audit trail", "restricted", "audit_log (all other actions)",
             "Review decisions, syncs, policy changes, privacy operations and audit access.",
             legal_note="Accountability record. Never redacted or deleted by retention."),
    Category("source_records", "Imported source records", "personal_third_party", "source_records",
             "Official registry records exactly as received, every version. Contain owner and borrower names.",
             legal_note="Official government records. Never modified or deleted by this platform; a "
                        "database trigger enforces it. Corrections go to the source department."),
    Category("derived_matching", "Derived matching records", "personal_third_party",
             "properties, property_parties, record_links, flags, match_decision_history",
             "Properties assembled from source records, with links, warnings and decision history.",
             legal_note="Rebuilt from source records; decision history is append-only."),
    Category("review_decisions", "Review decisions", "restricted", "review_decisions",
             "Officials' decisions on uncertain record links, with notes.",
             legal_note="Record of a government decision. Retained."),
    Category("privacy_requests", "Privacy requests and grievances", "personal",
             "privacy_requests, privacy_request_events",
             "Requests from users, their status history and resolutions.",
             legal_note="Kept to show how each request was handled."),
    Category("uploaded_documents", "Uploaded documents", "personal", "uploaded_documents",
             "Supporting documents attached to privacy requests.", ("retain", "delete", "archive_delete"),
             legal_note="Period counts from when the request closed. Documents under a legal hold are kept."),
    Category("privacy_incidents", "Privacy incidents", "restricted", "privacy_incidents, privacy_incident_events",
             "Personal-data incidents, containment steps and notifications."),
)}
# Retention rules the policy must define (the rest are fixed as 'retain').
RETENTION_KEYS = ("search_history", "report_access", "auth_events", "review_decisions", "uploaded_documents",
                  "source_records", "privacy_requests", "admin_audit")
MIN_REDACT_DAYS = 30   # safety floor: personal content is never redacted sooner than this


class PolicyError(ValueError):
    pass


class PurposeDenied(Exception):
    """A search or report view refused by the privacy policy. `code` is stable for the UI and audit."""
    def __init__(self, code: str, message: str, status: int = 403):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


@dataclass(frozen=True)
class Purpose:
    key: str
    label: str
    description: str
    roles: tuple[str, ...]
    org_kinds: tuple[str, ...] = ()
    name_search: bool = False
    requires_reference: bool = False
    reference_label: str = ""
    reference_kind: str = "free_text"   # free_text | open_case
    enabled: bool = True

    def public(self) -> dict:
        return {"key": self.key, "label": self.label, "description": self.description,
                "requires_reference": self.requires_reference, "reference_label": self.reference_label,
                "name_search": self.name_search}


@dataclass(frozen=True)
class RetentionRule:
    days: int
    action: str


@dataclass(frozen=True)
class Policy:
    notice_version: str
    notice_text: str
    notice_require_acknowledgement: bool
    request_response_days: int
    incident_report_hours: int
    grievance_contact: str
    purposes: dict[str, Purpose]
    name_search_roles: tuple[str, ...]
    name_search_daily_limit: int
    name_search_require_reference: bool
    retention: dict[str, RetentionRule]
    activities: tuple[dict, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict:
        return {
            "policy": {"notice_version": self.notice_version, "notice_text": self.notice_text,
                       "notice_require_acknowledgement": self.notice_require_acknowledgement,
                       "request_response_days": self.request_response_days,
                       "incident_report_hours": self.incident_report_hours,
                       "grievance_contact": self.grievance_contact},
            "purposes": {k: {"label": p.label, "description": p.description, "roles": list(p.roles),
                             "org_kinds": list(p.org_kinds), "name_search": p.name_search,
                             "requires_reference": p.requires_reference, "reference_label": p.reference_label,
                             "reference_kind": p.reference_kind, "enabled": p.enabled}
                         for k, p in self.purposes.items()},
            "name_search": {"roles": list(self.name_search_roles), "daily_limit": self.name_search_daily_limit,
                            "require_reference": self.name_search_require_reference},
            "retention": {k: {"days": r.days, "action": r.action} for k, r in self.retention.items()},
            "activities": [dict(a) for a in self.activities],
        }

    @property
    def policy_hash(self) -> str:
        return hashlib.sha256(json.dumps(self.as_dict(), sort_keys=True).encode()).hexdigest()[:16]

    @classmethod
    def from_dict(cls, data: dict) -> "Policy":
        """Strict validation: unknown keys, wrong types and unsafe values are errors, not defaults."""
        if not isinstance(data, dict):
            raise PolicyError("Policy must be an object.")
        _only(data, {"policy", "purposes", "name_search", "retention", "activities"}, "policy file")
        pol = data.get("policy") or {}
        _only(pol, {"notice_version", "notice_text", "notice_require_acknowledgement", "request_response_days",
                    "incident_report_hours", "grievance_contact"}, "[policy]")
        version = _str(pol, "notice_version", "[policy]", required=True, maxlen=40)
        if not re.fullmatch(r"[A-Za-z0-9._-]+", version):
            raise PolicyError("[policy] notice_version may use letters, digits, '.', '_' and '-' only.")
        notice = _str(pol, "notice_text", "[policy]", required=True, maxlen=8000).strip()
        resp_days = _int(pol, "request_response_days", "[policy]", 1, 365, 30)
        inc_hours = _int(pol, "incident_report_hours", "[policy]", 1, 24 * 30, 72)
        purposes = {}
        raw_p = data.get("purposes") or {}
        if not isinstance(raw_p, dict) or not raw_p:
            raise PolicyError("Define at least one search purpose under [purposes].")
        for key, p in raw_p.items():
            where = f"[purposes.{key}]"
            if not re.fullmatch(r"[a-z][a-z0-9_]{1,31}", key):
                raise PolicyError(f"{where}: purpose keys are lower-case letters, digits and '_' (2-32 chars).")
            if not isinstance(p, dict):
                raise PolicyError(f"{where} must be a table.")
            _only(p, {"label", "description", "roles", "org_kinds", "name_search", "requires_reference",
                      "reference_label", "reference_kind", "enabled"}, where)
            roles = _list(p, "roles", where, ROLES, required=True)
            org_kinds = _list(p, "org_kinds", where, ORG_KINDS)
            kind = _str(p, "reference_kind", where, default="free_text")
            if kind not in ("free_text", "open_case"):
                raise PolicyError(f"{where}: reference_kind must be free_text or open_case.")
            if "admin" in roles and not (_bool(p, "requires_reference", where, False) and kind == "open_case"):
                raise PolicyError(f"{where}: administrators may only search to work on an open privacy request "
                                  "or incident (requires_reference = true, reference_kind = \"open_case\").")
            purposes[key] = Purpose(
                key=key, label=_str(p, "label", where, required=True, maxlen=80),
                description=_str(p, "description", where, maxlen=300), roles=roles, org_kinds=org_kinds,
                name_search=_bool(p, "name_search", where, False),
                requires_reference=_bool(p, "requires_reference", where, False),
                reference_label=_str(p, "reference_label", where, maxlen=80), reference_kind=kind,
                enabled=_bool(p, "enabled", where, True))
        if not any(p.enabled for p in purposes.values()):
            raise PolicyError("At least one purpose must be enabled.")
        ns = data.get("name_search") or {}
        _only(ns, {"roles", "daily_limit", "require_reference"}, "[name_search]")
        ret_raw = data.get("retention") or {}
        _only(ret_raw, set(RETENTION_KEYS), "[retention]")
        retention = {}
        for key in RETENTION_KEYS:
            if key not in ret_raw:
                raise PolicyError(f"[retention.{key}] is missing. Every listed category needs an explicit rule.")
            r = ret_raw[key]
            where = f"[retention.{key}]"
            _only(r, {"days", "action"}, where)
            action = _str(r, "action", where, required=True)
            cat = CATEGORIES[key]
            if action not in cat.allowed_actions:
                raise PolicyError(f"{where}: '{action}' is not allowed for {cat.label.lower()}. Allowed: "
                                  f"{', '.join(cat.allowed_actions)}." + (f" {cat.legal_note}" if cat.legal_note else ""))
            days = _int(r, "days", where, 0, 36500, None)
            if action != "retain" and days < MIN_REDACT_DAYS:
                raise PolicyError(f"{where}: {action} needs at least {MIN_REDACT_DAYS} days.")
            retention[key] = RetentionRule(days, action)
        acts = data.get("activities") or []
        if not isinstance(acts, list):
            raise PolicyError("[[activities]] must be a list of tables.")
        clean_acts = []
        for i, a in enumerate(acts, 1):
            where = f"activity {i}"
            _only(a, {"name", "purpose", "data_principals", "data_categories", "legal_basis", "recipients",
                      "processors", "cross_border"}, where)
            cats = a.get("data_categories") or []
            bad = [c for c in cats if c not in CATEGORIES]
            if bad:
                raise PolicyError(f"{where}: unknown data categories {', '.join(bad)}.")
            clean_acts.append({k: a.get(k, [] if k in ("data_principals", "data_categories", "recipients",
                                                       "processors") else "") for k in
                               ("name", "purpose", "data_principals", "data_categories", "legal_basis",
                                "recipients", "processors", "cross_border")})
        return cls(
            notice_version=version, notice_text=notice,
            notice_require_acknowledgement=_bool(pol, "notice_require_acknowledgement", "[policy]", True),
            request_response_days=resp_days, incident_report_hours=inc_hours,
            grievance_contact=_str(pol, "grievance_contact", "[policy]", maxlen=200),
            purposes=purposes, name_search_roles=_list(ns, "roles", "[name_search]", ROLES),
            name_search_daily_limit=_int(ns, "daily_limit", "[name_search]", 0, 10000, 50),
            name_search_require_reference=_bool(ns, "require_reference", "[name_search]", False),
            retention=retention, activities=tuple(clean_acts))


def _only(d, allowed: set, where: str) -> None:
    if not isinstance(d, dict):
        raise PolicyError(f"{where} must be a table.")
    extra = set(d) - allowed
    if extra:
        raise PolicyError(f"{where}: unknown keys {', '.join(sorted(extra))}.")


def _str(d, k, where, required=False, default="", maxlen=200) -> str:
    v = d.get(k, None)
    if v is None:
        if required:
            raise PolicyError(f"{where}: {k} is required.")
        return default
    if not isinstance(v, str) or (required and not v.strip()):
        raise PolicyError(f"{where}: {k} must be a non-empty string." if required else f"{where}: {k} must be a string.")
    if len(v) > maxlen:
        raise PolicyError(f"{where}: {k} is longer than {maxlen} characters.")
    return v


def _bool(d, k, where, default) -> bool:
    v = d.get(k, default)
    if not isinstance(v, bool):
        raise PolicyError(f"{where}: {k} must be true or false.")
    return v


def _int(d, k, where, lo, hi, default) -> int:
    v = d.get(k, default)
    if v is None:
        raise PolicyError(f"{where}: {k} is required.")
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise PolicyError(f"{where}: {k} must be a whole number from {lo} to {hi}.")
    return v


def _list(d, k, where, allowed, required=False) -> tuple:
    v = d.get(k, [])
    if not isinstance(v, list) or any(not isinstance(x, str) for x in v):
        raise PolicyError(f"{where}: {k} must be a list of strings.")
    bad = [x for x in v if x not in allowed]
    if bad:
        raise PolicyError(f"{where}: unknown {k} {', '.join(bad)} (allowed: {', '.join(allowed)}).")
    if required and not v:
        raise PolicyError(f"{where}: {k} must list at least one.")
    return tuple(dict.fromkeys(v))


# ---------------------------------------------------------------- file and database versions
def resolve_path(path: str | Path | None = None) -> Path:
    p = Path(path or os.environ.get("PC_PRIVACY_CONFIG") or DEFAULT_FILE)
    if not p.is_absolute() and not p.exists():
        p = Path(__file__).resolve().parents[2] / p
    return p


def load_file(path: str | Path | None = None) -> Policy:
    p = resolve_path(path)
    if not p.exists():
        raise PolicyError(f"Privacy policy file not found: {p}")
    try:
        return Policy.from_dict(tomllib.loads(p.read_text(encoding="utf-8")))
    except tomllib.TOMLDecodeError as e:
        raise PolicyError(f"{p.name}: {e}") from None


def active_row(session: Session, bootstrap: bool = True) -> GovernancePolicy | None:
    row = session.scalar(select(GovernancePolicy).where(GovernancePolicy.is_active))
    if row is None and bootstrap:
        pol = load_file()
        session.execute(text("SELECT pg_advisory_xact_lock(7302)"))
        row = session.scalar(select(GovernancePolicy).where(GovernancePolicy.is_active))
        if row is None:
            row = GovernancePolicy(version=1, policy=pol.as_dict(), policy_hash=pol.policy_hash,
                                   note="Initial policy from config/privacy.toml", activated_by="system",
                                   is_active=True)
            session.add(row)
            session.flush()
    return row


_cache: dict = {}


def active(session: Session) -> tuple[Policy, GovernancePolicy]:
    row = active_row(session)
    key = (row.id, row.policy_hash)
    if _cache.get("key") != key:
        _cache.update(key=key, policy=Policy.from_dict(row.policy))
    return _cache["policy"], row


def activate(session: Session, proposed: Policy, note: str, user: User | None = None, request=None) -> dict:
    """Make `proposed` the policy in force as a new version. Audited. The caller commits."""
    note = (note or "").strip()
    if not note:
        raise PolicyError("Say why the policy is changing.")
    session.execute(text("SELECT pg_advisory_xact_lock(7302)"))
    current = active_row(session, bootstrap=False)
    if current and current.policy_hash == proposed.policy_hash:
        return {"changed": False, "version": current.version, "message": "That policy is already in force."}
    version = (session.scalar(select(func.max(GovernancePolicy.version))) or 0) + 1
    if current:
        current.is_active = False
        session.flush()
    row = GovernancePolicy(version=version, policy=proposed.as_dict(), policy_hash=proposed.policy_hash,
                           note=note[:1000], activated_by=(user.email if user else f"cli:{getpass.getuser()}")[:254],
                           is_active=True)
    session.add(row)
    session.flush()
    changes = diff(Policy.from_dict(current.policy) if current else None, proposed)
    audit.record(session, action="privacy_policy_activated", user=user, purpose="privacy_admin",
                 query=f"policy version {version} ({row.policy_hash})",
                 outcome=f"{len(changes)} change(s): " + "; ".join(changes)[:700] + f" | note: {note}",
                 request=request, details={"version": version, "previous": current.version if current else None})
    return {"changed": True, "version": version, "previous": current.version if current else None,
            "changes": changes}


def diff(old: Policy | None, new: Policy) -> list[str]:
    if old is None:
        return ["initial policy"]
    a, b = _flat(old.as_dict()), _flat(new.as_dict())
    out = []
    for k in sorted(set(a) | set(b)):
        if a.get(k) != b.get(k):
            if k.endswith("notice_text"):
                out.append("notice text changed")
            else:
                out.append(f"{k}: {a.get(k, '(none)')} -> {b.get(k, '(none)')}")
    return out


def _flat(d, prefix=""):
    out = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(_flat(v, key + "."))
        elif isinstance(v, list) and v and isinstance(v[0], dict):
            out[key] = json.dumps(v, sort_keys=True)
        else:
            out[key] = v if not isinstance(v, list) else ", ".join(map(str, v))
    return out


# ---------------------------------------------------------------- purpose and access checks
REF_RE = re.compile(r"[A-Za-z0-9 ./_:#()-]{3,64}")
CASE_RE = re.compile(r"(PR|PI)-\d{6}")
OPEN_REQUEST = ("submitted", "in_progress", "awaiting_requester")
OPEN_INCIDENT = ("open", "investigating", "contained")


def organisation(session: Session, user: User) -> Organisation | None:
    return session.get(Organisation, user.organisation_id) if user.organisation_id else None


def allowed_purposes(policy: Policy, user: User, org: Organisation | None) -> list[Purpose]:
    return [p for p in policy.purposes.values() if p.enabled and user.role in p.roles
            and (not p.org_kinds or (org is not None and org.kind in p.org_kinds))]


def needs_notice(session: Session, policy: Policy, user: User) -> bool:
    from .models import NoticeAcknowledgement
    if not policy.notice_require_acknowledgement:
        return False
    return session.scalar(select(NoticeAcknowledgement.id).where(
        NoticeAcknowledgement.user_id == user.id,
        NoticeAcknowledgement.notice_version == policy.notice_version).limit(1)) is None


def check_access(session: Session, policy: Policy, user: User, purpose_key: str, reference: str,
                 input_type: str | None = None) -> Purpose:
    """
    Decide whether `user` may search (input_type given) or open a report (input_type None) for
    `purpose_key`. Raises PurposeDenied with a stable code. Order matters: the cheapest and least
    revealing checks come first.
    """
    org = organisation(session, user)
    if needs_notice(session, policy, user):
        raise PurposeDenied("notice_required", "Read and acknowledge the privacy notice before searching.", 428)
    if user.role in ("bank", "official") and org is None:
        raise PurposeDenied("no_organisation", "Your account is not linked to an organisation. Ask an "
                                               "administrator to link it before searching.")
    if org is not None and not org.is_active:
        raise PurposeDenied("organisation_inactive", "Your organisation's access is suspended.")
    purpose = policy.purposes.get(purpose_key)
    if not purpose_key or purpose is None or not purpose.enabled:
        raise PurposeDenied("purpose_missing", "Choose a purpose for this search. Every search is logged with "
                                               "its purpose.", 400)
    if user.role not in purpose.roles:
        raise PurposeDenied("purpose_not_allowed_for_role", f"Your role can't use the purpose "
                                                            f"\"{purpose.label}\".")
    if purpose.org_kinds and (org is None or org.kind not in purpose.org_kinds):
        raise PurposeDenied("purpose_not_allowed_for_organisation",
                            f"\"{purpose.label}\" is only for {', '.join(purpose.org_kinds)} organisations.")
    reference = (reference or "").strip()
    is_name = input_type == "name"
    need_ref = purpose.requires_reference or (is_name and policy.name_search_require_reference)
    if reference and not REF_RE.fullmatch(reference):
        raise PurposeDenied("reference_invalid", "The reference may use letters, digits, spaces and . / _ : # ( ) -, "
                                                 "3 to 64 characters.", 400)
    if need_ref and not reference:
        raise PurposeDenied("reference_required", f"Give a reference: {purpose.reference_label or 'reference'}.", 400)
    if purpose.reference_kind == "open_case":
        ref = reference.upper()
        ok = False
        if CASE_RE.fullmatch(ref):
            model, states = (PrivacyRequest, OPEN_REQUEST) if ref.startswith("PR") else (PrivacyIncident, OPEN_INCIDENT)
            ok = session.scalar(select(model.id).where(model.ref == ref, model.status.in_(states))) is not None
        if not ok:
            raise PurposeDenied("reference_not_open_case", "That reference is not an open privacy request or incident.")
    if is_name:
        if user.role not in policy.name_search_roles or not purpose.name_search:
            raise PurposeDenied("name_search_not_allowed",
                                "Searching by a person's name isn't allowed for your role or this purpose. "
                                "Search by address, khasra, registration number or CIN instead.")
        since = datetime.now(timezone.utc) - timedelta(hours=24)
        used = session.scalar(select(func.count()).select_from(AuditEntry).where(
            AuditEntry.user_id == user.id, AuditEntry.action == "search", AuditEntry.at >= since,
            AuditEntry.details["input_type"].astext == "name")) or 0
        if used >= policy.name_search_daily_limit:
            raise PurposeDenied("name_search_limit", f"You have reached the limit of "
                                                     f"{policy.name_search_daily_limit} name searches in 24 hours.", 429)
    return purpose
