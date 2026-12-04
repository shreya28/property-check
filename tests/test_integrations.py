"""Central config, modes, quotas, costs, rate limits, privacy guard and local processing providers."""
import csv
import subprocess
import uuid
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from property_check import db, sync
from property_check.connectors import ConfigError, RetryPolicy, registry
from property_check.connectors.base import CostNotApprovedError
from property_check.connectors.doris import SCHEMA as DORIS_SCHEMA
from property_check.connectors.http_connector import HttpJsonConnector
from property_check.connectors.schemas import Field, SourceSchema
from property_check.integrations import IntegrationConfigError, load_file, processing_config, source_integration
from property_check.models import ApiUsage, SourceStatus
from property_check.processing import (PrivacyError, ProviderInfo, ProviderUnavailable, check_privacy, get_provider,
                                       prepare_row, register_provider)
from property_check.processing.base import Provider
from property_check.processing.documents import PypdfLocalText
from property_check.processing.ocr import TesseractLocalOCR
from property_check.usage import RateLimiter

FIELDS = (Field("ref", "pattern", pattern=r"T\d+"), Field("name"), Field("amount", "amount"),
          Field("when", "date", fmt="%Y-%m-%d"))


# ---------------------------------------------------------------- central configuration
def test_repo_config_keeps_every_registry_on_csv_and_free():
    data = load_file()
    for src in ("DORIS", "DLRC", "CERSAI", "MCA21"):
        si = source_integration(src, {}, data)
        assert si.mode == "csv" and not si.authorization_ref and not si.base_url
        assert not si.limits.is_paid and not si.limits.paid_usage_approved
    assert processing_config("ocr", {}, data)["provider"] == "tesseract_local"


def test_environment_overrides_the_file():
    si = source_integration("DORIS", {"PC_DORIS_CONNECTOR": "disabled", "PC_DORIS_API_MONTHLY_CALL_LIMIT": "5"})
    assert si.mode == "disabled" and si.limits.monthly_call_limit == 5
    with pytest.raises(IntegrationConfigError):
        source_integration("DORIS", {"PC_DORIS_CONNECTOR": "scrape"})
    with pytest.raises(IntegrationConfigError):
        source_integration("DORIS", {"PC_DORIS_API_MONTHLY_BUDGET_INR": "-1"})


@pytest.mark.parametrize("toml", [
    '[sources.DORIS]\napi_token = "abc"\n',
    '[sources.DORIS]\npassword = "abc"\n',
    '[sources.DORIS]\nbase_url = "Bearer abcdefgh"\n',
])
def test_config_file_refuses_secrets(tmp_path, toml):
    f = tmp_path / "integrations.toml"
    f.write_text(toml)
    with pytest.raises(IntegrationConfigError, match="credential"):
        load_file(f)


def test_token_env_names_are_allowed(tmp_path):
    f = tmp_path / "integrations.toml"
    f.write_text('[sources.DORIS]\ntoken_env = "PC_DORIS_API_TOKEN"\n')
    assert load_file(f)["sources"]["DORIS"]["token_env"] == "PC_DORIS_API_TOKEN"


# ---------------------------------------------------------------- authorised API mode and costs
SPEC = registry.SourceSpec(source="TCOST", title="t", schema=SourceSchema("TCOST", key="ref", fields=FIELDS), feeds=None)
API = {"PC_TCOST_CONNECTOR": "api", "PC_TCOST_API_BASE_URL": "https://feed.example.test", "PC_TCOST_API_AUTH": "none"}


def test_api_mode_needs_an_authorization_reference():
    with pytest.raises(ConfigError, match="authorization_ref"):
        HttpJsonConnector(SPEC, registry.config_for(SPEC, API)).check()
    HttpJsonConnector(SPEC, registry.config_for(SPEC, API | {"PC_TCOST_API_AUTHORIZATION_REF": "MoU-1"})).check()


@pytest.mark.parametrize("extra,ok", [
    ({"PC_TCOST_API_COST_PER_CALL_INR": "2"}, False),                                          # not approved
    ({"PC_TCOST_API_COST_PER_CALL_INR": "2", "PC_TCOST_API_PAID_USAGE_APPROVED": "true"}, False),  # who/when missing
    ({"PC_TCOST_API_COST_PER_CALL_INR": "2", "PC_TCOST_API_PAID_USAGE_APPROVED": "true",
      "PC_TCOST_API_APPROVED_BY": "Finance", "PC_TCOST_API_APPROVED_ON": "2026-12-04"}, False),   # no budget
    ({"PC_TCOST_API_COST_PER_CALL_INR": "2", "PC_TCOST_API_PAID_USAGE_APPROVED": "true",
      "PC_TCOST_API_APPROVED_BY": "Finance", "PC_TCOST_API_APPROVED_ON": "2026-12-04",
      "PC_TCOST_API_MONTHLY_BUDGET_INR": "500"}, True),
])
def test_paid_usage_needs_explicit_approval_and_budget(extra, ok):
    conn = HttpJsonConnector(SPEC, registry.config_for(SPEC, API | {"PC_TCOST_API_AUTHORIZATION_REF": "MoU-1"} | extra))
    if ok:
        conn.check()
    else:
        with pytest.raises(CostNotApprovedError):
            conn.check()


def test_rate_limiter_spaces_calls():
    t, slept = [0.0], []
    rl = RateLimiter(60, clock=lambda: t[0], sleep=lambda s: (slept.append(s), t.__setitem__(0, t[0] + s)))
    rl.wait()
    rl.wait()
    t[0] += 0.25
    rl.wait()
    assert slept == [1.0, 0.75]


# ---------------------------------------------------------------- quotas and costs against the database
@pytest.fixture
def metered(database, monkeypatch):
    """An API source with three pages of results, and a counter of HTTP requests actually sent."""
    name = "Q" + uuid.uuid4().hex[:8].upper()
    state = {"requests": 0}

    def handler(req: httpx.Request):
        state["requests"] += 1
        tok = req.url.params.get("page_token")
        n = int(tok) if tok else 1
        rec = {"id": f"T{n}", "updated_at": f"2026-12-0{n}T10:00:00Z",
               "fields": {"ref": f"T{n}", "name": "A", "amount": "100", "when": "2026-01-01"}}
        return httpx.Response(200, json={"records": [rec], "next_page_token": str(n + 1) if n < 3 else None})

    registry.register(registry.SourceSpec(
        source=name, title=name, schema=SourceSchema(name, key="ref", fields=FIELDS), feeds=None,
        factory=lambda spec, cfg: HttpJsonConnector(spec, cfg, transport=httpx.MockTransport(handler),
                                                    retry=RetryPolicy(attempts=1, sleep=lambda s: None))))
    for k, v in {"CONNECTOR": "api", "API_BASE_URL": "https://feed.example.test", "API_AUTH": "none",
                 "API_AUTHORIZATION_REF": "TEST-AGREEMENT", "API_REQUESTS_PER_MINUTE": "60000"}.items():
        monkeypatch.setenv(f"PC_{name}_{k}", v)

    def env(**kv):
        for k, v in kv.items():
            monkeypatch.setenv(f"PC_{name}_{k}", str(v))

    def usage():
        with db.session() as s:
            return s.scalar(select(ApiUsage).where(ApiUsage.provider == name))

    def status():
        with db.session() as s:
            return s.get(SourceStatus, name).status

    state.update(name=name, env=env, usage=usage, status=status)
    yield state
    registry.unregister(name)


def test_usage_is_counted(metered):
    out = sync.run_sync(metered["name"])
    assert out["status"] == "succeeded" and out["inserted"] == 3
    u = metered["usage"]()
    assert (u.calls, u.records, u.failed_calls, u.cost_paise) == (3, 3, 0, 0)


def test_monthly_call_limit_stops_calls_before_they_are_made(metered):
    metered["env"](API_MONTHLY_CALL_LIMIT=2)
    out = sync.run_sync(metered["name"])
    assert out["status"] == "failed" and "call limit" in out["error"]
    assert metered["requests"] == 2                     # the third request was never sent
    u = metered["usage"]()
    assert (u.calls, u.blocked_calls) == (2, 1)
    assert metered["status"]() == "quota_exceeded"
    assert sync.run_sync(metered["name"])["status"] == "failed" and metered["requests"] == 2   # still blocked


def test_budget_stops_paid_calls(metered):
    metered["env"](API_COST_PER_CALL_INR="1.50", API_PAID_USAGE_APPROVED="true", API_APPROVED_BY="Finance (test)",
                   API_APPROVED_ON="2026-12-04", API_MONTHLY_BUDGET_INR="2")
    out = sync.run_sync(metered["name"])
    assert out["status"] == "failed" and "budget" in out["error"]
    assert metered["requests"] == 1 and metered["usage"]().cost_paise == 150
    with db.session() as s:
        from property_check.usage import summary
        lim = registry.config_for(registry.get(metered["name"])).limits
        assert summary(s, metered["name"], lim)["budget_pct"] == 75.0


def test_unapproved_paid_source_makes_no_calls(metered):
    metered["env"](API_COST_PER_CALL_INR="5")
    out = sync.run_sync(metered["name"])
    assert out["status"] == "skipped" and "not approved" in out["error"]
    assert metered["requests"] == 0


@pytest.mark.parametrize("change", [
    {"CONNECTOR": "disabled"},
    {"CONNECTOR": "csv"},
    {"API_AUTHORIZATION_REF": ""},
    {"API_BASE_URL": ""},
])
def test_no_api_call_unless_authorised_api_mode(metered, change, monkeypatch):
    for k, v in change.items():
        if v:
            monkeypatch.setenv(f"PC_{metered['name']}_{k}", v)
        else:
            monkeypatch.delenv(f"PC_{metered['name']}_{k}")
    sync.run_sync(metered["name"])
    assert metered["requests"] == 0


# ---------------------------------------------------------------- privacy guard
class _ExternalOCR(Provider):
    info = ProviderInfo(name="cloud_ocr_test", kind="ocr", location="external", licence="proprietary",
                        cost="paid", data_leaves_server=True)

    def __init__(self, config=None):
        pass


def test_external_provider_needs_a_privacy_review():
    register_provider("ocr", "cloud_ocr_test", _ExternalOCR)
    with pytest.raises(PrivacyError):
        get_provider("ocr", "property_document", {"provider": "cloud_ocr_test"})
    with pytest.raises(PrivacyError):
        get_provider("ocr", "personal", {"provider": "cloud_ocr_test",
                                         "privacy_review": {"approved": True, "reference": "PR-1",
                                                            "approved_on": "2026-12-04",
                                                            "approved_data_classes": ["property_document"]}})
    assert get_provider("ocr", "public", {"provider": "cloud_ocr_test"})
    assert get_provider("ocr", "personal", {"provider": "cloud_ocr_test",
                                            "privacy_review": {"approved": True, "reference": "PR-1",
                                                               "approved_on": "2026-12-04",
                                                               "approved_data_classes": ["personal"]}})


def test_local_providers_pass_the_privacy_guard():
    for kind in ("transliteration", "ocr", "document_text"):
        p = get_provider(kind, "property_document", {})
        assert not p.info.data_leaves_server and p.info.location == "local"
        check_privacy(p.info, "personal", {})


# ---------------------------------------------------------------- local processing providers
@pytest.mark.parametrize("hindi,latin", [
    ("राजेश कुमार शर्मा", "Rajesh Kumar Sharma"),
    ("सुनीता देवी", "Sunita Devi"),
])
def test_transliteration(hindi, latin):
    assert prepare_row("DLRC", {"owner_name": hindi})["owner_name"] == latin


def test_latin_rows_pass_through_untouched():
    row = {"owner_name": "Rajesh Kumar Sharma", "village": "Bawana"}
    assert prepare_row("DLRC", row) is row


def test_ocr_reports_when_tesseract_is_missing():
    ok, why = TesseractLocalOCR({"tesseract_path": "/nonexistent/tesseract"}).available()
    assert not ok and "not installed" in why


def test_ocr_runs_locally_with_the_configured_languages(tmp_path):
    binary = tmp_path / "tesseract"
    binary.write_text("")
    calls = []

    def runner(args, **kw):
        calls.append(args)
        if "--list-langs" in args:
            return subprocess.CompletedProcess(args, 0, stdout="List of available languages:\neng\nhin\n", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="विक्रय पत्र\nSale deed", stderr="")

    ocr = TesseractLocalOCR({"tesseract_path": str(binary), "languages": "hin+eng"}, runner=runner)
    assert ocr.available() == (True, "ready (hin+eng)")
    assert "Sale deed" in ocr.image_to_text(tmp_path / "page.png")
    assert calls[-1][-2:] == ["-l", "hin+eng"]
    missing = TesseractLocalOCR({"tesseract_path": str(binary), "languages": "hin+eng+pan"}, runner=runner)
    assert missing.available()[0] is False


def _pdf(text: str | None) -> bytes:
    """A minimal one-page PDF; text=None makes a page with no text (like a scan without OCR)."""
    content = f"BT /F1 12 Tf 20 100 Td ({text}) Tj ET".encode() if text else b""
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 144] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + o + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def test_pdf_text_is_extracted_locally(tmp_path):
    f = tmp_path / "deed.pdf"
    f.write_bytes(_pdf("Sale Deed 2024/SR-XI/1/001280"))
    doc = PypdfLocalText(ocr=None).extract(f)
    assert "2024/SR-XI/1/001280" in doc.text and doc.unreadable_pages == []


def test_scanned_pages_are_reported_when_ocr_is_unavailable(tmp_path):
    f = tmp_path / "scan.pdf"
    f.write_bytes(_pdf(None))
    no_ocr = PypdfLocalText(ocr=TesseractLocalOCR({"tesseract_path": "/nonexistent"})).extract(f)
    assert no_ocr.unreadable_pages == [1] and no_ocr.text == ""


def test_scanned_page_images_go_to_ocr():
    class FakeOCR:
        def image_to_text(self, path):
            return f"text from {path.suffix}"

    page = SimpleNamespace(images=[SimpleNamespace(name="img0.jpg", data=b"\xff\xd8fake")])
    out = SimpleNamespace(ocr_pages=[], unreadable_pages=[])
    assert PypdfLocalText(ocr=FakeOCR())._ocr_page(page, 1, out) == "text from .jpg"
    assert out.ocr_pages == [1]


# ---------------------------------------------------------------- Devanagari records reach matching
def test_devanagari_deed_is_searchable_by_latin_name(tmp_path, signed_in):
    (tmp_path / "sources").mkdir()
    spec = registry.register(registry.SourceSpec(source="DORISH", title="Hindi deed feed (test)",
                                                 schema=DORIS_SCHEMA, feeds="DORIS", csv_file="dorish.csv"))
    try:
        with open(tmp_path / "sources" / "dorish.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(DORIS_SCHEMA.columns))
            w.writeheader()
            w.writerow({"registration_no": "2025/SR-IX/1/999101", "sro_office": "Sub-Registrar IX",
                        "registration_date": "03/01/2025", "deed_type": "Sale Deed", "first_party": "रमेश वर्मा",
                        "second_party": "मीरा जोशी", "consideration_inr": "4500000",
                        "property_description": "Q-808, Test Vihar Sector 77, New Delhi 110077"})
        assert sync.run_sync(spec.source, data_dir=tmp_path, force_kind="csv")["inserted"] == 1
        client, _ = signed_in("bank")
        hits = client.get("/api/search", params={"q": "Meera Joshi", "purpose": "loan"}).json()["results"]
        assert any("Q-808" in h["address"] for h in hits)
        with db.session() as s:
            from property_check.models import SourceRecord
            raw = s.scalar(select(SourceRecord.payload).where(SourceRecord.source == "DORISH"))
        assert raw["second_party"] == "मीरा जोशी"          # the evidence keeps the original script
    finally:
        registry.unregister("DORISH")


def test_admin_overview_lists_processing_providers(signed_in):
    client, _ = signed_in("admin")
    proc = {p["kind"]: p for p in client.get("/api/admin/sources").json()["processing"]}
    assert set(proc) == {"transliteration", "ocr", "document_text"}
    assert all(p["data_leaves_server"] is False for p in proc.values())
