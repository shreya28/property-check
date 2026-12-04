"""
Text from deed PDFs, locally: pypdf (BSD-3-Clause) for text-based pages; for scanned pages,
the page's embedded images go to the configured OCR provider. Nothing leaves the server.
"""
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .base import Provider, ProviderInfo, ProviderUnavailable


@dataclass
class DocumentText:
    pages: list[str] = field(default_factory=list)
    ocr_pages: list[int] = field(default_factory=list)          # 1-based pages read by OCR
    unreadable_pages: list[int] = field(default_factory=list)   # scanned, and OCR unavailable or failed

    @property
    def text(self) -> str:
        return "\n\n".join(self.pages)


class PypdfLocalText(Provider):
    info = ProviderInfo(name="pypdf_local", kind="document_text", location="local",
                        licence="BSD-3-Clause (pypdf)", cost="free (open source)", data_leaves_server=False,
                        notes="Scanned pages use the OCR provider when it is available.")

    def __init__(self, config: dict | None = None, ocr=None):
        self.ocr = ocr

    def extract(self, pdf_path: str | Path) -> DocumentText:
        from pypdf import PdfReader
        out = DocumentText()
        for n, page in enumerate(PdfReader(str(pdf_path)).pages, start=1):
            text = (page.extract_text() or "").strip()
            if text:
                out.pages.append(text)
                continue
            out.pages.append(self._ocr_page(page, n, out))
        return out

    def _ocr_page(self, page, n: int, out: DocumentText) -> str:
        if self.ocr is None:
            out.unreadable_pages.append(n)
            return ""
        texts = []
        try:
            with tempfile.TemporaryDirectory() as tmp:
                for i, img in enumerate(page.images):
                    path = Path(tmp) / f"p{n}-{i}{Path(img.name).suffix or '.png'}"
                    path.write_bytes(img.data)
                    texts.append(self.ocr.image_to_text(path))
        except ProviderUnavailable:
            out.unreadable_pages.append(n)
            return ""
        if not texts:
            out.unreadable_pages.append(n)
            return ""
        out.ocr_pages.append(n)
        return "\n".join(t.strip() for t in texts)


class NoDocumentText(Provider):
    info = ProviderInfo(name="none", kind="document_text", location="local", licence="n/a", cost="free",
                        data_leaves_server=False, notes="Document text extraction is switched off.")

    def __init__(self, config: dict | None = None, ocr=None):
        pass

    def available(self) -> tuple[bool, str]:
        return False, "Document text extraction is switched off in config."

    def extract(self, pdf_path) -> DocumentText:
        raise ProviderUnavailable("Document text extraction is switched off in config.")
