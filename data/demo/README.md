# Unified land records portal: demo dataset

**Every record here is synthetic.** People, companies, lenders, registration numbers,
khasra numbers, CINs and amounts are all generated. Locality and village names are
real Delhi places, used only so the data reads realistically. No record matches a
real property, and none should be presented as real government data.

Totals: 163 properties, 327 parties, 166 DORIS deeds, 63 DLRC rows, 75 CERSAI
records and 10 MCA21 charges. The first 13 properties are hand-built demo
scenarios; the rest are seeded random background data.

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
- `matches.csv`: one row per source record, with the correct `property_id`, an `expected_status` (`auto`, `review` or `unmatched`), and `matching_challenges` tags that say what makes the record hard to match.
- `properties.csv`: the true current owners and shares, the owners according to DLRC, and the count and total of active loans.
- `charges.csv`: each loan listed once, with its CERSAI and MCA21 references. Eleven old loans appear in no source at all; that's a realistic blind spot.
- `flags.csv`: the warnings your engine should raise: `owner_mismatch`, `partial_khasra_sale`, `sale_with_active_charge`, `multiple_active_charges`, `charge_amount_mismatch`, `charge_only_in_mca21`.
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

There is also one CERSAI record (`VIKRAM SEHGAL`, Vasant Kunj `Z-999`) that matches no
property. It should end up as unmatched, not be forced onto the nearest guess.

## Scoring your matcher
Compare your links against `answer_key/matches.csv`:
- **Precision**: of the records you auto-linked, how many went to the right property?
- **Recall**: of the records marked `auto`, how many did you link correctly?
- **Review routing**: did the `review` and `unmatched` records stay out of auto-linking?

Wrong links are worse than missed ones. A wrong link hides a loan or credits the wrong owner.

## Regenerate or scale up
```
python3 -I generate.py ./output 150
```
The second argument is the number of background properties. The same seed always
produces the same files, so the demo scenarios keep their IDs. Python 3 standard
library only; nothing to install.
