"""
API usage, quotas, rate limits and cost tracking.

DbMeter is what the sync engine plugs into an API connector. Before every HTTP request it:
  1. refuses paid usage that hasn't been approved (CostNotApprovedError),
  2. refuses the call if this month's call, record or budget limit is used up (QuotaExceededError),
  3. waits as needed to respect requests_per_minute.
After every request it adds the call, its records and its estimated cost to this month's row
in api_usage. Each update commits on its own, so usage is counted even if the sync later fails.

Months follow India Standard Time. Costs are stored in paise to avoid rounding drift.
"""
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from . import db
from .connectors.base import CostNotApprovedError, Meter, QuotaExceededError
from .integrations import UsageLimits
from .models import ApiUsage

IST = ZoneInfo("Asia/Kolkata")


def current_period() -> str:
    return datetime.now(IST).strftime("%Y-%m")


def _paise(inr: float) -> int:
    return int(round(inr * 100))


class RateLimiter:
    """Spaces calls at least 60/requests_per_minute seconds apart (per process)."""

    def __init__(self, requests_per_minute: int, *, clock=time.monotonic, sleep=time.sleep):
        self.interval = 60.0 / requests_per_minute if requests_per_minute > 0 else 0.0
        self.clock, self.sleep = clock, sleep
        self._next = 0.0

    def wait(self) -> None:
        if not self.interval:
            return
        now = self.clock()
        if now < self._next:
            self.sleep(self._next - now)
            now = self._next
        self._next = now + self.interval


class DbMeter(Meter):
    def __init__(self, provider: str, limits: UsageLimits, *, clock=time.monotonic, sleep=time.sleep):
        self.provider, self.limits = provider, limits
        self.rate = RateLimiter(limits.requests_per_minute, clock=clock, sleep=sleep)

    def _usage(self, s: Session) -> ApiUsage | None:
        return s.scalar(select(ApiUsage).where(ApiUsage.provider == self.provider,
                                               ApiUsage.period == current_period()))

    def _bump(self, **inc) -> None:
        values = {"provider": self.provider, "period": current_period(), "calls": 0, "failed_calls": 0,
                  "records": 0, "cost_paise": 0, "blocked_calls": 0, **inc, "last_call_at": datetime.now(IST)}
        stmt = insert(ApiUsage).values(values)
        update = {k: getattr(ApiUsage, k) + getattr(stmt.excluded, k) for k in inc}
        update["last_call_at"] = stmt.excluded.last_call_at
        with db.session() as s:
            s.execute(stmt.on_conflict_do_update(constraint="uq_api_usage_period", set_=update))
            s.commit()

    def before_call(self) -> None:
        lim = self.limits
        problem = lim.paid_usage_problem()
        if problem:
            self._bump(blocked_calls=1)
            raise CostNotApprovedError(f"{self.provider}: {problem}. No call was made.")
        with db.session() as s:
            u = self._usage(s)
            calls, records, cost = (u.calls, u.records, u.cost_paise) if u else (0, 0, 0)
        reason = None
        if lim.monthly_call_limit <= 0:
            reason = "monthly_call_limit is 0, so no API calls are allowed"
        elif calls >= lim.monthly_call_limit:
            reason = f"this month's call limit ({lim.monthly_call_limit}) is used up"
        elif lim.monthly_record_limit and records >= lim.monthly_record_limit:
            reason = f"this month's record limit ({lim.monthly_record_limit}) is used up"
        elif lim.is_paid and cost + _paise(lim.cost_per_call_inr) > _paise(lim.monthly_budget_inr):
            reason = f"the next call would exceed this month's budget (₹{lim.monthly_budget_inr:,.2f})"
        if reason:
            self._bump(blocked_calls=1)
            raise QuotaExceededError(f"{self.provider}: {reason}. No call was made; it resets next month "
                                     "or when the limit is raised in config/integrations.toml.")
        self.rate.wait()

    def after_call(self, ok: bool, records: int) -> None:
        cost = _paise(self.limits.cost_per_call_inr) + _paise(self.limits.cost_per_record_inr) * records
        self._bump(calls=1, failed_calls=0 if ok else 1, records=records, cost_paise=cost)


def summary(s: Session, provider: str, limits: UsageLimits | None, period: str | None = None) -> dict:
    """This month's usage against limits, for the dashboard and CLI."""
    period = period or current_period()
    u = s.scalar(select(ApiUsage).where(ApiUsage.provider == provider, ApiUsage.period == period))
    calls, records, cost_paise = (u.calls, u.records, u.cost_paise) if u else (0, 0, 0)
    out = {"period": period, "calls": calls, "failed_calls": u.failed_calls if u else 0,
           "blocked_calls": u.blocked_calls if u else 0, "records": records,
           "estimated_cost_inr": cost_paise / 100, "alerts": []}
    if limits:
        def pct(used, cap):
            return round(100 * used / cap, 1) if cap else None
        out.update({"call_limit": limits.monthly_call_limit, "record_limit": limits.monthly_record_limit or None,
                    "budget_inr": limits.monthly_budget_inr or None, "is_paid": limits.is_paid,
                    "calls_pct": pct(calls, limits.monthly_call_limit),
                    "records_pct": pct(records, limits.monthly_record_limit),
                    "budget_pct": pct(cost_paise, _paise(limits.monthly_budget_inr))})
        for key, label in (("calls_pct", "calls"), ("records_pct", "records"), ("budget_pct", "budget")):
            v = out.get(key)
            if v is not None and v >= limits.alert_at_percent:
                out["alerts"].append(f"{label} at {v}% of this month's limit")
    return out
