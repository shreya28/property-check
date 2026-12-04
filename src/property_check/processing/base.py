"""
Processing providers (transliteration, OCR, document text) and the privacy guard.

Every provider declares where data goes. Local providers run on our own server; external
ones send data to a third party. Personal data and property documents may go to an external
provider only when config records an approved privacy review for that provider and data class.
No external provider is registered today: every default is open-source and runs locally.
"""
from dataclasses import dataclass

DATA_CLASSES = ("public", "personal", "property_document")   # personal: names, owners, borrowers


class PrivacyError(PermissionError):
    """Refused: this would send personal data or property documents somewhere not approved."""


class ProviderUnavailable(RuntimeError):
    """The provider's software isn't installed or configured on this server."""


@dataclass(frozen=True)
class ProviderInfo:
    name: str
    kind: str                    # transliteration | ocr | document_text
    location: str                # local | external
    licence: str
    cost: str                    # e.g. "free (open source)"
    data_leaves_server: bool
    notes: str = ""


class Provider:
    info: ProviderInfo

    def available(self) -> tuple[bool, str]:
        return True, "ready"


def check_privacy(info: ProviderInfo, data_class: str, config: dict) -> None:
    """Raise PrivacyError unless this provider may process data of this class."""
    if data_class not in DATA_CLASSES:
        raise ValueError(f"Unknown data class {data_class!r}.")
    if not info.data_leaves_server or data_class == "public":
        return
    review = (config or {}).get("privacy_review") or {}
    allowed = review.get("approved_data_classes") or []
    if not (review.get("approved") and review.get("reference") and review.get("approved_on")
            and data_class in allowed):
        raise PrivacyError(
            f"{info.name} sends data to a third party. Sending {data_class.replace('_', ' ')} data needs an "
            "approved privacy review recorded in config (privacy_review.approved, reference, approved_on and "
            "approved_data_classes). Nothing was sent.")
