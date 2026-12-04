"""
Keep credentials out of application logs.

RedactFilter is attached to the root and uvicorn loggers. It masks:
- every secret value read through secretstore (exact match),
- passwords in connection URLs, Authorization headers and bearer tokens,
- key=value / "key": "value" pairs whose key looks like a credential (password, token, secret,
  code, otp, csrf, session cookie).
Search terms are dropped from access logs separately (cli.StripQueryFilter).
"""
import logging
import re

MASK = "[redacted]"
_secrets: set[str] = set()
_PATTERNS = [
    (re.compile(r"(\w+://[^:/\s@]+:)[^@\s]+(@)"), r"\1" + MASK + r"\2"),                 # url passwords
    (re.compile(r"(?i)(authorization\s*[:=]\s*)(\S+\s+)?\S+"), r"\1" + MASK),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]+"), r"\1 " + MASK),
    (re.compile(r"(?i)((?:pc_session|__host-pc_session|pc_mfa|pc_sso)=)[^;\s]+"), r"\1" + MASK),
    (re.compile(r"""(?i)(["']?\b[\w-]*(?:password|passwd|secret|token|api_?key|otp|totp|recovery_code|"""
                r"""csrf|client_secret|private_key|code)\b["']?\s*[:=]\s*)(["'])(?:(?!\2).)*\2"""),
     r"\1\2" + MASK + r"\2"),
    (re.compile(r"""(?i)(\b[\w-]*(?:password|passwd|secret|token|api_?key|otp|client_secret)\b=)[^&\s,;]+"""),
     r"\1" + MASK),
]


def register_secret(value: str) -> None:
    if value and len(value) >= 8:
        _secrets.add(value)


def redact(text: str) -> str:
    for s in sorted(_secrets, key=len, reverse=True):
        if s in text:
            text = text.replace(s, MASK)
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


class RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:   # a malformed log call: leave it to the handler
            return True
        clean = redact(msg)
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        if clean == msg:
            return True
        # Redact argument by argument first: some formatters (uvicorn's access log) unpack
        # record.args, so the record must keep its shape.
        if isinstance(record.args, tuple):
            record.args = tuple(redact(a) if isinstance(a, str) else a for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: redact(v) if isinstance(v, str) else v for k, v in record.args.items()}
        try:
            still_dirty = redact(record.getMessage()) != record.getMessage()
        except Exception:
            still_dirty = True
        if still_dirty or not record.args:
            if record.name.startswith("uvicorn.access") and isinstance(record.args, tuple):
                return True     # its formatter needs the 5-tuple; every part is already redacted
            record.msg, record.args = clean, None
        return True


def install() -> None:
    """Attach the filter to every handler that exists now (call after logging is configured)."""
    f = RedactFilter()
    for name in ("", "uvicorn", "uvicorn.error", "uvicorn.access", "property_check"):
        logger = logging.getLogger(name)
        if not any(isinstance(x, RedactFilter) for x in logger.filters):
            logger.addFilter(f)
        for h in logger.handlers:
            if not any(isinstance(x, RedactFilter) for x in h.filters):
                h.addFilter(f)
