"""DORIS: registered deeds (Delhi Online Registration Information System, Delhi Revenue Department)."""
from .registry import SourceSpec, register
from .schemas import Field, SourceSchema

SCHEMA = SourceSchema("DORIS", key="registration_no", fields=(
    Field("registration_no", "pattern", pattern=r"\d{4}/SR-[IVX]+/\d+/\d+"),
    Field("sro_office", required=False),
    Field("registration_date", "date", fmt="%d/%m/%Y"),
    Field("deed_type"),
    Field("first_party"),
    Field("second_party"),
    Field("property_description"),
    Field("consideration_inr", "amount", allow_empty=True),
))

SPEC = register(SourceSpec(
    source="DORIS", title="DORIS · registered deeds", schema=SCHEMA, feeds="DORIS", csv_file="doris_deeds.csv",
    permissions="Written agreement with the Delhi Revenue Department (Registration branch) for read-only "
                "access to registered-deed data, through an API or periodic export. No public API is "
                "known; DORIS must not be scraped."))
