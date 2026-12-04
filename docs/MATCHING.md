# Record matching: rules, evidence, evaluation and configuration

How Property Check decides which registry records belong to the same property, how every
decision is explained and versioned, and how matching quality is measured.

> **All results in this document come from synthetic data.** They show the engine behaves as
> designed on the cases we built. They are **not** a measure of real-world accuracy, which
> needs a labelled sample of real, properly authorised and anonymised registry records.

---

## 1. Outcomes

Every source record ends in exactly one outcome:

| Outcome | Meaning |
|---|---|
| **AUTOMATIC MATCH** (`auto`) | Linked without a person. Only when the evidence is strong and consistent. |
| **HUMAN REVIEW** (`review`) | Held for a government official. Often with a suggested property or a list of candidates, but never linked until a person confirms. |
| **UNMATCHED** (`unmatched`) | No property fits. Never forced onto the nearest guess. |
| `rejected` | Failed schema validation at import (e.g. no registration number). Kept in the sync's rejection report; never matched. |

Reviewer decisions then turn `review` or `unmatched` into `confirmed` or `rejected`.

**Precision over coverage.** When the engine is unsure, it chooses review.

---

## 2. Signals and rules (algorithm 2.0.0)

### Ownership records (DORIS deeds, DLRC land records)
These define properties.
- **DLRC:** keyed by village + khasra.
- **DORIS:** keyed by village + khasra (rural), or by house/plot number + locality + PIN (urban).

| Situation | Outcome |
|---|---|
| Full khasra (`45//12`) or house number with locality | `auto` |
| Khasra without its killa (`Khasra No. 45, Village Bawana`) | `review`, listing every parcel in that rectangle. The deed is not attached to any parcel, and ownership is not inferred. |
| No house or plot number | `review` |
| No registration number | `rejected` at import |

### Loan records (CERSAI, MCA21)

| Signal | How it's used |
|---|---|
| **Address** | Similarity of the house number, locality and PIN to the property (weight `address_weight`, default 0.6). |
| **PIN code** | A conflicting PIN sends the record to review even if the house and locality match. |
| **Ownership on the loan date** | The borrower must match an owner on the loan's creation date, plus `ownership_grace_days` (default 30) for loans registered just before the sale deed. Weight is `1 - address_weight`. |
| **Ownership at any time** | Distinguishes "never an owner" from "owner at a different time". |
| **Borrower–property relationship** | If the address points to someone else's property and the borrower owns a different one, the record goes to review with both as candidates. |
| **Same loan in the other registry** | Used when there's no address: a CERSAI and MCA21 record with the same borrower and lender, created within `same_charge_days`, are one loan. |
| **Names** | Normalised: honorifics, initials, `Kr.`, surname first, common spelling variants, phonetic keys, and father's name (`S/o`, `पुत्र`) when both records have one. Devanagari is transliterated locally first. |

**A loan record is linked automatically only if all of these hold:**
1. The address has a house or plot number (or full khasra), and it matches a property at or above `address_ok` (default 0.50).
2. The PIN code doesn't conflict.
3. The borrower matches an owner at or above `name_ok` (default 0.70) **on the loan date**.

**Everything else goes to review or stays unmatched:**

| Situation | Outcome |
|---|---|
| Address matches, borrower owned it but **not on the loan date** (e.g. loan before purchase) | `review`: conflicting dates, never auto-resolved |
| Address matches someone else's property, and the borrower owns another | `review`, with candidates |
| Address matches, borrower never recorded there | `review` |
| Incomplete address (locality only, number without block letter, `NEW DELHI`) | `review` if exactly one property's owner matches; `review` with candidates if several do; `unmatched` if none |
| No address (MCA21 without particulars) | Same as incomplete, but needs a strong name match (`name_strong`) |
| No property at that address | `unmatched` |

### Warnings
The warnings are:
- `owner_mismatch`
- `partial_khasra_sale`
- `sale_with_active_charge`
- `multiple_active_charges`
- `charge_amount_mismatch`
- `charge_only_in_mca21`
- **new:** `ownership_date_conflict`, raised when the land record shows the buyer as owner from a date **before** the sale deed. Both records are kept unchanged, and nothing is auto-resolved.

A warning can only be raised once its records are linked. While a record waits in review, its warnings wait too.

---

## 3. Evidence for every decision

Each decision stores a structured evidence object (`record_links.details.evidence`), shown in the
review queue and in each report's "Source records" section:

```json
{
  "algorithm_version": "2.0.0",
  "outcome": "review",
  "confidence": 0.94,
  "confidence_band": "medium",
  "signals": [
    {"name": "address", "score": 1.0, "weight": 0.6, "verdict": "supports", "detail": "address similarity 1.00 to H/77, Model Town, Delhi - 110009"},
    {"name": "ownership_on_loan_date", "score": 0.0, "weight": 0.4, "verdict": "against", "detail": "no owner on 2019-01-10 (+30 days) matches the borrower"},
    {"name": "ownership_ever", "score": 1.0, "weight": null, "verdict": "supports", "detail": "..."}
  ],
  "reasons": ["The address matches and the borrower is recorded on this property, but not as owner on the loan date. The dates conflict; a person must decide."],
  "candidates": ["P-000167"]
}
```

**Confidence bands:**

| Band | When |
|---|---|
| `high` | Automatic |
| `medium` | Review with a single suggestion |
| `low` | Review with several candidates |
| `none` | Unmatched |
| `reviewed` | Decided by a person |

Reviewer decisions add their reason to the list and keep the engine's evidence.

**Original script:** names transliterated from Devanagari keep it in reports, for example
`Mira Joshi (मीरा जोशी)`. Matching uses only the transliteration. Source records are never modified.

---

## 4. Configuration and versioning

### Where thresholds live
- **`config/matching.toml`:** the thresholds and the algorithm version they're for. It contains no secrets. **This file is a proposal.**
- **Table `matching_configs`:** the configuration actually in force. Exactly one row is active.
  - Rows can't be edited or deleted; a database trigger allows only deactivation.
  - The first rebuild on a fresh database activates the file's values (recorded as `system`).

### Changing thresholds
```bash
property-check evaluate --config config/matching.toml   # measure on the synthetic answer key
property-check matching diff                            # which stored decisions would change (read-only)
property-check matching activate --note "why"           # switch; logged in audit_log and decision history
property-check matching show                            # what's in force
property-check matching history [--source CERSAI --ref 400000010082]
```

### What happens on a change
- **Editing the file changes nothing** until it is activated. A test proves this.
- **Activating** re-matches everything with the new thresholds. Every decision that changes gets a history row with cause `config_activated`, and the number of changes equals what `diff` predicted.
- **Upgrading the algorithm** (a code change that bumps `ALGORITHM_VERSION`) **pauses re-matching**. Until a config for the new version is activated:
  - recompute refuses and changes nothing;
  - imports still store the new source records;
  - review decisions return an error;
  - the admin Sources page shows a warning.

### Decision history
`match_decision_history` is append-only (database trigger). It logs every change to a record's
outcome. Each row holds the record, the old and new outcome and property, the cause, the
algorithm version, the config ID, the source record's version and the full evidence.

| Cause | When |
|---|---|
| `new_record` | First decision for a new source record |
| `source_changed` | The record itself got a new version |
| `related_record_changed` | Another record changed the outcome (e.g. a new deed) |
| `config_activated` | Thresholds were changed |
| `review_decision` | A reviewer confirmed, rejected or reopened it |
| `record_removed` | The record no longer exists in the latest data |
| `baseline` | First entry for a decision made before decisions were versioned |

Each current decision (`record_links`) also stores `algorithm_version`, `config_id` and
`source_version`.

---

## 5. Evaluation

```bash
property-check evaluate [--data data/demo] [--config config/matching.toml] [--out reports] [--min-precision 1.0]
```

**What it runs:** the production path without a database. That is the CSV connectors, schema validation (invalid records rejected exactly as a sync would), transliteration, and then the engine. The engine never sees `answer_key/`.

**What it writes:** `reports/evaluation.md` and `reports/evaluation.json` (git-ignored).

**What it reports:**
- **Automatic linking:** precision, recall and F1, with TP, FP and FN.
- **Volumes:** automatic coverage, review volume and unmatched volume.
- **Confusion matrix:** expected × engine outcome.
- **Per source and per scenario:** results broken down, with pass/fail per scenario.
- **Warnings and loans:** flag precision and recall, plus loan de-duplication (correct merges, false merges).
- **Record lists:** every false positive, false negative, rejected record and record sent to review.

**Definitions:**
- **TP:** an automatic link to the correct property, where the answer key expects an automatic link.
- **FP:** any automatic link that shouldn't exist. That is a wrong property, or a record that should have gone to review, stayed unmatched or been rejected.
- **FN:** an expected automatic link that wasn't made.

**`--min-precision`:** makes the command fail when precision drops below the given value, so CI can gate on it.

### Synthetic dataset and answer key
`tools/generate_demo_data.py [out_dir] [bulk_count] [seed]`

Generates the four source files and a verified answer key: the true property for every source record, its expected outcome, its scenario and its matching challenges.

**Challenges covered:**
- spelling variants and transliteration (`Sharma`/`Sarma`)
- initials, `Kr.` and surname-first names
- namesakes
- Hindi deeds and land records
- incomplete and similar addresses
- conflicting ownership dates
- partial khasra numbers
- one loan in both registries, with different dates
- wrong borrower–property association
- missing registration number
- orphan loans

### Results on 4 December 2026 (synthetic data only)

**`data/demo` (seed 2026; the dataset the rules were developed against):**

| | |
|---|---|
| Records | 342 |
| Automatic | 325 |
| Review | 15 |
| Unmatched | 1 |
| Rejected | 1 |
| Precision | 100% (TP 325, FP 0) |
| Recall | 100% (FN 0) |
| F1 | 100% |
| Automatic coverage | 95.0% |
| Review volume | 4.4% |
| Unmatched volume | 0.3% |
| Warnings | 13 of 13, 0 spurious |
| Loans in both registries merged | 8 of 8, 0 false merges |
| Scenarios passed | 26 of 26 |
| Review suggestions correct | 11 of 11 |

**Held-out synthetic datasets** (other seeds, about twice the background data, not used for tuning):

| Seed | Records | Automatic | Review | Precision | Recall | Warnings raised | Warnings waiting on review |
|---|---|---|---|---|---|---|---|
| 7 | 624 | 594 | 28 | 100% | 100% | 27 of 28 | 1 |
| 11 | 633 | 607 | 24 | 100% | 100% | 34 of 36 | 2 |
| 99 | 636 | 611 | 23 | 100% | 100% | 30 of 30 | 0 |

On these datasets the only warnings not raised belonged to company loans with no address that
the engine correctly held for review, because the company owns several properties. They appear
once a reviewer resolves them.

**Why 100% here doesn't mean 100% in reality:**
- **Same generator:** the held-out data comes from the same generator, so it has the same kinds of noise the rules were written for.
- **Real data will be messier:** real registries will have spellings, formats and errors we haven't modelled.
- **What it does show:** the rules are consistent, the evaluation can detect errors, and nothing regressed.
  - A deliberately loose config produced 2 false positives; a strict one produced 34 false negatives (both are tests).
  - Eight deliberate code breakages were each caught by the test suite.

---

## 6. Known limits
- **Synthetic data only:** there is no labelled real-world data yet. Before any automatic link is trusted in production, label a real, anonymised sample and run `evaluate` on it.
- **Approximate transliteration:** Devanagari is converted with a standard scheme (e.g. `Balavan Sinh`); name matching tolerates this, but it hasn't been checked on real records.
- **Never auto-matched:** OCR text from scanned deeds isn't matched automatically yet; it should always go to review.
- **Full rebuild:** recompute rebuilds everything on each change, which is fine for the demo but not for city-scale data.
- **Historical decisions aren't re-explained:** history rows keep the evidence at the time, but older algorithm versions can't be re-run once their code is replaced.
