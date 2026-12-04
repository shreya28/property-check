"""
Devanagari -> Latin transliteration for matching (local, open source).

Uses indic_transliteration (MIT) to get IAST, then simplifies it the way names are usually
written in English records: the final inherent 'a' is dropped (राजेश -> rajesh, not rajesha),
diacritics are removed, and c/ch become ch/chh. The output only has to be close enough for the
matching engine's phonetic rules; it is never shown to users as the official spelling.
"""
import re
import unicodedata

from .base import Provider, ProviderInfo

DEVANAGARI = re.compile(r"[ऀ-ॿ]")
_DEVANAGARI_RUN = re.compile(r"[ऀ-ॿ]+")


def has_devanagari(text: str) -> bool:
    return bool(text) and bool(DEVANAGARI.search(text))


class IndicLocalTransliterator(Provider):
    info = ProviderInfo(name="indic_local", kind="transliteration", location="local",
                        licence="MIT (indic_transliteration)", cost="free (open source)", data_leaves_server=False,
                        notes="Devanagari to simplified Latin for matching; schwa deletion is approximate.")

    def __init__(self, config: dict | None = None):
        from indic_transliteration import sanscript
        self._sanscript = sanscript

    def available(self) -> tuple[bool, str]:
        return True, "ready"

    def _word(self, word: str) -> str:
        iast = self._sanscript.transliterate(word, self._sanscript.DEVANAGARI, self._sanscript.IAST)
        if len(iast) > 2 and iast.endswith("a") and not iast.endswith("ā"):
            iast = iast[:-1]                     # schwa deletion: राजेश = rājeśa -> rājeś
        iast = iast.replace("ch", "chh").replace("c", "ch")
        iast = iast.replace("ṛ", "ri").replace("ṃ", "n").replace("ṅ", "n").replace("ñ", "n").replace("ṇ", "n")
        iast = iast.replace("ś", "sh").replace("ṣ", "sh")
        plain = unicodedata.normalize("NFKD", iast)
        return "".join(ch for ch in plain if not unicodedata.combining(ch))

    def transliterate(self, text: str) -> str:
        if not has_devanagari(text):
            return text
        return _DEVANAGARI_RUN.sub(lambda m: self._word(m.group(0)).title(), text)


class NoTransliteration(Provider):
    info = ProviderInfo(name="none", kind="transliteration", location="local", licence="n/a", cost="free",
                        data_leaves_server=False, notes="Text is passed through unchanged.")

    def __init__(self, config: dict | None = None):
        pass

    def transliterate(self, text: str) -> str:
        return text
