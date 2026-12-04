from fastapi import Request
from sqlalchemy.orm import Session

from .models import AuditEntry, User


def client_ip(request: Request | None) -> str:
    # Behind a reverse proxy, configure uvicorn --forwarded-allow-ips so this is the real client.
    return (request.client.host if request and request.client else "")[:45]


def record(db: Session, *, action: str, user: User | None = None, purpose: str = "", query: str = "",
           outcome: str = "", request: Request | None = None, details: dict | None = None) -> None:
    """Add an audit entry to the current transaction. The caller commits."""
    db.add(AuditEntry(user_id=user.id if user else None, role=user.role if user else "", purpose=purpose,
                      action=action, query=query[:500], outcome=outcome[:1000], client_ip=client_ip(request),
                      organisation_id=user.organisation_id if user else None, details=details or {}))
