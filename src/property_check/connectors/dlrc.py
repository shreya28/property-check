"""DLRC: Record of Rights for rural land (Delhi Land Records, Delhi Revenue Department)."""
from .registry import SourceSpec, register
from .schemas import Field, SourceSchema

SCHEMA = SourceSchema("DLRC", key="record_id", fields=(
    Field("record_id"),
    Field("village"),
    Field("district", required=False),
    Field("khewat_no", required=False),
    Field("khatoni_no", required=False),
    Field("khasra_no", "pattern", pattern=r"\d+\s*/{1,2}\s*\d+"),
    Field("area_bigha_biswa", "pattern", pattern=r"\d+-\d+"),
    Field("owner_name"),
    Field("share", "pattern", pattern=r"\d+(/\d+)?"),
    Field("mutation_no", required=False),
    Field("mutation_date", "date", fmt="%d-%m-%Y"),
    Field("land_use", required=False),
))

SPEC = register(SourceSpec(
    source="DLRC", title="DLRC · rural land records", schema=SCHEMA, feeds="DLRC", csv_file="dlrc_ror.csv",
    permissions="Agreement with the Delhi Revenue Department (Land Records) for read-only access to "
                "Record of Rights data, through an API or periodic export. No public API is known; "
                "the DLRC portal must not be scraped."))
