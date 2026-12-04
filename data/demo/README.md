# Unified land records portal: demo dataset

**Every record here is synthetic.** People, companies, lenders, registration numbers,
khasra numbers, CINs and amounts are all generated. Locality and village names are
real Delhi places, used only so the data reads realistically. No record matches a
real property, and none should be presented as real government data.

Totals: 175 properties, 350 parties, 179 DORIS deeds (one deliberately invalid), 66 DLRC
rows, 85 CERSAI records and 12 MCA21 charges. The first 13 properties are hand-built
demo scenarios, followed by seeded random background data, then the matching-validation
scenarios (S14 onwards).

Regenerate with `python3 -I tools/generate_demo_data.py data/demo` (seed 2026). Pass a
third argument, a different seed, to produce a held-out dataset for evaluation.

## Folders

| Folder | What's in it | Who uses it |
|---|---|---|
| `sources/` | Four files shaped like each portal's output. Formats, date styles and name spellings are deliberately inconsistent. Rows are shuffled so their order gives no hints. | Your ingestion connectors (the input to your system) |
| `answer_key/` | The correct answers: which source record belongs to which property, the real owners, the deduplicated loans, and the flags that should be raised | Scoring your matcher. **Never load these into the app.** |
| `demo/` | The 13 scripted scenarios, plus a search query for each with its expected result | Your demo script |

### `sources/`
| File | Mimics | Key quirks |
|---|---|---|
| `doris_deeds.csv` | DORIS registered deeds | Addresses written many ways (`B-214` / `B 214` / `H.No. B-214`, `Sector 12` / `Sec-12`), `Shri`/`Smt.` prefixes, dates as `dd/mm/yyyy` |
| `dlrc_ror.csv` | DLRC Record of Rights | Names written as `Name S/o Father`, area in bigha-biswa, fractional shares, dates as `dd-mm-yyyy`. Shows the last **mutated** owner, which may be out of date. |
| `cersai_search.csv` | CERSAI search results | Everything upper case, amounts with Indian commas (`45,00,000`), dates as `dd-Mon-yyyy`, some vague addresses. Has no loans that were closed before 2011, when CERSAI went live. |
| `mca21_charges.csv` | MCA21 index of charges | Companies only, keyed by CIN. About half the rows have no property details, so they have to be linked through the company. **[verify]** whether the public MCA index exposes property details at all. |

### `answer_key/`
- `matches.csv`: one row per source record:
  - `source_ref` and `row_number`, its position in the source file, which identifies records without an ID;
  - the correct `property_id`;
  - an `expected_status`: `auto`, `review`, `unmatched`, or `rejected` for records that must fail validation;
  - the `scenario` it belongs to;
  - `matching_challenges` tags that say what makes the record hard to match.
- `properties.csv`: the true current owners and shares, the owners according to DLRC, and the count and total of active loans.
- `charges.csv`: each loan listed once, with its CERSAI and MCA21 references. Eleven old loans appear in no source at all; that's a realistic blind spot.
- `flags.csv`: the warnings your engine should raise: `owner_mismatch`, `partial_khasra_sale`, `sale_with_active_charge`, `multiple_active_charges`, `charge_amount_mismatch`, `charge_only_in_mca21`, `ownership_date_conflict`.
- `parties.csv`: the true identity of every person and company, including father's name and CIN.

## Demo scenarios
| # | Property | What it shows | Search with |
|---|---|---|---|
| S1 | PROP-0001 | Clean record, no warnings | `C-118, Rohini Sector 9` |
| S2 | PROP-0002 | Same person, different spellings (`Rajesh Kumar Sharma` vs `RAJESH KR SARMA`) | `Rajesh Kumar Sharma` |
| S3 | PROP-0003 | Rural plot sold, but DLRC not updated → `owner_mismatch` | `Bawana 45//12` |
| S4 | PROP-0004 | Company loan in both CERSAI and MCA21; show it once | `Tarang Textiles` |
| S5 | PROP-0005 | CERSAI and MCA21 disagree on the amount → `charge_amount_mismatch` | `Neelgiri Logistics` |
| S6 | PROP-0006 | Loan repaid; shown as closed | `D-37 Lajpat Nagar 2` |
| S7 | PROP-0007 | Two active loans on one shop → `multiple_active_charges` | `Plot 9 Karol Bagh` |
| S8 | PROP-0008 | Sold while the seller's loan was still open → `sale_with_active_charge` | `2024/SR-XI/1/001280` |
| S9 | PROP-0009 | Plot carved out of farmland, not mutated → `partial_khasra_sale` | `Mundka 23//4` |
| S10 | PROP-0010 | Joint owners through a gift deed, 50/50 | `Ritu Malhotra` |
| S11–12 | PROP-0011, PROP-0012 | Two different men named Sunil Kumar Yadav; **must not** be merged | `Sunil Kumar Yadav` |
| S13 | PROP-0013 | Vague CERSAI address; should go to manual review | `Deepak Chaudhary` |

### Matching-validation scenarios
These deliberately test what a careful matcher must **not** do automatically.

| # | What it tests | Expected |
|---|---|---|
| S14 | Deed buyer in Devanagari (`मीरा जोशी`), loan in English | Both linked automatically, after transliteration |
| S15 | Land record owner in Devanagari with father's name (`बलवान सिंह पुत्र हरि राम`) | Linked automatically |
| S16 | A loan's address is the neighbour's house (M-41, not M-14) | Review, suggesting M-14; never linked to M-41 |
| S17–18 | Two different Amit Sharmas in Dwarka Sector 12; loan address is only the locality | Review with both candidates |
| S19 | Loan address `77, PITAMPURA`: block letter missing | Review, suggesting C-77 |
| S20 | Loan dated 16 months before the borrower bought the house | Review (conflicting dates) |
| S21 | Land record mutation dated before the sale deed | `ownership_date_conflict` warning; nothing auto-resolved |
| S22 | Deed says `Khasra No. 45, Village Bawana`: no killa number | Review; not attached to 45//12 or 45//18 |
| S23 | One loan in CERSAI and MCA21 with dates 19 days apart, plus a second, different loan | Shown as two loans, not one or three |
| S24 | Copy of the C-118 deed with no registration number | Rejected at import |
| S25 | Loan address is just `NEW DELHI` | Review, suggesting the borrower's only property |
| S26 | Loan on `Z-999` Vasant Kunj, which exists in no registry | Unmatched |

## Scoring your matcher
`property-check evaluate --data data/demo` scores the engine against `answer_key/` and writes
`reports/evaluation.md` and `.json`. It reports:
- **Linking:** precision, recall and F1.
- **Volumes:** automatic coverage, review and unmatched volume.
- **Confusion matrix:** expected × engine outcome.
- **Per source and per scenario:** pass/fail results.
- **Warnings and loans:** warnings and loan de-duplication.

See `docs/MATCHING.md`.

Wrong links are worse than missed ones. A wrong link hides a loan or credits the wrong owner.

## Regenerate or scale up
```
python3 -I generate.py ./output 150
```
The second argument is the number of background properties. The same seed always
produces the same files, so the demo scenarios keep their IDs. Python 3 standard
library only; nothing to install.
