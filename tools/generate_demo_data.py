#!/usr/bin/env python3
"""
Synthetic demo dataset for the unified land-records portal (Delhi problem statement).

ALL DATA IS FICTIONAL. People, companies, lenders, registration numbers, khasra
numbers, CINs and amounts are generated. Locality and village names are real Delhi
place names used only for realism; no record corresponds to a real property.

Usage:   python3 -I generate_demo_data.py [output_dir] [bulk_property_count] [seed]
Output is deterministic: the same seed always produces the same files.
"""
import csv
import random
import sys
from datetime import date, timedelta
from fractions import Fraction
from pathlib import Path

SEED = 2026
TODAY = date(2026, 11, 1)
CERSAI_START = date(2011, 3, 31)  # central registry went live in 2011

# (male first names, female first names, male middles, female middles, surnames)
COMMUNITIES = [
    (["Rajesh", "Amit", "Vikram", "Suresh", "Manoj", "Deepak", "Harish", "Rakesh", "Arun",
      "Sanjay", "Sunil", "Ashok", "Naveen", "Pankaj", "Mohit", "Ravi"],
     ["Sunita", "Priya", "Neha", "Kavita", "Anjali", "Pooja", "Meena", "Shalini", "Rekha",
      "Geeta", "Ritu", "Seema", "Nisha"],
     ["Kumar", "Kumar", "Prakash", "Chand", "Lal", ""], ["Devi", "Rani", "", ""],
     ["Sharma", "Aggarwal", "Gupta", "Chaudhary", "Yadav", "Verma", "Malhotra", "Sehgal",
      "Bhatia", "Saini", "Dahiya", "Rana", "Mehra", "Kapoor"]),
    (["Imran", "Salman", "Arif", "Javed"], ["Farah", "Nazia", "Shabana"], [""], ["", "Bano"],
     ["Khan", "Qureshi", "Ansari"]),
    (["Gurpreet", "Harjeet", "Manjit", "Jaswinder"], ["Harpreet", "Simran", "Manpreet"],
     ["Singh"], ["Kaur"], ["Bedi", "Sethi", "Gill"]),
    (["Joseph", "George", "Thomas"], ["Mary", "Anita", "Grace"], [""], [""],
     ["Mathew", "D'Souza", "Thomas"]),
]
COMMUNITY_WEIGHTS = [0.75, 0.1, 0.1, 0.05]

TRANSLIT = {
    "Sharma": ["Sarma"], "Aggarwal": ["Agarwal", "Agrawal"], "Chaudhary": ["Choudhary", "Chaudhry"],
    "Verma": ["Varma"], "Sehgal": ["Saigal"], "Kapoor": ["Kapur"], "Qureshi": ["Kureshi"],
    "D'Souza": ["Dsouza", "De Souza"], "Mathew": ["Mathews"], "Mehra": ["Mehera"],
}

URBAN_LOCALITIES = [  # (colony, district, pin, use)
    ("Dwarka Sector 12", "South West", "110075", "residential"),
    ("Rohini Sector 9", "North West", "110085", "residential"),
    ("Lajpat Nagar II", "South East", "110024", "residential"),
    ("Mayur Vihar Phase 1", "East", "110091", "residential"),
    ("Janakpuri C Block", "West", "110058", "residential"),
    ("Pitampura", "North West", "110034", "residential"),
    ("Saket", "South", "110017", "residential"),
    ("Vasant Kunj Sector C", "South West", "110070", "residential"),
    ("Model Town", "North", "110009", "residential"),
    ("Shahdara", "Shahdara", "110032", "residential"),
    ("Karol Bagh", "Central", "110005", "commercial"),
    ("Okhla Industrial Area Phase 2", "South East", "110020", "commercial"),
]
VILLAGES = [("Bawana", "North West"), ("Narela", "North"), ("Najafgarh", "South West"),
            ("Kanjhawala", "North West"), ("Chhawla", "South West"), ("Alipur", "North"),
            ("Mundka", "West"), ("Ghitorni", "South")]

DISTRICTS = ["Central", "East", "New Delhi", "North", "North East", "North West", "Shahdara",
             "South", "South East", "South West", "West"]
ROMAN = ["I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI"]

LENDERS = [("Kestrel Bank", "bank"), ("Sapphire Bank", "bank"),
           ("Lotus Co-operative Bank", "co-operative bank"),
           ("Banyan Housing Finance", "housing finance company"), ("Peacock Capital", "nbfc")]
BRANCHES = ["Connaught Place", "Rajouri Garden", "Nehru Place", "Preet Vihar", "Rohini"]
COMPANY_BASES = ["Tarang Textiles", "Neelgiri Logistics", "Kalpvriksh Agro", "Morni Hills Packaging",
                 "Chinar Electricals", "Saffron Leaf Foods", "Rivulet Pharma", "Tamarind Tools"]

ASSET_TYPE = {"residential": "Residential Property", "commercial": "Commercial Property",
              "agricultural": "Agricultural Land"}
TRANSFER_DEEDS = {"Sale Deed", "Conveyance Deed", "Gift Deed"}
SQ_M_PER_BIGHA = 1008 * 0.836127  # Delhi bigha = 1008 sq yd


# ---------------------------------------------------------------- helpers
def rand_date(r, lo, hi):
    return lo + timedelta(days=r.randint(0, max(0, (hi - lo).days)))


def round_inr(x):
    return int(round(x / 10000) * 10000)


def price(r, lo, hi, year):
    return round_inr(r.uniform(lo, hi) * 1.08 ** (year - 2026))


def inr_commas(n):
    s = str(int(n))
    if len(s) <= 3:
        return s
    head, tail = s[:-3], s[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return ",".join(groups) + "," + tail


def frac(x):
    return str(Fraction(x).limit_denominator(64))


def sro(district):
    i = DISTRICTS.index(district)
    return f"SR-{ROMAN[i]}", f"Sub-Registrar {ROMAN[i]} ({district})"


def fmt(d, style):
    if d is None:
        return ""
    return d.strftime({"doris": "%d/%m/%Y", "dlrc": "%d-%m-%Y", "cersai": "%d-%b-%Y",
                       "mca": "%d/%m/%Y", "iso": "%Y-%m-%d"}[style])


# ---------------------------------------------------------------- the "true" world
class World:
    def __init__(self, seed):
        self.seed = seed
        self.r = random.Random(seed)
        self.parties, self.props, self.companies = {}, [], {}
        self.used_houses, self.used_khasra, self.used_khewat = set(), set(), set()
        self.reg_seq, self.charge_seq = 1000, 0
        self.validation_start = 10 ** 9
        self.scenarios, self.queries, self.orphans, self.broken_doris = [], [], [], []
        self.dda = self._add_party({"party_type": "authority", "name": "Delhi Development Authority"})

    def _add_party(self, p):
        p["party_id"] = f"PTY-{len(self.parties) + 1:04d}"
        self.parties[p["party_id"]] = p
        return p["party_id"]

    def person(self, gender=None, community=None, first=None, middle=None, surname=None, father=None):
        r = self.r
        if community is None:
            community = r.choices(range(len(COMMUNITIES)), COMMUNITY_WEIGHTS)[0]
        c = COMMUNITIES[community]
        gender = gender or r.choice("MF")
        first = first or r.choice(c[0] if gender == "M" else c[1])
        if middle is None:
            middle = r.choice(c[2] if gender == "M" else c[3])
        surname = surname or r.choice(c[4])
        if father is None:
            father = " ".join(x for x in (r.choice(c[0]), r.choice(c[2]), surname) if x)
        return self._add_party({
            "party_type": "individual", "community": community, "gender": gender,
            "first": first, "middle": middle, "surname": surname, "father": father,
            "name": " ".join(x for x in (first, middle, surname) if x)})

    def company(self, base=None, exclude=()):
        r = self.r
        while base is None or self.companies.get(base) in exclude:
            base = r.choice(COMPANY_BASES)
        if base not in self.companies:
            cin = f"U{r.randint(10000, 99999)}DL{r.randint(1985, 1997)}PTC{r.randint(900000, 999999)}"
            self.companies[base] = self._add_party({
                "party_type": "company", "base": base, "name": f"{base} Private Limited", "cin": cin})
        return self.companies[base]

    def _new_prop(self, **kw):
        p = {"property_id": f"PROP-{len(self.props) + 1:04d}", "periods": [], "deeds": [], "charges": [], **kw}
        self.props.append(p)
        return p

    def urban(self, locality=None, house=None):
        r = self.r
        colony, district, pin, use = (next(l for l in URBAN_LOCALITIES if l[0] == locality)
                                      if locality else r.choice(URBAN_LOCALITIES))
        while house is None or (colony, house) in self.used_houses:
            house = (f"Plot {r.randint(1, 400)}" if use == "commercial"
                     else f"{r.choice('ABCDEFGHJK')}-{r.randint(1, 450)}")
        self.used_houses.add((colony, house))
        area = r.randint(60, 250) if use == "residential" else r.randint(150, 1200)
        return self._new_prop(area_type="urban", use=use, district=district, locality=colony,
                              addr={"house": house, "colony": colony, "district": district, "pin": pin},
                              area_sq_m=area)

    def rural(self, village=None, khasra=None, bigha=None, biswa=None):
        r = self.r
        v, district = next(x for x in VILLAGES if x[0] == village) if village else r.choice(VILLAGES)
        while khasra is None or (v, khasra) in self.used_khasra:
            khasra = f"{r.randint(1, 120)}//{r.randint(1, 25)}"
        self.used_khasra.add((v, khasra))
        khewat = None
        while khewat is None or (v, khewat) in self.used_khewat:
            khewat = r.randint(1, 400)
        self.used_khewat.add((v, khewat))
        bigha = r.randint(1, 8) if bigha is None else bigha
        biswa = r.randint(0, 19) if biswa is None else biswa
        return self._new_prop(area_type="rural", use="agricultural", district=district, locality=v,
                              addr={"village": v, "district": district, "khasra": khasra, "bigha": bigha,
                                    "biswa": biswa, "khewat": khewat, "khatoni": r.randint(1, 600)},
                              area_sq_m=round((bigha + biswa / 20) * SQ_M_PER_BIGHA, 1))

    def transfer(self, prop, buyers, when, shares=None, deed_type="Sale Deed", sellers=None,
                 consideration=None, mutated=True, record_deed=True, partial=None, force=None, expect=None):
        r = self.r
        prev = prop["periods"][-1] if prop["periods"] else None
        if prev:
            prev["to"] = when
        shares = shares or [1 / len(buyers)] * len(buyers)
        owners = list(buyers)
        if partial:  # plot carved out of a khasra: sellers keep the rest
            total_yd = (prop["addr"]["bigha"] + prop["addr"]["biswa"] / 20) * 1008
            f = partial["sq_yd"] / total_yd
            owners = prev["owners"] + list(buyers)
            shares = [s * (1 - f) for s in prev["shares"]] + [f / len(buyers)] * len(buyers)
        deed = None
        if record_deed:
            if sellers is None:
                sellers = prev["owners"] if prev else [self.person()]
            self.reg_seq += r.randint(1, 40)
            deed = {"reg_no": f"{when.year}/{sro(prop['district'])[0]}/1/{self.reg_seq:06d}",
                    "deed_type": deed_type, "date": when, "sellers": list(sellers), "buyers": list(buyers),
                    "consideration": consideration, "partial": partial, "force": force or {},
                    "expect": expect}
            prop["deeds"].append(deed)
        period = {"owners": owners, "shares": shares, "from": when, "to": None,
                  "deed": deed["reg_no"] if deed else None, "mutated": mutated, "partial": bool(partial)}
        if mutated and prop["area_type"] == "rural":
            period["mutation_no"] = r.randint(1000, 9999)
            period["mutation_date"] = min(when + timedelta(days=r.randint(30, 240)), TODAY)
        prop["periods"].append(period)
        return deed

    def charge(self, prop, borrower, lender, amount, created, satisfied=None, in_cersai=True,
               in_mca=False, mca_amount=None, vague=False, mca_particulars=True, force=None,
               expect=None, mca_created=None, mca_force=None):
        self.charge_seq += 1
        c = {"charge_key": f"CHG-{self.charge_seq:04d}", "borrower": borrower, "lender": lender,
             "amount": amount, "created": created, "satisfied": satisfied, "in_cersai": in_cersai,
             "in_mca": in_mca, "mca_amount": amount if mca_amount is None else mca_amount,
             "vague": vague, "mca_particulars": mca_particulars, "force": force or {},
             "expect": expect or {}, "mca_created": mca_created or created, "mca_force": mca_force or {}}
        if satisfied is not None and satisfied <= CERSAI_START:  # closed before CERSAI existed
            c["in_cersai"] = False
        prop["charges"].append(c)
        return c

    def scenario(self, prop, title, show):
        sid = f"S{len(self.scenarios) + 1}"
        self.scenarios.append((sid, prop["property_id"] if prop else "NONE", title, show))
        return sid

    def query(self, kind, text, props, note):
        self.queries.append((kind, text, ";".join(p["property_id"] for p in props), note))


# ---------------------------------------------------------------- noisy renderings
def person_variant(p, r, upper=False, honorific=False, relation=False):
    tags = []
    first, mid, sur = p["first"], p["middle"], p["surname"]
    if sur in TRANSLIT and r.random() < 0.25:
        sur = r.choice(TRANSLIT[sur])
        tags.append("surname_spelling")
    style = r.choices(["full", "mid_initial", "kr_abbrev", "initials", "drop_middle", "surname_first"],
                      [50, 12, 10, 8, 12, 8])[0]
    if style == "mid_initial" and mid:
        s = f"{first} {mid[0]}. {sur}"
    elif style == "kr_abbrev" and mid == "Kumar":
        s = f"{first} Kr. {sur}"
    elif style == "initials":
        s = f"{first[0]}." + (f"{mid[0]}." if mid else "") + f" {sur}"
    elif style == "drop_middle" and mid:
        s = f"{first} {sur}"
    elif style == "surname_first":
        s = " ".join(x for x in (sur, first, mid) if x)
    else:
        style, s = "full", " ".join(x for x in (first, mid, sur) if x)
    if style != "full":
        tags.append(style)
    if honorific and r.random() < 0.3:
        s = ("Shri " if p["gender"] == "M" else "Smt. ") + s
        tags.append("honorific")
    if relation:
        s += (" S/o " if p["gender"] == "M" else " D/o ") + p["father"]
    if upper:
        s = s.upper()
        tags.append("uppercase")
    return s, tags


def company_variant(base, r, source):
    if source == "MCA21":
        return f"{base} Private Limited".upper(), []
    tags = []
    s = f"{base} {r.choice(['Pvt Ltd', 'Pvt. Ltd.', 'Private Limited'])}"
    if r.random() < 0.25:
        s, tags = "M/s " + s, tags + ["ms_prefix"]
    if source == "CERSAI" or r.random() < 0.3:
        s, tags = s.upper(), tags + ["uppercase"]
    return s, tags


def render_party(w, pid, r, source):
    p = w.parties[pid]
    if p["party_type"] == "individual":
        return person_variant(p, r, upper=(source == "CERSAI" or (source == "DORIS" and r.random() < 0.15)),
                              honorific=(source == "DORIS"), relation=(source == "DLRC"))
    if p["party_type"] == "company":
        return company_variant(p["base"], r, source)
    return (p["name"].upper() if source == "CERSAI" else p["name"]), []


def lender_variant(name, r, upper=False):
    opts = [name, f"{name} Ltd", f"{name} Limited"]
    if "Co-operative" in name:
        opts.append(name.replace("Co-operative", "Coop"))
    s = r.choice(opts)
    if r.random() < 0.3:
        s += f", {r.choice(BRANCHES)} Branch"
    return s.upper() if upper else s


def urban_addr_variant(a, r, upper=False):
    tags = []
    house = a["house"]
    if house.startswith("Plot"):
        n = house.split()[1]
        hv = r.choice([f"Plot No. {n}", f"Plot {n}", f"P-{n}"])
        if hv != f"Plot {n}":
            tags.append("house_format")
    else:
        block, n = house.split("-", 1)
        hv = r.choice([house, house, f"{block} {n}", f"{block}/{n}", f"H.No. {house}", f"House No {block}-{n}"])
        if hv != house:
            tags.append("house_format")
    col = a["colony"]
    opts = [col, col]
    if " Sector " in col:
        base, sec = col.split(" Sector ")
        opts += [f"{base} Sec-{sec}", f"Sector {sec}, {base}", f"Sec {sec} {base}"]
    if "Phase " in col:
        opts += [col.replace("Phase ", "Ph-"), col.replace("Phase 1", "Phase I").replace("Phase 2", "Phase II")]
    if col.endswith(" II"):
        opts.append(col[:-3] + " 2")
    cv = r.choice(opts)
    if cv != col:
        tags.append("locality_format")
    s = ", ".join([hv, cv, r.choice(["New Delhi", "Delhi", f"{a['district']} Delhi"])])
    if r.random() < 0.6:
        s += r.choice([f" - {a['pin']}", f" {a['pin']}", f", PIN {a['pin']}"])
    else:
        tags.append("no_pin")
    if upper:
        s, tags = s.upper(), tags + ["uppercase"]
    return s, tags


def rural_desc(a, r, partial=None, upper=False):
    k, v, tags = a["khasra"], a["village"], []
    if partial:
        s = r.choice([
            f"Plot No. {partial['plot']} measuring {partial['sq_yd']} sq. yds. out of Khasra No. {k}, Village {v}, Delhi",
            f"Plot {partial['plot']} ({partial['sq_yd']} sq yd) in Kh. No. {k} min, Vill. {v}, {a['district']} Delhi"])
        tags.append("partial_parcel")
    else:
        kv = r.choice([f"Khasra No. {k}", f"Kh. No. {k}", f"Khasra No. {k.replace('//', '/')}"])
        vv = r.choice([f"Village {v}", f"Vill. {v}", f"Revenue Estate of Village {v}"])
        if kv != f"Khasra No. {k}":
            tags.append("khasra_format")
        s = r.choice([f"Agricultural land measuring {a['bigha']} Bigha {a['biswa']} Biswa, {kv}, {vv}, Delhi",
                      f"{kv} ({a['bigha']}-{a['biswa']}), {vv}, {a['district']} Delhi"])
    if upper:
        s, tags = s.upper(), tags + ["uppercase"]
    return s, tags


def apply_force(row, tags, force):
    for k, v in force.items():
        if k == "_tags":
            tags[:] = list(v)
        else:
            row[k] = v


# ---------------------------------------------------------------- demo storyline
def handcrafted(w):
    D = date

    p = w.urban("Rohini Sector 9", "C-118")
    priya = w.person("F", 0, "Priya", "", "Mehra")
    w.transfer(p, [priya], D(2004, 6, 14), deed_type="Conveyance Deed", sellers=[w.dda], consideration=1850000)
    w.scenario(p, "Clean record", "One owner, one DDA conveyance deed, no loans. Report shows no warnings.")
    w.query("address", "C-118, Rohini Sector 9", [p], "Baseline happy path")

    p = w.urban("Dwarka Sector 12", "B-214")
    rajesh = w.person("M", 0, "Rajesh", "Kumar", "Sharma", father="Ram Prakash Sharma")
    w.transfer(p, [rajesh], D(2015, 3, 9), sellers=[w.person("M", 0, "Naveen", "Prakash", "Bhatia")],
               consideration=6800000,
               force={"second_party": "Shri Rajesh Kumar Sharma",
                      "property_description": "B-214, Dwarka Sector 12, New Delhi - 110075",
                      "_tags": ["honorific"]})
    w.charge(p, rajesh, "Kestrel Bank", 4500000, D(2015, 4, 2),
             force={"borrower_name": "RAJESH KR SARMA", "asset_address": "H.NO. B 214, SEC-12, DWARKA, DELHI",
                    "_tags": ["kr_abbrev", "surname_spelling", "uppercase", "house_format", "locality_format", "no_pin"]})
    w.scenario(p, "Same person, different spellings",
               "DORIS says 'Rajesh Kumar Sharma'; CERSAI says 'RAJESH KR SARMA' with an abbreviated address. "
               "The matcher links them and shows one active home loan.")
    w.query("owner_name", "Rajesh Kumar Sharma", [p], "Must also find the CERSAI loan filed as RAJESH KR SARMA")

    p = w.rural("Bawana", "45//12", 4, 16)
    suresh = w.person("M", 0, "Suresh", "", "Dahiya", father="Hari Singh Dahiya")
    w.transfer(p, [suresh], D(1998, 8, 20), record_deed=False)
    gurpreet = w.person("M", 2, "Gurpreet", "Singh", "Bedi")
    w.transfer(p, [gurpreet], D(2023, 11, 7), consideration=38500000, mutated=False)
    w.scenario(p, "Sold but not mutated",
               "DORIS has a 2023 sale to Gurpreet Singh Bedi; DLRC still shows Suresh Dahiya. Flag: owner_mismatch.")
    w.query("khasra", "Bawana 45//12", [p], "Rural search by village and khasra")

    p = w.urban("Okhla Industrial Area Phase 2", "Plot 45")
    tarang = w.company("Tarang Textiles")
    w.transfer(p, [tarang], D(2012, 1, 18), sellers=[w.person("M", 0)], consideration=42000000)
    w.charge(p, tarang, "Sapphire Bank", 25000000, D(2019, 7, 1), in_mca=True)
    w.scenario(p, "Company loan in both registries",
               "The same charge appears in CERSAI and MCA21 with equal amounts. Show it once, citing both sources.")
    w.query("company", "Tarang Textiles", [p], "Search by company name or CIN")

    p = w.urban("Okhla Industrial Area Phase 2", "Plot 118")
    neel = w.company("Neelgiri Logistics")
    w.transfer(p, [neel], D(2014, 9, 3), sellers=[w.person("M", 0)], consideration=56000000)
    w.charge(p, neel, "Lotus Co-operative Bank", 12000000, D(2022, 2, 15), in_mca=True, mca_amount=10200000)
    w.scenario(p, "Registries disagree on amount",
               "CERSAI says Rs 1.2 crore, MCA21 says Rs 1.02 crore. Flag: charge_amount_mismatch.")
    w.query("company", "Neelgiri Logistics", [p], "Shows conflicting loan amounts")

    p = w.urban("Lajpat Nagar II", "D-37")
    kavita = w.person("F", 0, "Kavita", "", "Gupta")
    w.transfer(p, [kavita], D(2009, 12, 1), sellers=[w.person("M", 0)], consideration=9500000)
    w.charge(p, kavita, "Banyan Housing Finance", 6000000, D(2010, 1, 20), satisfied=D(2020, 5, 30))
    w.scenario(p, "Loan repaid", "One loan, satisfied in 2020. Report shows it as closed, no active encumbrance.")
    w.query("address", "D-37 Lajpat Nagar 2", [p], "Tests 'II' vs '2' normalisation")

    p = w.urban("Karol Bagh", "Plot 9")
    ashok = w.person("M", 0, "Ashok", "Kumar", "Aggarwal")
    w.transfer(p, [ashok], D(2006, 4, 11), sellers=[w.person("M", 0)], consideration=21000000)
    w.charge(p, ashok, "Kestrel Bank", 6000000, D(2021, 8, 5))
    w.charge(p, ashok, "Peacock Capital", 3500000, D(2024, 3, 12),
             force={"borrower_name": "ASHOK AGARWAL", "_tags": ["drop_middle", "surname_spelling", "uppercase"]})
    w.scenario(p, "Pledged twice", "Two active loans from different lenders on one shop. Flag: multiple_active_charges.")
    w.query("address", "Plot 9 Karol Bagh", [p], "Shows two active charges")

    p = w.urban("Janakpuri C Block", "C-452")
    manoj = w.person("M", 0, "Manoj", "", "Verma")
    w.transfer(p, [manoj], D(2011, 5, 16), sellers=[w.person("F", 0)], consideration=7200000)
    w.charge(p, manoj, "Banyan Housing Finance", 3000000, D(2016, 2, 10))
    neha = w.person("F", 0, "Neha", "", "Kapoor")
    d = w.transfer(p, [neha], D(2024, 9, 23), consideration=16500000)
    w.scenario(p, "Sold with a loan still open",
               "Manoj Verma's 2016 loan was never satisfied, but he sold to Neha Kapoor in 2024. "
               "Flag: sale_with_active_charge.")
    w.query("registration_no", d["reg_no"], [p], "Search by DORIS registration number")

    p = w.rural("Mundka", "23//4", 2, 10)
    rakesh = w.person("M", 0, "Rakesh", "", "Rana")
    w.transfer(p, [rakesh], D(2001, 3, 2), record_deed=False)
    imran = w.person("M", 1, "Imran", "", "Khan")
    w.transfer(p, [imran], D(2022, 6, 30), consideration=2400000, mutated=False, partial={"plot": 17, "sq_yd": 150})
    w.scenario(p, "Plot carved out of farmland",
               "A 150 sq yd plot was sold out of the khasra; DLRC still shows the whole khasra with Rakesh Rana. "
               "Flag: partial_khasra_sale.")
    w.query("khasra", "Mundka 23//4", [p], "Unauthorised-colony pattern")

    p = w.urban("Model Town", "F-9")
    harish = w.person("M", 0, "Harish", "Chand", "Malhotra")
    w.transfer(p, [harish], D(1999, 10, 4), sellers=[w.person("M", 0)], consideration=4800000)
    vivek = w.person("M", 0, "Vivek", "", "Malhotra", father="Harish Chand Malhotra")
    ritu = w.person("F", 0, "Ritu", "", "Malhotra", father="Harish Chand Malhotra")
    w.transfer(p, [vivek, ritu], D(2019, 2, 14), deed_type="Gift Deed", shares=[0.5, 0.5], consideration=0)
    w.scenario(p, "Joint owners by gift", "Father gifted the house to two children, 50/50. Shows chain of title and shares.")
    w.query("owner_name", "Ritu Malhotra", [p], "Joint ownership with shares")

    p1 = w.urban("Pitampura", "A-77")
    s1 = w.person("M", 0, "Sunil", "Kumar", "Yadav", father="Ram Kishan Yadav")
    w.transfer(p1, [s1], D(2013, 7, 8), sellers=[w.person("M", 0)], consideration=11000000)
    w.charge(p1, s1, "Kestrel Bank", 5500000, D(2013, 8, 1), force={"borrower_name": "SUNIL KUMAR YADAV", "_tags": ["uppercase"]})
    p2 = w.urban("Mayur Vihar Phase 1", "E-310")
    s2 = w.person("M", 0, "Sunil", "Kumar", "Yadav", father="Om Prakash Yadav")
    w.transfer(p2, [s2], D(2017, 1, 25), sellers=[w.person("F", 0)], consideration=8900000)
    w.charge(p2, s2, "Sapphire Bank", 4000000, D(2017, 2, 20), force={"borrower_name": "SUNIL KUMAR YADAV", "_tags": ["uppercase"]})
    w.scenario(p1, "Same name, different people (1 of 2)",
               "Two unrelated men named Sunil Kumar Yadav. The matcher must NOT merge them; address and father's name separate them.")
    w.scenario(p2, "Same name, different people (2 of 2)", "See previous row.")
    w.query("owner_name", "Sunil Kumar Yadav", [p1, p2], "Must return two separate people, each with their own loan")

    p = w.urban("Saket", "J-56")
    deepak = w.person("M", 0, "Deepak", "", "Chaudhary")
    w.transfer(p, [deepak], D(2018, 11, 19), sellers=[w.person("M", 0)], consideration=14500000)
    w.charge(p, deepak, "Peacock Capital", 8000000, D(2023, 6, 6), vague=True,
             force={"borrower_name": "DEEPAK CHOUDHARY", "_tags": ["surname_spelling", "uppercase", "vague"]})
    w.scenario(p, "Low-confidence match",
               "The CERSAI record has only 'SAKET, NEW DELHI' as the address. Should land in the manual review queue, not auto-link.")
    w.query("owner_name", "Deepak Chaudhary", [p], "Loan should appear as 'needs review'")

    w.orphans.append({"scenario": None, "borrower_name": "VIKRAM SEHGAL", "borrower_type": "Individual",
                      "secured_creditor": "KESTREL BANK LTD", "amount": 3200000, "created": D(2021, 1, 11),
                      "asset_type": "Residential Property",
                      "asset_address": "H.NO. Z-999, VASANT KUNJ SECTOR C, NEW DELHI 110070"})


# ---------------------------------------------------------------- matching-validation scenarios
def validation_scenarios(w):
    """
    Hard cases for record linkage (Milestone 2). Each one states the outcome a careful
    matcher must reach; several deliberately expect HUMAN REVIEW rather than a link.
    """
    D = date
    w.validation_start = len(w.props)

    def urban(locality, house):
        p = w.urban(locality, house)
        assert p["addr"]["house"] == house, f"{house}, {locality} already used by the bulk data"
        return p

    def rural(village, khasra, bigha, biswa):
        p = w.rural(village, khasra, bigha, biswa)
        assert p["addr"]["khasra"] == khasra, f"{village} {khasra} already used"
        return p

    # Hindi (Devanagari) deed, English loan record
    p = urban("Saket", "K-12")
    meera = w.person("F", 0, "Meera", "", "Joshi")
    w.transfer(p, [meera], D(2016, 2, 8), sellers=[w.person("M", 0)], consideration=12500000,
               force={"second_party": "मीरा जोशी", "_tags": ["devanagari"]})
    w.charge(p, meera, "Sapphire Bank", 7000000, D(2016, 3, 1),
             force={"borrower_name": "MEERA JOSHI", "_tags": ["uppercase", "cross_script"]})
    w.scenario(p, "Hindi deed, English loan",
               "The deed names the buyer in Devanagari (मीरा जोशी); CERSAI has MEERA JOSHI. Transliteration "
               "lets the matcher link them automatically.")
    w.query("owner_name", "Meera Joshi", [p], "Finds a property whose deed is in Hindi")

    # Hindi land record with father's name, English loan
    p = rural("Narela", "77//5", 3, 4)
    balwan = w.person("M", 0, "Balwan", "", "Singh", father="Hari Ram")
    w.transfer(p, [balwan], D(1996, 5, 2), record_deed=False)
    p["dlrc_force"] = {balwan: {"owner_name": "बलवान सिंह पुत्र हरि राम", "_tags": ["devanagari", "relation"]}}
    w.charge(p, balwan, "Lotus Co-operative Bank", 1500000, D(2019, 10, 14),
             force={"borrower_name": "BALWAN SINGH", "_tags": ["uppercase", "cross_script"]})
    w.scenario(p, "Hindi land record",
               "DLRC records the owner as 'बलवान सिंह पुत्र हरि राम' (son of Hari Ram). The English CERSAI loan "
               "to BALWAN SINGH links by village and khasra plus the transliterated name.")
    w.query("khasra", "Narela 77//5", [p], "Owner shown from a Hindi land record")

    # Similar addresses: a loan address typo points at the neighbour's house
    p = urban("Mayur Vihar Phase 1", "M-14")
    other = urban("Mayur Vihar Phase 1", "M-41")
    anil = w.person("M", 0, "Anil", "", "Saini")
    w.transfer(p, [anil], D(2010, 7, 19), sellers=[w.person("F", 0)], consideration=5200000)
    w.transfer(other, [w.person("F", 0, "Rekha", "", "Mehra")], D(2012, 3, 2), sellers=[w.person("M", 0)],
               consideration=6100000)
    w.charge(p, anil, "Kestrel Bank", 3000000, D(2010, 8, 20), satisfied=D(2018, 8, 1))
    w.charge(p, anil, "Banyan Housing Finance", 2500000, D(2019, 1, 15), satisfied=D(2024, 1, 10),
             expect={"CERSAI": "review"},
             force={"asset_address": "HOUSE NO M-41, MAYUR VIHAR PHASE 1, DELHI 110091",
                    "_tags": ["uppercase", "wrong_house_number"]})
    w.scenario(p, "Loan address points to the neighbour",
               "Anil Saini owns M-14; one of his loans gives M-41, owned by someone else. The engine must not link "
               "it to M-41: it goes to review, suggesting M-14.")
    w.query("address", "M-41, Mayur Vihar Phase 1", [other], "Must not show Anil Saini's loan")

    # Namesakes in one locality, vague loan address
    p = urban("Dwarka Sector 12", "D-5")
    p2 = urban("Dwarka Sector 12", "F-9")
    a1 = w.person("M", 0, "Amit", "", "Sharma", father="Om Prakash Sharma")
    a2 = w.person("M", 0, "Amit", "", "Sharma", father="Suresh Chand Sharma")
    w.transfer(p, [a1], D(2012, 4, 9), sellers=[w.person("M", 0)], consideration=7600000)
    w.transfer(p2, [a2], D(2014, 11, 21), sellers=[w.person("F", 0)], consideration=8200000)
    w.charge(p, a1, "Peacock Capital", 4000000, D(2020, 6, 30), vague=True,
             force={"borrower_name": "AMIT SHARMA", "_tags": ["uppercase", "vague", "namesake"]})
    w.scenario(p, "Two Amit Sharmas, one vague loan",
               "Two different Amit Sharmas own houses in Dwarka Sector 12. A loan with only 'DWARKA SECTOR 12' as its "
               "address can't be assigned: review, with both properties as candidates.")
    w.scenario(p2, "Two Amit Sharmas (2 of 2)", "See previous row.")

    # Incomplete address: number without block letter
    p = urban("Pitampura", "C-77")
    nisha = w.person("F", 0, "Nisha", "", "Bhatia")
    w.transfer(p, [nisha], D(2015, 9, 1), sellers=[w.person("M", 0)], consideration=9800000)
    w.charge(p, nisha, "Kestrel Bank", 5000000, D(2015, 10, 5), expect={"CERSAI": "review"},
             force={"asset_address": "77, PITAMPURA, DELHI 110034", "_tags": ["uppercase", "incomplete_address"]})
    w.scenario(p, "House number without its block",
               "The loan address is '77, PITAMPURA': the block letter is missing. Review, suggesting C-77, "
               "never an automatic link.")

    # Conflicting dates: loan registered long before the borrower bought the house
    p = urban("Model Town", "H-77")
    kiran = w.person("F", 2, "Kiran", "", "Sethi")
    w.transfer(p, [w.person("M", 0)], D(2005, 2, 11), sellers=[w.person("M", 0)], consideration=6400000)
    w.transfer(p, [kiran], D(2020, 5, 4), consideration=21000000)
    w.charge(p, kiran, "Sapphire Bank", 9000000, D(2019, 1, 10), expect={"CERSAI": "review"},
             force={"_tags": ["loan_before_purchase"]})
    w.scenario(p, "Loan dated before the purchase",
               "CERSAI has a loan by Kiran Sethi on H-77 dated 16 months before she bought it. The dates conflict, "
               "so it goes to review instead of an automatic link.")

    # Conflicting dates in the land record: mutation before the sale deed
    p = rural("Alipur", "12//7", 5, 2)
    w.transfer(p, [w.person("M", 0)], D(1999, 1, 20), record_deed=False)
    w.transfer(p, [w.person("M", 0)], D(2021, 3, 10), consideration=22000000)
    p["periods"][-1]["mutation_date"] = D(2020, 11, 2)
    w.scenario(p, "Mutation before the sale",
               "DLRC records the buyer from November 2020, but the sale deed is dated March 2021. "
               "Flag: ownership_date_conflict. Neither record is changed or auto-resolved.")

    # Partial khasra number in a deed
    p = rural("Bawana", "45//18", 2, 0)
    w.transfer(p, [w.person("M", 0)], D(1990, 6, 6), record_deed=False)
    w.transfer(p, [w.person("M", 0)], D(2022, 8, 17), consideration=9000000, expect="review",
               force={"property_description": "Agricultural land, Khasra No. 45, Village Bawana, Delhi",
                      "_tags": ["partial_khasra_number"]})
    w.scenario(p, "Khasra number without its killa",
               "The deed says 'Khasra No. 45, Village Bawana'. Bawana has 45//12 and 45//18, so the deed goes to "
               "review instead of being attached to either.")

    # Same loan, dates differ across registries, plus a genuine second loan
    p = urban("Okhla Industrial Area Phase 2", "Plot 222")
    morni = w.company("Morni Hills Packaging")
    w.transfer(p, [morni], D(2013, 5, 6), sellers=[w.person("M", 0)], consideration=61000000)
    w.charge(p, morni, "Kestrel Bank", 30000000, D(2018, 4, 2), in_mca=True, mca_created=D(2018, 4, 21))
    w.charge(p, morni, "Sapphire Bank", 12000000, D(2022, 9, 12), in_mca=True)
    w.scenario(p, "One loan filed twice, a second loan once",
               "The Kestrel Bank loan is in CERSAI (2 Apr 2018) and MCA21 (21 Apr 2018): one loan, shown once. "
               "The 2022 Sapphire Bank loan is a different loan and must not be merged into it.")

    # Missing registration number (rejected) and an address that is only "NEW DELHI"
    w.broken_doris.append({"copy_of": w.props[0]["deeds"][0]["reg_no"], "property_id": w.props[0]["property_id"],
                           "changes": {"registration_no": ""}, "tags": ["missing_registration_no", "duplicate"],
                           "scenario": w.scenario(None, "Deed without a registration number",
                                                  "A second copy of the C-118 Rohini deed arrives with no registration "
                                                  "number. Schema validation rejects it; nothing is linked or guessed.")})
    p = urban("Vasant Kunj Sector C", "T-9")
    farhan = w.person("M", 1, "Farhan", "", "Qureshi")
    w.transfer(p, [farhan], D(2017, 12, 12), sellers=[w.person("F", 0)], consideration=15500000)
    w.charge(p, farhan, "Peacock Capital", 6000000, D(2021, 2, 3), expect={"CERSAI": "review"},
             force={"asset_address": "NEW DELHI", "borrower_name": "FARHAN KURESHI",
                    "_tags": ["uppercase", "surname_spelling", "no_address"]})
    w.scenario(p, "Address is just 'NEW DELHI'",
               "The loan has no usable address. The borrower owned only T-9 on the loan date, so it is suggested "
               "for review, not linked automatically.")

    w.orphans[0]["scenario"] = w.scenario(None, "Loan on a property we don't hold",
                                          "A loan on Z-999 Vasant Kunj: no such property in any registry. "
                                          "Must stay unmatched.")


# ---------------------------------------------------------------- bulk background data
def owners_for(w, couple_p=0.2):
    r = w.r
    if r.random() < couple_p:
        h = w.person("M")
        hp = w.parties[h]
        wf = w.person("F", hp["community"], surname=hp["surname"])
        return [h, wf]
    return [w.person()]


def maybe_loan(w, p, owners, start, cons, is_company):
    r = w.r
    if r.random() > (0.6 if is_company else 0.45):
        return
    created = start + timedelta(days=r.randint(0, 400))
    if created >= TODAY:
        return
    amount = round_inr(cons * r.uniform(0.5, 0.8))
    lenders = [l for l, t in LENDERS if t != "housing finance company"] if is_company else [l for l, _ in LENDERS]
    maturity = created + timedelta(days=365 * r.randint(5, 20))
    satisfied = None
    upper = min(maturity, TODAY)
    if r.random() < 0.45 and created + timedelta(days=365) < upper:
        satisfied = rand_date(r, created + timedelta(days=365), upper)
    in_mca = is_company and r.random() < 0.92
    in_cersai = (not is_company) or r.random() < 0.75 or not in_mca
    mca_amount = amount if r.random() > 0.08 else round_inr(amount * r.choice([0.85, 0.9, 1.1]))
    w.charge(p, owners[0], r.choice(lenders), amount, created, satisfied, in_cersai=in_cersai, in_mca=in_mca,
             mca_amount=mca_amount, vague=in_cersai and r.random() < 0.06, mca_particulars=r.random() < 0.5)
    if r.random() < 0.08 and created + timedelta(days=500) < TODAY:  # occasional second, overlapping loan
        c2 = rand_date(r, created + timedelta(days=200), TODAY - timedelta(days=30))
        w.charge(p, owners[0], r.choice(lenders), round_inr(amount * r.uniform(0.2, 0.5)), c2,
                 in_cersai=True, in_mca=is_company)


def bulk_urban(w):
    r = w.r
    p = w.urban()
    res = p["use"] == "residential"
    lo, hi = (4e6, 3e7) if res else (1.5e7, 1.2e8)
    is_co = not res and r.random() < 0.6
    buyers = [w.company()] if is_co else owners_for(w)
    d0 = rand_date(r, date(1998, 1, 1), date(2016, 12, 31))
    cons = price(r, lo, hi, d0.year)
    if res and r.random() < 0.3:
        w.transfer(p, buyers, d0, deed_type="Conveyance Deed", sellers=[w.dda], consideration=cons)
    else:
        w.transfer(p, buyers, d0, consideration=cons)
    maybe_loan(w, p, buyers, d0, cons, is_co)
    if r.random() < 0.35:
        d1 = rand_date(r, d0 + timedelta(days=700), TODAY - timedelta(days=30))
        for c in p["charges"]:  # a seller can't take a new loan on the house after selling it
            c["created"] = min(c["created"], d1 - timedelta(days=90))
        for c in p["charges"]:  # most sellers close their loan before selling
            if (c["satisfied"] is None or c["satisfied"] > d1) and r.random() < 0.9:
                c["satisfied"] = rand_date(r, max(c["created"] + timedelta(days=30), d1 - timedelta(days=120)),
                                           d1 - timedelta(days=1))
        is_co2 = not res and r.random() < 0.5
        buyers2 = [w.company(exclude=buyers)] if is_co2 else owners_for(w)
        cons2 = price(r, lo, hi, d1.year)
        w.transfer(p, buyers2, d1, consideration=cons2)
        maybe_loan(w, p, buyers2, d1, cons2, is_co2)


def bulk_rural(w):
    r = w.r
    p = w.rural()
    a = p["addr"]
    d0 = rand_date(r, date(1985, 1, 1), date(2010, 12, 31))
    if r.random() < 0.3:  # two brothers inherit jointly
        b1 = w.person("M")
        bp = w.parties[b1]
        b2 = w.person("M", bp["community"], surname=bp["surname"], father=bp["father"])
        owners = [b1, b2]
    else:
        owners = [w.person()]
    w.transfer(p, owners, d0, record_deed=False)
    lo = max(d0 + timedelta(days=2000), date(2005, 1, 1))
    hi = TODAY - timedelta(days=60)
    if r.random() < 0.35 and lo < hi:
        d1 = rand_date(r, lo, hi)
        if r.random() < 0.12:
            sq = r.choice([50, 75, 100, 150, 200, 250])
            w.transfer(p, [w.person()], d1, consideration=price(r, 12000, 40000, d1.year) * sq,
                       mutated=False, partial={"plot": r.randint(1, 120), "sq_yd": sq})
        else:
            buyer = [w.company()] if r.random() < 0.1 else [w.person()]
            cons = round_inr(price(r, 3e6, 1.2e7, d1.year) * (a["bigha"] + a["biswa"] / 20))
            w.transfer(p, buyer, d1, consideration=cons, mutated=r.random() < 0.75)
    if r.random() < 0.1:
        cur = p["periods"][-1]
        created = rand_date(r, cur["from"] + timedelta(days=30), TODAY - timedelta(days=30))
        if created < TODAY:
            w.charge(p, cur["owners"][0], "Lotus Co-operative Bank", round_inr(r.uniform(5e5, 5e6)), created)


# ---------------------------------------------------------------- derived truth
def is_active(c, on=TODAY):
    return c["created"] <= on and (c["satisfied"] is None or c["satisfied"] > on)


def compute_flags(w, p):
    flags = []
    name = lambda pid: w.parties[pid]["name"]
    if p["area_type"] == "rural":
        last = p["periods"][-1]
        recorded = [x for x in p["periods"] if x["mutated"]][-1]
        if not last["mutated"]:
            if last["partial"]:
                flags.append(("partial_khasra_sale", "high",
                              f"Plot sold out of khasra by deed {last['deed']}; DLRC still records "
                              f"{', '.join(map(name, recorded['owners']))} for the whole khasra"))
            else:
                flags.append(("owner_mismatch", "high",
                              f"Deed {last['deed']} transferred to {', '.join(map(name, last['owners']))}; "
                              f"DLRC still records {', '.join(map(name, recorded['owners']))}"))
        for x in p["periods"]:
            if x["deed"] and x["mutated"] and not x["partial"] and x.get("mutation_date") and x["mutation_date"] < x["from"]:
                flags.append(("ownership_date_conflict", "high",
                              f"DLRC mutation dated {fmt(x['mutation_date'], 'iso')} precedes deed {x['deed']} "
                              f"dated {fmt(x['from'], 'iso')}"))
    active = [c for c in p["charges"] if is_active(c)]
    if len(active) > 1:
        flags.append(("multiple_active_charges", "medium",
                      f"{len(active)} active charges: " + ", ".join(f"{c['charge_key']} ({c['lender']})" for c in active)))
    for d in p["deeds"]:
        if d["deed_type"] not in TRANSFER_DEEDS:
            continue
        for c in p["charges"]:
            if c["borrower"] in d["sellers"] and is_active(c, d["date"]):
                flags.append(("sale_with_active_charge", "high",
                              f"{name(c['borrower'])} transferred the property by {d['reg_no']} on "
                              f"{fmt(d['date'], 'iso')} while {c['charge_key']} ({c['lender']}) was unsatisfied"))
    for c in p["charges"]:
        if c["in_cersai"] and c["in_mca"] and c["amount"] != c["mca_amount"]:
            flags.append(("charge_amount_mismatch", "medium",
                          f"{c['charge_key']}: CERSAI Rs {inr_commas(c['amount'])} vs MCA21 Rs {inr_commas(c['mca_amount'])}"))
        if c["in_mca"] and not c["in_cersai"] and (c["satisfied"] is None or c["satisfied"] > CERSAI_START):
            flags.append(("charge_only_in_mca21", "info", f"{c['charge_key']} is filed with MCA21 but not CERSAI"))
    return flags


def canonical_address(p):
    a = p["addr"]
    if p["area_type"] == "urban":
        return f"{a['house']}, {a['colony']}, Delhi {a['pin']}"
    return f"Khasra {a['khasra']}, Village {a['village']}, {a['district']} Delhi ({a['bigha']}-{a['biswa']} bigha-biswa)"


# ---------------------------------------------------------------- write everything
def write_csv(path, rows, fields):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        wr = csv.DictWriter(f, fieldnames=fields)
        wr.writeheader()
        wr.writerows(rows)


def emit(w, out):
    r = random.Random(w.seed + 1)  # separate stream so noise doesn't shift the world
    doris, dlrc, cersai, mca, matches = [], [], [], [], []
    si_seq, asset_seq, mca_seq = 0, 0, 0

    def emit_orphans():
        nonlocal si_seq, asset_seq
        for o in w.orphans:
            si_seq += 1
            asset_seq += 1
            ref = f"4000{si_seq + 10000:08d}"
            row = {"security_interest_id": ref, "asset_id": f"2000{asset_seq + 50000:08d}",
                   "borrower_name": o["borrower_name"], "borrower_type": o["borrower_type"],
                   "secured_creditor": o["secured_creditor"], "amount_secured_inr": inr_commas(o["amount"]),
                   "date_of_creation": fmt(o["created"], "cersai"), "date_of_satisfaction": "",
                   "status": "ACTIVE", "asset_type": o["asset_type"], "asset_address": o["asset_address"]}
            cersai.append(row)
            matches.append(("CERSAI", ref, "NONE", "unmatched", ["no_such_property"], row, o["scenario"]))

    for i, p in enumerate(w.props):
        if i == w.validation_start:  # keep earlier record IDs stable when scenarios are added
            emit_orphans()
        a = p["addr"]
        for d in p["deeds"]:
            tags = []

            def names(ids):
                out_ = []
                for i in ids:
                    s, t = render_party(w, i, r, "DORIS")
                    out_.append(s)
                    tags.extend(t)
                return "; ".join(out_)

            fp, sp = names(d["sellers"]), names(d["buyers"])
            desc, t = urban_addr_variant(a, r) if p["area_type"] == "urban" else rural_desc(a, r, d["partial"])
            tags += t
            row = {"registration_no": d["reg_no"], "sro_office": sro(p["district"])[1],
                   "registration_date": fmt(d["date"], "doris"), "deed_type": d["deed_type"],
                   "first_party": fp, "second_party": sp, "property_description": desc,
                   "consideration_inr": d["consideration"] if d["consideration"] is not None else ""}
            apply_force(row, tags, d["force"])
            doris.append(row)
            matches.append(("DORIS", row["registration_no"], p["property_id"], d["expect"] or "auto", tags, row))

        if p["area_type"] == "rural":
            rec = [x for x in p["periods"] if x["mutated"]][-1]
            for i, (pid, share) in enumerate(zip(rec["owners"], rec["shares"])):
                s, tags = render_party(w, pid, r, "DLRC")
                ref = f"ROR-{a['village'][:3].upper()}-{a['khewat']:03d}-{i + 1}"
                row = {"record_id": ref, "village": a["village"], "district": a["district"],
                       "khewat_no": a["khewat"], "khatoni_no": a["khatoni"], "khasra_no": a["khasra"],
                       "area_bigha_biswa": f"{a['bigha']}-{a['biswa']}", "owner_name": s,
                       "share": frac(share), "mutation_no": rec["mutation_no"],
                       "mutation_date": fmt(rec["mutation_date"], "dlrc"), "land_use": "Agricultural"}
                apply_force(row, tags, p.get("dlrc_force", {}).get(pid, {}))
                dlrc.append(row)
                matches.append(("DLRC", ref, p["property_id"], "auto", tags, row))

        for c in p["charges"]:
            status_closed = c["satisfied"] is not None and c["satisfied"] <= TODAY
            if c["in_cersai"]:
                si_seq += 1
                asset_seq += 1
                c["cersai_ref"] = f"4000{si_seq + 10000:08d}"
                b, tags = render_party(w, c["borrower"], r, "CERSAI")
                if c["vague"]:
                    addr, t = f"{a.get('colony', a.get('village'))}, NEW DELHI".upper(), ["vague"]
                elif p["area_type"] == "urban":
                    addr, t = urban_addr_variant(a, r, upper=True)
                else:
                    addr, t = rural_desc(a, r, upper=True)
                tags += t
                row = {"security_interest_id": c["cersai_ref"], "asset_id": f"2000{asset_seq + 50000:08d}",
                       "borrower_name": b,
                       "borrower_type": "Company" if w.parties[c["borrower"]]["party_type"] == "company" else "Individual",
                       "secured_creditor": lender_variant(c["lender"], r, upper=True),
                       "amount_secured_inr": inr_commas(c["amount"]),
                       "date_of_creation": fmt(c["created"], "cersai"),
                       "date_of_satisfaction": fmt(c["satisfied"] if status_closed else None, "cersai"),
                       "status": "SATISFIED" if status_closed else "ACTIVE",
                       "asset_type": ASSET_TYPE[p["use"]], "asset_address": addr}
                apply_force(row, tags, c["force"])
                cersai.append(row)
                matches.append(("CERSAI", c["cersai_ref"], p["property_id"],
                                c["expect"].get("CERSAI") or ("review" if "vague" in tags else "auto"), tags, row))
            if c["in_mca"]:
                mca_seq += 1
                c["mca_ref"] = f"1009{mca_seq + 20000:05d}"
                co = w.parties[c["borrower"]]
                tags = []
                part = ""
                if c["mca_particulars"]:
                    addr, tags = urban_addr_variant(a, r) if p["area_type"] == "urban" else rural_desc(a, r)
                    part = f"Equitable mortgage of immovable property at {addr}"
                else:
                    tags = ["no_property_details"]
                row = {"cin": co["cin"], "company_name": f"{co['base']} PRIVATE LIMITED".upper(),
                       "charge_id": c["mca_ref"], "charge_holder": lender_variant(c["lender"], r),
                       "amount_inr": c["mca_amount"], "date_of_creation": fmt(c["mca_created"], "mca"),
                       "date_of_satisfaction": fmt(c["satisfied"] if status_closed else None, "mca"),
                       "status": "Closed" if status_closed else "Open", "property_particulars": part}
                apply_force(row, tags, c["mca_force"])
                if c["mca_created"] != c["created"]:
                    tags.append("date_differs_across_registries")
                mca.append(row)
                matches.append(("MCA21", c["mca_ref"], p["property_id"],
                                c["expect"].get("MCA21") or ("auto" if part else "review"), tags, row))

    if w.validation_start >= len(w.props):
        emit_orphans()

    # Deliberately broken copies of real records: schema validation must reject them.
    for dup in w.broken_doris:
        src_row = next(m[5] for m in matches if m[0] == "DORIS" and m[1] == dup["copy_of"])
        row = {**src_row, **dup["changes"]}
        doris.append(row)
        matches.append(("DORIS", row["registration_no"], dup["property_id"], "rejected", dup["tags"], row,
                        dup["scenario"]))

    for rows in (doris, dlrc, cersai, mca):
        r.shuffle(rows)  # source order must not leak which records belong together
    position = {id(row): n for rows in (doris, dlrc, cersai, mca) for n, row in enumerate(rows, start=2)}
    first_scenario = {}
    for sid, pid, *_ in w.scenarios:
        first_scenario.setdefault(pid, sid)

    src = out / "sources"
    write_csv(src / "doris_deeds.csv", doris, list(doris[0]))
    write_csv(src / "dlrc_ror.csv", dlrc, list(dlrc[0]))
    write_csv(src / "cersai_search.csv", cersai, list(cersai[0]))
    write_csv(src / "mca21_charges.csv", mca, list(mca[0]))

    # ---------------- answer key
    key = out / "answer_key"
    write_csv(key / "matches.csv",
              [{"source": m[0], "source_ref": m[1], "row_number": position[id(m[5])], "property_id": m[2],
                "expected_status": m[3], "scenario": (m[6] if len(m) > 6 else None) or first_scenario.get(m[2], ""),
                "matching_challenges": "|".join(sorted(set(m[4])))} for m in matches],
              ["source", "source_ref", "row_number", "property_id", "expected_status", "scenario",
               "matching_challenges"])

    name = lambda pid: w.parties[pid]["name"]
    props_rows, flag_rows, charge_rows = [], [], []
    for p in w.props:
        cur = p["periods"][-1]
        rec = [x for x in p["periods"] if x["mutated"]][-1] if p["area_type"] == "rural" else None
        fl = compute_flags(w, p)
        flag_rows += [{"property_id": p["property_id"], "flag_type": f, "severity": s, "detail": d} for f, s, d in fl]
        active = [c for c in p["charges"] if is_active(c)]
        props_rows.append({
            "property_id": p["property_id"], "area_type": p["area_type"], "use": p["use"],
            "district": p["district"], "locality": p["locality"], "canonical_address": canonical_address(p),
            "area_sq_m": p["area_sq_m"],
            "current_owners": "; ".join(f"{name(o)} ({frac(s)})" for o, s in zip(cur["owners"], cur["shares"])),
            "owners_per_dlrc": "; ".join(name(o) for o in rec["owners"]) if rec else "",
            "deed_count": len(p["deeds"]), "active_charges": len(active),
            "active_charge_total_inr": sum(c["amount"] for c in active),
            "flags": "|".join(sorted({f for f, _, _ in fl}))})
        for c in p["charges"]:
            charge_rows.append({
                "charge_key": c["charge_key"], "property_id": p["property_id"],
                "borrower_party_id": c["borrower"], "borrower_name": name(c["borrower"]), "lender": c["lender"],
                "amount_inr": c["amount"], "mca_amount_inr": c["mca_amount"] if c["in_mca"] else "",
                "created_on": fmt(c["created"], "iso"), "satisfied_on": fmt(c["satisfied"], "iso"),
                "status": "active" if is_active(c) else "satisfied",
                "cersai_ref": c.get("cersai_ref", ""), "mca_ref": c.get("mca_ref", "")})
    write_csv(key / "properties.csv", props_rows, list(props_rows[0]))
    write_csv(key / "flags.csv", flag_rows, ["property_id", "flag_type", "severity", "detail"])
    write_csv(key / "charges.csv", charge_rows, list(charge_rows[0]))
    write_csv(key / "parties.csv",
              [{"party_id": k, "party_type": v["party_type"], "canonical_name": v["name"],
                "father_name": v.get("father", ""), "cin": v.get("cin", "")} for k, v in w.parties.items()],
              ["party_id", "party_type", "canonical_name", "father_name", "cin"])

    demo = out / "demo"
    write_csv(demo / "scenarios.csv",
              [{"scenario": s, "property_id": pid, "title": t, "what_to_show": d} for s, pid, t, d in w.scenarios],
              ["scenario", "property_id", "title", "what_to_show"])
    write_csv(demo / "demo_queries.csv",
              [{"input_type": k, "search_input": q, "expected_property_ids": e, "why": n} for k, q, e, n in w.queries],
              ["input_type", "search_input", "expected_property_ids", "why"])

    return {"properties": len(w.props), "parties": len(w.parties), "doris": len(doris), "dlrc": len(dlrc),
            "cersai": len(cersai), "mca21": len(mca), "flags": len(flag_rows),
            "expected_auto": sum(1 for m in matches if m[3] == "auto"),
            "expected_review": sum(1 for m in matches if m[3] == "review"),
            "expected_unmatched": sum(1 for m in matches if m[3] == "unmatched"),
            "expected_rejected": sum(1 for m in matches if m[3] == "rejected")}


def main():
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent / "output"
    n_bulk = int(sys.argv[2]) if len(sys.argv) > 2 else 150
    seed = int(sys.argv[3]) if len(sys.argv) > 3 else SEED  # another seed = a held-out dataset
    w = World(seed)
    handcrafted(w)
    for _ in range(n_bulk):
        (bulk_urban if w.r.random() < 0.7 else bulk_rural)(w)
    validation_scenarios(w)  # after the bulk data, so adding scenarios never reshuffles it
    for p in w.props:  # loans closed before CERSAI went live were never registered there
        for c in p["charges"]:
            if c["satisfied"] is not None and c["satisfied"] <= CERSAI_START:
                c["in_cersai"] = False
    stats = emit(w, out)
    print(f"Wrote dataset to {out}")
    for k, v in stats.items():
        print(f"  {k:>20}: {v}")


if __name__ == "__main__":
    main()
