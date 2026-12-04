"""
OCR for scanned deeds: Tesseract, run locally (Apache-2.0). Nothing leaves the server.

Tesseract is a system program, not a Python package. If it isn't installed the provider reports
itself unavailable rather than failing silently. Hindi needs the `hin` language data
(Homebrew: `brew install tesseract tesseract-lang`; Debian/Ubuntu: `apt install tesseract-ocr
tesseract-ocr-hin`).
"""
import shutil
import subprocess
from pathlib import Path

from .base import Provider, ProviderInfo, ProviderUnavailable


class TesseractLocalOCR(Provider):
    info = ProviderInfo(name="tesseract_local", kind="ocr", location="local",
                        licence="Apache-2.0 (Tesseract)", cost="free (open source)", data_leaves_server=False,
                        notes="Accuracy on old, low-quality scans varies; results feed review, not decisions.")

    def __init__(self, config: dict | None = None, runner=subprocess.run):
        config = config or {}
        self.languages = config.get("languages") or "hin+eng"
        self.binary = config.get("tesseract_path") or shutil.which("tesseract") or ""
        self.timeout = int(config.get("timeout_seconds", 120))
        self._run = runner

    def available(self) -> tuple[bool, str]:
        if not self.binary or not Path(self.binary).exists():
            return False, "Tesseract is not installed on this server."
        try:
            out = self._run([self.binary, "--list-langs"], capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            return False, "Tesseract is installed but couldn't be run."
        have = set(out.stdout.split()) | set(out.stderr.split())
        missing = [lang for lang in self.languages.split("+") if lang not in have]
        if missing:
            return False, f"Tesseract language data missing: {', '.join(missing)}."
        return True, f"ready ({self.languages})"

    def image_to_text(self, image_path: str | Path) -> str:
        ok, why = self.available()
        if not ok:
            raise ProviderUnavailable(why)
        try:
            res = self._run([self.binary, str(image_path), "stdout", "-l", self.languages],
                            capture_output=True, text=True, timeout=self.timeout)
        except subprocess.TimeoutExpired:
            raise ProviderUnavailable("OCR timed out.") from None
        if res.returncode != 0:
            raise ProviderUnavailable("Tesseract couldn't read this image.")  # stderr may contain paths
        return res.stdout


class NoOCR(Provider):
    info = ProviderInfo(name="none", kind="ocr", location="local", licence="n/a", cost="free",
                        data_leaves_server=False, notes="OCR is switched off.")

    def __init__(self, config: dict | None = None):
        pass

    def available(self) -> tuple[bool, str]:
        return False, "OCR is switched off in config."

    def image_to_text(self, image_path) -> str:
        raise ProviderUnavailable("OCR is switched off in config.")
