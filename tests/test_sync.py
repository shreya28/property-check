"""Sync engine tests against PostgreSQL: evidence, validation, schema changes, retries, worker, admin API."""
import csv
import json
import uuid
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError

from property_check import db, sync
from property_check.connectors import RetryPolicy, registry
from property_check.connectors.doris import SCHEMA as DORIS_SCHEMA
from property_check.connectors.http_connector import HttpJsonConnector
from property_check.connectors.schemas import Field, SourceSchema
from property_check.models import AuditEntry, SourceRecord, SourceStatus, SyncRejection, SyncRun

SCHEMA_FIELDS = (Field("ref", "pattern", pattern=r"T\d+"), Field("name"), Field("amount", "amount"),
                 Field("when", "date", fmt="%Y-%m-%d"), Field("note", required=False, allow_empty=True))
COLS = ["ref", "name", "amount", "when", "note"]


def good(ref, name="Alpha", amount="1,00,000"):
    return {"ref": ref, "name": name, "amount": amount, "when": "2026-01-15", "note": ""}


@pytest.fixture
def fake(tmp_path, database, monkeypatch):
    """A throwaway source with its own CSV folder, registered for one test."""
    name = "T" + uuid.uuid4().hex[:8].upper()
    spec = registry.register(registry.SourceSpec(
        source=name, title=f"Test {name}", schema=SourceSchema(name, key="ref", fields=SCHEMA_FIELDS),
        feeds=None, csv_file="fake.csv", permissions="none (test)"))
    (tmp_path / "sources").mkdir()

    class Fake:
        source, dir = name, tmp_path

        def write(self, rows, columns=COLS):
            with open(tmp_path / "sources" / "fake.csv", "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
                w.writeheader()
                w.writerows(rows)

        def sync(self, **kw):
            return sync.run_sync(name, data_dir=tmp_path, force_kind="csv", **kw)

        def versions(self, ref=None):
            with db.session() as s:
                q = select(SourceRecord).where(SourceRecord.source == name)
                if ref:
                    q = q.where(SourceRecord.source_ref == ref)
                return s.scalars(q.order_by(SourceRecord.version)).all()

        def status(self):
            with db.session() as s:
                return s.get(SourceStatus, name)

    yield Fake()
    registry.unregister(name)


# ---------------------------------------------------------------- evidence and idempotency
def test_import_is_idempotent_and_incremental(fake):
    fake.write([good("T1"), good("T2"), good("T3")])
    assert fake.sync()["inserted"] == 3
    again = fake.sync()
    assert again["status"] == "succeeded" and again["processed"] == 0   # unchanged file is skipped
    forced = fake.sync(force=True)
    assert forced["unchanged"] == 3 and forced["inserted"] == 0
    assert len(fake.versions()) == 3                                     # no duplicates
    assert fake.status().status == "ok" and fake.status().last_success_at


def test_changed_record_keeps_every_version(fake):
    fake.write([good("T1", name="Original")])
    fake.sync()
    fake.write([good("T1", name="Corrected")])
    assert fake.sync()["updated"] == 1
    v1, v2 = fake.versions("T1")
    assert (v1.version, v1.is_latest, v1.payload["name"]) == (1, False, "Original")
    assert (v2.version, v2.is_latest, v2.payload["name"]) == (2, True, "Corrected")


def test_source_evidence_cannot_be_rewritten_or_deleted(fake):
    fake.write([good("T1")])
    fake.sync()
    for stmt in (f"UPDATE source_records SET payload = '{{}}' WHERE source = '{fake.source}'",
                 f"DELETE FROM source_records WHERE source = '{fake.source}'",
                 "TRUNCATE source_records"):
        with db.session() as s:
            with pytest.raises(DBAPIError, match="permanent evidence"):
                s.execute(text(stmt))
            s.rollback()


# ---------------------------------------------------------------- validation
def test_invalid_records_are_rejected_without_leaking_values(fake):
    fake.write([good("T1"), good("T2"),
                good("T3", amount="SECRET-AMT"),
                {**good("T4"), "when": "15/01/2026"},
                {**good(""), "name": "No ID"},
                good("T1")])  # duplicate ID in the same import
    out = fake.sync()
    assert out["status"] == "succeeded" and out["inserted"] == 2 and out["rejected"] == 4
    with db.session() as s:
        rej = s.scalars(select(SyncRejection).where(SyncRejection.sync_run_id == out["run_id"])).all()
    reasons = json.dumps([r.reasons for r in rej])
    assert "amount: not an amount" in reasons and "when: not a date" in reasons and "missing record ID" in reasons
    assert "more than once" in reasons and "SECRET-AMT" not in reasons and "15/01/2026" not in reasons


def test_a_mostly_invalid_batch_is_refused_whole(fake):
    fake.write([good(f"T{i}") for i in range(8)] + [good(f"T{i}", amount="??") for i in range(8, 12)])
    out = fake.sync()
    assert out["status"] == "failed" and "Nothing was imported" in out["error"]
    assert fake.versions() == []
    assert fake.status().status == "failed"


# ---------------------------------------------------------------- schema changes
def test_new_field_blocks_import_until_accepted(fake, signed_in):
    fake.write([good("T1")])
    fake.sync()
    fake.write([good("T2") | {"branch": "Rohini"}], columns=COLS + ["branch"])
    blocked = fake.sync()
    assert blocked["status"] == "schema_blocked" and "new branch" in blocked["error"]
    assert [v.source_ref for v in fake.versions()] == ["T1"]          # nothing from the changed file
    st = fake.status()
    assert st.status == "schema_changed" and st.pending_schema["acceptable"] is True

    client, csrf = signed_in("admin")
    r = client.post(f"/api/admin/sources/{fake.source}/accept-schema", headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200, r.text
    assert fake.status().accepted_fields == ["branch"]
    assert fake.sync()["inserted"] == 1
    v = fake.versions("T2")[0]
    assert v.payload["branch"] == "Rohini" and "branch" not in v.normalized   # raw kept, engine view unchanged


def test_missing_required_field_cannot_be_accepted(fake, signed_in):
    fake.write([good("T1")])
    fake.sync()
    fake.write([good("T2")], columns=["ref", "name", "when"])          # 'amount' disappeared
    assert fake.sync()["status"] == "schema_blocked"
    assert fake.status().pending_schema == fake.status().pending_schema | {"missing": ["amount"], "acceptable": False}
    client, csrf = signed_in("admin")
    r = client.post(f"/api/admin/sources/{fake.source}/accept-schema", headers={"X-CSRF-Token": csrf})
    assert r.status_code == 409 and "amount" in r.json()["detail"]


# ---------------------------------------------------------------- API connector: retries and incremental
@pytest.fixture
def api_source(database, monkeypatch):
    """A throwaway API source whose HTTP responses the test controls."""
    name = "A" + uuid.uuid4().hex[:8].upper()
    state = {"fail": 0, "records": [], "requests": []}

    def handler(req: httpx.Request):
        state["requests"].append(req)
        if state["fail"]:
            state["fail"] -= 1
            return httpx.Response(503)
        return httpx.Response(200, json={"records": state["records"], "next_page_token": None})

    def factory(spec, cfg):
        return HttpJsonConnector(spec, cfg, transport=httpx.MockTransport(handler),
                                 retry=RetryPolicy(attempts=2, sleep=lambda s: None))

    registry.register(registry.SourceSpec(source=name, title=f"API {name}",
                                          schema=SourceSchema(name, key="ref", fields=SCHEMA_FIELDS),
                                          feeds=None, permissions="none (test)", factory=factory))
    monkeypatch.setenv(f"PC_{name}_CONNECTOR", "api")
    monkeypatch.setenv(f"PC_{name}_API_BASE_URL", "https://feed.example.test")
    monkeypatch.setenv(f"PC_{name}_API_TOKEN", "test-token")
    monkeypatch.setenv(f"PC_{name}_API_AUTHORIZATION_REF", "TEST-AGREEMENT-1")
    monkeypatch.setenv(f"PC_{name}_API_REQUESTS_PER_MINUTE", "60000")   # keep tests fast
    state["name"] = name
    yield state
    registry.unregister(name)


def item(ref, ts, **kw):
    return {"id": ref, "updated_at": ts, "fields": good(ref, **kw)}


def test_failed_sync_queues_a_retry_that_the_worker_completes(api_source):
    name = api_source["name"]
    api_source["fail"], api_source["records"] = 99, [item("T1", "2026-12-01T10:00:00Z")]
    first = sync.run_sync(name)
    assert first["status"] == "failed" and "503" in first["error"]
    with db.session() as s:
        st = s.get(SourceStatus, name)
        retry = s.scalars(select(SyncRun).where(SyncRun.source == name, SyncRun.status == "queued")).one()
        assert st.status == "failed" and st.consecutive_failures == 1
        assert retry.trigger == "retry" and retry.attempt == 2
        assert retry.next_attempt_at > datetime.now(timezone.utc)      # backoff, not immediate
        s.execute(update(SyncRun).where(SyncRun.id == retry.id).values(next_attempt_at=func.now()))
        s.commit()
        retry_id = retry.id
    api_source["fail"] = 0
    sync.worker(once=True)
    with db.session() as s:
        assert s.get(SyncRun, retry_id).status == "succeeded"
        assert s.get(SourceStatus, name).status == "ok"
        assert s.scalar(select(func.count()).select_from(SourceRecord).where(SourceRecord.source == name)) == 1


def test_incremental_api_sync_resumes_from_stored_cursor(api_source):
    name = api_source["name"]
    api_source["records"] = [item("T1", "2026-12-01T10:00:00Z"), item("T2", "2026-12-02T10:00:00Z")]
    assert sync.run_sync(name)["inserted"] == 2
    assert "updated_since" not in api_source["requests"][-1].url.params
    api_source["records"] = [item("T2", "2026-12-03T10:00:00Z", name="Changed")]
    out = sync.run_sync(name)
    assert out["updated"] == 1
    assert api_source["requests"][-1].url.params["updated_since"].startswith("2026-12-02T10:00:00")
    with db.session() as s:
        assert s.get(SourceStatus, name).data_as_of.isoformat().startswith("2026-12-03")


def test_disabled_and_unconfigured_sources_are_skipped(api_source, monkeypatch):
    name = api_source["name"]
    monkeypatch.delenv(f"PC_{name}_API_BASE_URL")
    out = sync.run_sync(name)
    assert out["status"] == "skipped" and "not configured" in out["error"]
    with db.session() as s:
        assert s.get(SourceStatus, name).status == "not_configured"
    monkeypatch.setenv(f"PC_{name}_CONNECTOR", "disabled")
    assert sync.run_sync(name)["status"] == "skipped"
    with db.session() as s:
        assert s.get(SourceStatus, name).status == "disabled"


def test_one_sync_per_source_at_a_time(fake):
    fake.write([good("T1")])
    with db.session() as holder:
        holder.execute(text("SELECT pg_advisory_lock(:k)"), {"k": sync._lock_key(fake.source)})
        try:
            out = fake.sync()
        finally:
            holder.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": sync._lock_key(fake.source)})
    assert out["status"] == "skipped" and "Another sync" in out["error"]
    assert fake.versions() == []


# ---------------------------------------------------------------- admin API and dashboard data
def test_admin_can_see_and_queue_syncs(signed_in):
    client, csrf = signed_in("admin")
    data = client.get("/api/admin/sources").json()
    by = {s["source"]: s for s in data["sources"]}
    assert {"DORIS", "DLRC", "CERSAI", "MCA21"} <= set(by)
    assert by["DORIS"]["status"] == "ok" and by["DORIS"]["records"] > 0 and by["DORIS"]["last_success_at"]
    assert by["DORIS"]["permissions"] and by["DORIS"]["connector"]["kind"] == "csv"

    assert client.post("/api/admin/sources/DORIS/sync", json={}).status_code == 403          # no CSRF
    r = client.post("/api/admin/sources/DORIS/sync", json={}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 202
    assert client.post("/api/admin/sources/DORIS/sync", json={}, headers={"X-CSRF-Token": csrf}).status_code == 409
    assert client.post("/api/admin/sources/NOPE/sync", json={}, headers={"X-CSRF-Token": csrf}).status_code == 404
    sync.worker(once=True)
    with db.session() as s:
        assert s.get(SyncRun, r.json()["run_id"]).status == "succeeded"
        assert s.scalar(select(AuditEntry).where(AuditEntry.action == "sync_queued", AuditEntry.query == "DORIS"))


@pytest.mark.parametrize("role", ["citizen", "bank", "official"])
def test_only_admins_manage_sources(signed_in, role):
    client, csrf = signed_in(role)
    assert client.get("/api/admin/sources").status_code == 403
    assert client.post("/api/admin/sources/DORIS/sync", json={}, headers={"X-CSRF-Token": csrf}).status_code == 403


def test_reports_show_source_freshness(signed_in):
    client, _ = signed_in("bank")
    pid = client.get("/api/search", params={"q": "Bawana 45//12", "purpose": "loan"}).json()["results"][0]["pid"]
    fresh = client.get(f"/api/property/{pid}", params={"purpose": "loan"}).json()["freshness"]
    assert set(fresh) == {"DORIS", "DLRC", "CERSAI", "MCA21"}
    assert all(f["last_success_at"] for f in fresh.values())


# ---------------------------------------------------------------- extensibility
def test_a_new_source_feeds_the_engine_without_engine_changes(tmp_path, signed_in):
    """Register a second deed source that feeds DORIS-type records; its deed becomes searchable."""
    (tmp_path / "sources").mkdir()
    spec = registry.register(registry.SourceSpec(source="DORISX", title="Second deed feed (test)",
                                                 schema=DORIS_SCHEMA, feeds="DORIS", csv_file="dorisx.csv"))
    try:
        with open(tmp_path / "sources" / "dorisx.csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(DORIS_SCHEMA.columns))
            w.writeheader()
            w.writerow({"registration_no": "2025/SR-IX/1/999001", "sro_office": "Sub-Registrar IX (South East)",
                        "registration_date": "02/01/2025", "deed_type": "Sale Deed", "first_party": "Test Seller",
                        "second_party": "Test Buyer", "consideration_inr": "5000000",
                        "property_description": "Z-777, Test Nagar Sector 99, New Delhi 110099"})
        out = sync.run_sync(spec.source, data_dir=tmp_path, force_kind="csv")
        assert out["inserted"] == 1
        client, _ = signed_in("citizen")
        hits = client.get("/api/search", params={"q": "Z-777 Test Nagar Sector 99", "purpose": "purchase"}).json()
        assert len(hits["results"]) == 1 and hits["results"][0]["owners"] == ["Test Buyer"]
    finally:
        registry.unregister("DORISX")
