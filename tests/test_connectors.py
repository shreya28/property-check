"""Connector unit tests: no database, no network (HTTP goes through httpx.MockTransport)."""
import csv
import json

import httpx
import pytest

from property_check.connectors import (AuthError, ConfigError, Connector, RetryPolicy, TransientError, registry)
from property_check.connectors.base import redact
from property_check.connectors.http_connector import HttpJsonConnector
from property_check.connectors.schemas import Field, SourceSchema

from .conftest import DATA

TOKEN = "s3cret-token-value-123"
SCHEMA = SourceSchema("TFEED", key="ref", fields=(
    Field("ref", "pattern", pattern=r"T\d+"), Field("name"), Field("amount", "amount"),
    Field("when", "date", fmt="%Y-%m-%d"), Field("note", required=False, allow_empty=True)))
SPEC = registry.SourceSpec(source="TFEED", title="Test feed", schema=SCHEMA, feeds=None)


def api_config(**extra):
    env = {"PC_TFEED_CONNECTOR": "api", "PC_TFEED_API_BASE_URL": "https://feed.example.test",
           "PC_TFEED_API_TOKEN": TOKEN, "PC_TFEED_API_AUTHORIZATION_REF": "TEST-AGREEMENT-1", **extra}
    return registry.config_for(SPEC, env), env


def connector(handler, monkeypatch, sleeps=None, **extra):
    cfg, env = api_config(**extra)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    retry = RetryPolicy(attempts=3, sleep=(sleeps.append if sleeps is not None else (lambda s: None)))
    return HttpJsonConnector(SPEC, cfg, transport=httpx.MockTransport(handler), retry=retry)


def page(records, token=None):
    return httpx.Response(200, json={"records": records, "next_page_token": token})


def rec(ref, ts, **fields):
    return {"id": ref, "updated_at": ts, "fields": {"ref": ref, "name": "A", "amount": "100", "when": "2026-01-01",
                                                    **fields}}


# ---------------------------------------------------------------- the four built-in sources
@pytest.mark.parametrize("source", ["DORIS", "DLRC", "CERSAI", "MCA21"])
def test_builtin_sources_implement_the_interface(source):
    spec = registry.get(source)
    assert spec.feeds == source and spec.permissions
    conn = registry.build_connector(spec, registry.config_for(spec, {}, data_dir=DATA))
    assert isinstance(conn, Connector) and conn.kind == "csv"
    pages = list(conn.pages(None))
    assert pages and conn.watermark and conn.data_as_of
    first = pages[0].records[0]
    assert set(conn.normalize(first)) == set(spec.schema.columns)
    invalid = {r.row_number for p in pages for r in p.records if spec.schema.validate(conn.normalize(r), p.columns)}
    with open(DATA / "answer_key" / "matches.csv", newline="", encoding="utf-8") as f:
        planted = {int(t["row_number"]) for t in csv.DictReader(f)
                   if t["source"] == source and t["expected_status"] == "rejected"}
    assert invalid == planted  # only the deliberately broken demo records fail validation
    assert list(conn.pages(conn.watermark)) == []  # unchanged file: nothing to read


@pytest.mark.parametrize("source", ["DORIS", "DLRC", "CERSAI", "MCA21"])
def test_api_mode_stays_disabled_until_configured(source):
    spec = registry.get(source)
    cfg = registry.config_for(spec, {f"PC_{source}_CONNECTOR": "api"})
    assert cfg.kind == "api" and not cfg.enabled
    assert registry.build_connector(spec, cfg) is None


def test_api_config_problems_are_reported(monkeypatch):
    monkeypatch.delenv("PC_TFEED_API_TOKEN", raising=False)
    cfg = registry.config_for(SPEC, {"PC_TFEED_CONNECTOR": "api", "PC_TFEED_API_BASE_URL": "https://x.test",
                                     "PC_TFEED_API_AUTHORIZATION_REF": "TEST-1"})
    with pytest.raises(ConfigError, match="PC_TFEED_API_TOKEN"):
        HttpJsonConnector(SPEC, cfg).check()
    insecure = registry.config_for(SPEC, {"PC_TFEED_CONNECTOR": "api", "PC_TFEED_API_BASE_URL": "http://x.test",
                                          "PC_TFEED_API_AUTH": "none", "PC_TFEED_API_AUTHORIZATION_REF": "TEST-1"})
    with pytest.raises(ConfigError, match="https"):
        HttpJsonConnector(SPEC, insecure).check()
    with pytest.raises(ConfigError, match="not valid JSON"):
        registry.config_for(SPEC, {"PC_TFEED_CONNECTOR": "api", "PC_TFEED_API_FIELD_MAP": "{nope"})


def test_secrets_never_appear_in_public_config(monkeypatch):
    cfg, env = api_config()
    monkeypatch.setenv("PC_TFEED_API_TOKEN", TOKEN)
    public = json.dumps(cfg.public())
    assert TOKEN not in public and '"secret_set": true' in public


# ---------------------------------------------------------------- validation and schema
def test_validation_names_fields_but_never_values():
    spec = registry.get("DORIS")
    row = {c: "x" for c in spec.schema.columns} | {
        "registration_no": "2024/SR-XI/1/000001", "registration_date": "31-31-2024",
        "consideration_inr": "SECRET-AMOUNT", "first_party": ""}
    reasons = spec.schema.validate(row)
    joined = " ".join(reasons)
    assert "registration_date" in joined and "consideration_inr" in joined and "first_party" in joined
    assert "SECRET-AMOUNT" not in joined and "31-31-2024" not in joined


def test_schema_diff():
    d = SCHEMA.diff(["ref", "name", "when", "extra"])
    assert d.missing == ["amount"] and d.unexpected == ["extra"]
    assert SCHEMA.diff(["ref", "name", "amount", "when"]).missing == []  # optional 'note' may be absent


# ---------------------------------------------------------------- HTTP adapter
def test_pagination_incremental_cursor_and_auth_header(monkeypatch):
    seen = []

    def handler(req: httpx.Request):
        seen.append(req)
        if req.url.params.get("page_token") == "p2":
            return page([rec("T3", "2026-12-02T09:00:00Z")])
        return page([rec("T1", "2026-12-01T10:00:00Z"), rec("T2", "2026-12-01T11:00:00Z")], token="p2")

    conn = connector(handler, monkeypatch)
    refs = [r.ref for p in conn.pages(None) for r in p.records]
    assert refs == ["T1", "T2", "T3"]
    assert "updated_since" not in seen[0].url.params and seen[1].url.params["page_token"] == "p2"
    assert seen[0].headers["Authorization"] == f"Bearer {TOKEN}"
    assert conn.watermark.startswith("2026-12-02T09:00:00")

    seen.clear()
    conn2 = connector(handler, monkeypatch)
    list(conn2.pages(conn.watermark))
    assert seen[0].url.params["updated_since"] == conn.watermark


def test_field_mapping(monkeypatch):
    def handler(req):
        return page([{"id": "T9", "fields": {"RefNo": "T9", "Name": "B", "Amt": "5", "Dt": "2026-02-02"}}])

    conn = connector(handler, monkeypatch,
                     PC_TFEED_API_FIELD_MAP=json.dumps({"RefNo": "ref", "Name": "name", "Amt": "amount", "Dt": "when"}))
    p = next(conn.pages(None))
    assert p.columns == {"ref", "name", "amount", "when"}
    assert conn.normalize(p.records[0]) == {"ref": "T9", "name": "B", "amount": "5", "when": "2026-02-02", "note": ""}


def test_transient_errors_are_retried_with_backoff(monkeypatch):
    calls, sleeps = [], []

    def handler(req):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(503)
        if len(calls) == 2:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return page([rec("T1", "2026-12-01T10:00:00Z")])

    conn = connector(handler, monkeypatch, sleeps=sleeps)
    assert [r.ref for p in conn.pages(None) for r in p.records] == ["T1"]
    assert len(calls) == 3 and len(sleeps) == 2 and sleeps[1] == 7


def test_gives_up_after_retries(monkeypatch):
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(500)

    with pytest.raises(TransientError):
        list(connector(handler, monkeypatch).pages(None))
    assert len(calls) == 3


def test_auth_failure_is_not_retried_and_token_is_redacted(monkeypatch):
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(401, text=f"bad token {TOKEN}")

    with pytest.raises(AuthError) as e:
        list(connector(handler, monkeypatch).pages(None))
    assert len(calls) == 1 and TOKEN not in str(e.value)


def test_malformed_responses_are_errors_not_crashes(monkeypatch):
    with pytest.raises(Exception, match="feed contract"):
        list(connector(lambda r: httpx.Response(200, json={"rows": []}), monkeypatch).pages(None))
    with pytest.raises(Exception, match="not valid JSON"):
        list(connector(lambda r: httpx.Response(200, text="<html>"), monkeypatch).pages(None))


def test_redact_strips_query_strings_and_secrets():
    out = redact(f"GET https://api.test/x?token={TOKEN}&q=Ram failed with {TOKEN}", [TOKEN])
    assert TOKEN not in out and "Ram" not in out


def test_registry_rules():
    with pytest.raises(ValueError):
        registry.register(registry.SourceSpec(source="bad name", title="", schema=SCHEMA, feeds=None))
    with pytest.raises(ValueError):
        registry.register(registry.SourceSpec(source="OK1", title="", schema=SCHEMA, feeds="NOT_A_TYPE"))
    with pytest.raises(KeyError):
        registry.get("NOPE")
