"""
Normalisation and fuzzy-comparison helpers for the matching engine.

Everything here is pure functions over strings, so each rule can be unit-tested
on its own. Standard library only.
"""
import re
from datetime import datetime
from difflib import SequenceMatcher

# ------------------------------------------------------------------ generic
def sim(a, b):
    """Character-level similarity in [0, 1]."""
    return SequenceMatcher(None, a, b).ratio() if a and b else 0.0


def jaccard(a, b):
    return len(a & b) / len(a | b) if a and b else 0.0


def parse_date(s, fmt):
    s = (s or "").strip()
    return datetime.strptime(s, fmt).date() if s else None


def parse_amount(s):
    digits = re.sub(r"[^\d]", "", str(s or ""))
    return int(digits) if digits else None


def inr(n):
    """Format an amount the Indian way: 45,00,000."""
    if n is None:
        return "-"
    s = str(int(n))
    if len(s) <= 3:
        return s
    head, tail, groups = s[:-3], s[-3:], []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return ",".join(groups) + "," + tail


# ------------------------------------------------------------------ addresses
PIN_RE = re.compile(r"\b(110\d{3})\b")
PLOT_RE = re.compile(r"\b(?:PLOT\s*(?:NO\.?)?\s*|P\s*-\s*)(\d+)\b")
HOUSE_RE = re.compile(r"\b(?:H\.?\s*NO\.?\s*|HOUSE\s+NO\.?\s*|FLAT\s+)?([A-Z])\s*[-/ ]\s*(\d+)\b")
KHASRA_RE = re.compile(r"\b(?:KHASRA|KH\.?)\s*NO\.?\s*(\d+)\s*/{1,2}\s*(\d+)")
VILLAGE_RE = re.compile(r"\b(?:REVENUE ESTATE OF VILLAGE|VILLAGE|VILL\.?)\s+([A-Z]+)")
PARTIAL_RE = re.compile(r"\bOUT OF KHASRA\b|\bMIN\b|^PLOT\b")
DISTRICT_DELHI_RE = re.compile(
    r"\b(?:(?:NORTH|SOUTH)\s+(?:EAST|WEST)|NORTH|SOUTH|EAST|WEST|CENTRAL|SHAHDARA|NEW)\s+DELHI\b")
SECTOR_RE = re.compile(r"\bSEC(?:TOR)?\s*[-.]?\s*(?=[0-9A-Z]{1,3}\b)")
PHASE_RE = re.compile(r"\bPH(?:ASE)?\s*[-.]?\s*(?=[0-9IVX]{1,4}\b)")
MCA_PREFIX_RE = re.compile(r"^EQUITABLE MORTGAGE OF IMMOVABLE PROPERTY AT\s*")
ROMAN = {"I": "1", "II": "2", "III": "3", "IV": "4", "V": "5"}
ADDRESS_NOISE = {"DELHI", "PIN", "NO", "H", "HOUSE", "FLAT", "AND", "THE", "OF", "AT"}


def norm_khasra(s):
    m = re.search(r"(\d+)\s*/{1,2}\s*(\d+)", s or "")
    return f"{int(m.group(1))}//{int(m.group(2))}" if m else None


def locality_tokens(s):
    """'Sec-12, Dwarka, South West Delhi' and 'Dwarka Sector 12' -> {DWARKA, SECTOR, 12}."""
    s = DISTRICT_DELHI_RE.sub(" ", s.upper())
    s = SECTOR_RE.sub("SECTOR ", s)
    s = PHASE_RE.sub("PHASE ", s)
    return frozenset(ROMAN.get(t, t) for t in re.split(r"[^A-Z0-9]+", s)
                     if t and t not in ADDRESS_NOISE)


def parse_urban(raw):
    """Return (house_key, locality_tokens, pin). house_key is 'B-214' or 'PLOT-45', or None."""
    s = MCA_PREFIX_RE.sub("", (raw or "").upper())
    m = PIN_RE.search(s)
    pin = m.group(1) if m else None
    s = PIN_RE.sub(" ", s)
    house = None
    m = PLOT_RE.search(s)
    if m:
        house = f"PLOT-{int(m.group(1))}"
    else:
        m = HOUSE_RE.search(s)
        if m:
            house = f"{m.group(1)}-{int(m.group(2))}"
    if m:
        s = s[:m.start()] + " " + s[m.end():]
    return house, locality_tokens(s), pin


PARTIAL_KHASRA_RE = re.compile(r"\b(?:KHASRA|KH\.?)\s*NO\.?\s*(\d+)\b(?!\s*/)")
HOUSE_DIGITS_RE = re.compile(r"(?<![\d/-])(\d{1,4})(?![\d/-])")


def parse_partial_khasra(raw):
    """'Khasra No. 45, Village Bawana' (rectangle given, killa missing) -> ('BAWANA', '45'); else None."""
    s = (raw or "").upper()
    if KHASRA_RE.search(s):
        return None
    k, v = PARTIAL_KHASRA_RE.search(s), VILLAGE_RE.search(s)
    return (v.group(1), str(int(k.group(1)))) if k and v else None


def house_digits(raw):
    """A bare house number in an address with no block letter, e.g. '77, PITAMPURA' -> '77'."""
    s = PIN_RE.sub(" ", (raw or "").upper())
    s = re.sub(r"\b(?:SECTOR|SEC|PHASE|PH)\s*[-.]?\s*\w{1,3}\b", " ", s)
    m = HOUSE_DIGITS_RE.search(s)
    return m.group(1) if m else None


def parse_rural(raw):
    """Return (village, khasra, is_partial) if the text describes a khasra, else None."""
    s = (raw or "").upper()
    k = KHASRA_RE.search(s)
    if not k:
        return None
    v = VILLAGE_RE.search(s)
    return (v.group(1) if v else None, f"{int(k.group(1))}//{int(k.group(2))}", bool(PARTIAL_RE.search(s)))


# ------------------------------------------------------------------ people
HONORIFICS = {"SHRI", "SH", "SMT", "MR", "MRS", "MS", "DR"}
# "S/o", "D/o", "W/o", "C/o", and transliterated Hindi पुत्र / पुत्री / पत्नी (son, daughter, wife of)
RELATION_RE = re.compile(r"\s+(?:(?:S|D|W|C)/O|PUTRA?|PUTRI|PATNI)\s+(.*)$")
_PHONETIC = [("Q", "K"), ("PH", "F"), ("W", "V"), ("Z", "J"), ("OU", "AU"), ("OO", "U"),
             ("EE", "I"), ("AI", "E"), ("SH", "S")]


def split_relation(name):
    """'Suresh Dahiya S/o Hari Singh Dahiya' -> ('SURESH DAHIYA', 'HARI SINGH DAHIYA')."""
    s = (name or "").upper().strip()
    m = RELATION_RE.search(s)
    return (s[:m.start()], m.group(1)) if m else (s, None)


def name_tokens(name):
    s = (name or "").upper().replace("'", "")
    s = re.sub(r"\bKR\b\.?", "KUMAR", s)
    toks = [t for t in re.split(r"[^A-Z]+", s) if t and t not in HONORIFICS]
    out, i = [], 0
    while i < len(toks):  # "DE SOUZA" -> "DESOUZA"
        if toks[i] in ("DE", "DA", "DI") and i + 1 < len(toks):
            out.append(toks[i] + toks[i + 1])
            i += 2
        else:
            out.append(toks[i])
            i += 1
    return out


def phonetic(tok):
    """Collapse common transliteration differences: Sharma/Sarma, Kapoor/Kapur, Sehgal/Saigal."""
    t = tok.upper()
    for a, b in _PHONETIC:
        t = t.replace(a, b)
    t = t[:1] + t[1:].replace("H", "")
    return re.sub(r"(.)\1+", r"\1", t)


def token_sim(a, b):
    if len(a) == 1 or len(b) == 1:  # initial vs full name
        return 0.7 if a[0] == b[0] else 0.0
    pa, pb = phonetic(a), phonetic(b)
    if pa == pb:
        return 1.0
    r = sim(pa, pb)
    return r if r >= 0.8 else 0.0


def name_score(a, b):
    """
    Order-insensitive token alignment. Handles dropped middle names, initials,
    surname-first order and spelling variants. Returns a score in [0, 1].
    """
    if not a or not b:
        return 0.0
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    used, total, full_hits = set(), 0.0, 0
    for t in sorted(short, key=len, reverse=True):  # match full tokens before initials
        best, best_j = 0.0, None
        for j, u in enumerate(long_):
            if j not in used:
                s = token_sim(t, u)
                if s > best:
                    best, best_j = s, j
        if best_j is not None:
            used.add(best_j)
            if best >= 0.8 and len(t) > 1:
                full_hits += 1
        total += best
    if full_hits == 0:  # initials alone are never enough
        return 0.0
    return (total / len(short)) * (0.85 + 0.15 * len(short) / len(long_))


# ------------------------------------------------------------------ organisations
_COMPANY_NOISE = {"M", "S", "PVT", "PRIVATE", "LTD", "LIMITED", "LLP", "CO", "COMPANY", "THE"}


def is_company(s):
    return bool(re.search(r"\b(?:PVT|PRIVATE|LTD|LIMITED|LLP)\b|M/S", (s or "").upper()))


def company_key(s):
    return " ".join(t for t in re.split(r"[^A-Z0-9]+", (s or "").upper()) if t and t not in _COMPANY_NOISE)


def lender_key(s):
    s = (s or "").upper().split(",")[0]  # drop ", ROHINI BRANCH"
    s = re.sub(r"\bCO-?OP(?:ERATIVE)?\b", "COOPERATIVE", s)
    return " ".join(t for t in re.split(r"[^A-Z0-9]+", s) if t and t not in {"LTD", "LIMITED", "THE"})
