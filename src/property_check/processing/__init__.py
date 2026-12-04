"""
Processing provider registry. Providers are chosen in config/integrations.toml ([processing.*])
or PC_<KIND>_PROVIDER, so a provider can be swapped without touching the matching engine.

Every built-in provider is open-source and local. An external provider must declare
data_leaves_server=True; check_privacy() then blocks personal data and property documents
unless config records an approved privacy review.
"""
from functools import lru_cache

from ..integrations import processing_config
from .base import DATA_CLASSES, PrivacyError, Provider, ProviderInfo, ProviderUnavailable, check_privacy
from .documents import NoDocumentText, PypdfLocalText
from .ocr import NoOCR, TesseractLocalOCR
from .transliteration import IndicLocalTransliterator, NoTransliteration, has_devanagari

PROVIDERS: dict[str, dict[str, type[Provider]]] = {
    "transliteration": {"indic_local": IndicLocalTransliterator, "none": NoTransliteration},
    "ocr": {"tesseract_local": TesseractLocalOCR, "none": NoOCR},
    "document_text": {"pypdf_local": PypdfLocalText, "none": NoDocumentText},
}
DEFAULTS = {"transliteration": "indic_local", "ocr": "tesseract_local", "document_text": "pypdf_local"}


def register_provider(kind: str, name: str, cls: type[Provider]) -> None:
    PROVIDERS.setdefault(kind, {})[name] = cls


def get_provider(kind: str, data_class: str = "personal", config: dict | None = None) -> Provider:
    """The configured provider for `kind`, after the privacy check for `data_class`."""
    cfg = processing_config(kind) if config is None else config
    name = cfg.get("provider") or DEFAULTS[kind]
    try:
        cls = PROVIDERS[kind][name]
    except KeyError:
        raise ValueError(f"Unknown {kind} provider {name!r}. Options: {', '.join(PROVIDERS.get(kind, {}))}.") \
            from None
    check_privacy(cls.info, data_class, cfg)
    if kind == "document_text":
        return cls(cfg, ocr=get_provider("ocr", data_class))
    return cls(cfg)


@lru_cache(maxsize=1)
def _transliterator() -> Provider:
    return get_provider("transliteration", "personal")


# Fields that hold names and addresses, per engine record type.
TEXT_FIELDS = {
    "DORIS": ("first_party", "second_party", "property_description"),
    "DLRC": ("owner_name", "village"),
    "CERSAI": ("borrower_name", "secured_creditor", "asset_address"),
    "MCA21": ("company_name", "charge_holder", "property_particulars"),
}


def prepare_row(record_type: str, row: dict) -> dict:
    """Transliterate Devanagari in name and address fields before matching. Latin rows pass through."""
    fields = [f for f in TEXT_FIELDS.get(record_type, ()) if has_devanagari(row.get(f, ""))]
    if not fields:
        return row
    t = _transliterator()
    # Keep the original text, so reports can show it next to the transliteration.
    return {**row, **{f: t.transliterate(row[f]) for f in fields},
            "_original": {**row.get("_original", {}), **{f: row[f] for f in fields}}}


def overview() -> list[dict]:
    out = []
    for kind in PROVIDERS:
        cfg = processing_config(kind)
        name = cfg.get("provider") or DEFAULTS[kind]
        try:
            p = get_provider(kind, "public", cfg)
            ok, why = p.available()
            info = p.info
        except (ValueError, PrivacyError) as e:
            ok, why, info = False, str(e), None
        out.append({"kind": kind, "provider": name, "available": ok, "status": why,
                    "location": info.location if info else None, "licence": info.licence if info else None,
                    "cost": info.cost if info else None,
                    "data_leaves_server": info.data_leaves_server if info else None,
                    "notes": info.notes if info else ""})
    return out


__all__ = ["DATA_CLASSES", "PROVIDERS", "PrivacyError", "Provider", "ProviderInfo", "ProviderUnavailable",
           "check_privacy", "get_provider", "overview", "prepare_row", "register_provider"]
