"""MCA21: charges registered by companies with the Registrar of Companies (Ministry of Corporate Affairs)."""
from .registry import SourceSpec, register
from .schemas import Field, SourceSchema

SCHEMA = SourceSchema("MCA21", key="charge_id", fields=(
    Field("cin", "pattern", pattern=r"[UL]\d{5}[A-Z]{2}\d{4}[A-Z]{3}\d{6}"),
    Field("company_name"),
    Field("charge_id", "pattern", pattern=r"\d{5,15}"),
    Field("charge_holder"),
    Field("amount_inr", "amount"),
    Field("date_of_creation", "date", fmt="%d/%m/%Y"),
    Field("date_of_satisfaction", "date", fmt="%d/%m/%Y", allow_empty=True),
    Field("status", "enum", choices=("Open", "Closed")),
    Field("property_particulars", allow_empty=True),
))

SPEC = register(SourceSpec(
    source="MCA21", title="MCA21 · company charges", schema=SCHEMA, feeds="MCA21", csv_file="mca21_charges.csv",
    permissions="Confirm with the Ministry of Corporate Affairs whether an API or bulk-data service "
                "covers the index of charges, and its licence terms. Whether property details are "
                "included in that data is unconfirmed. The MCA portal must not be scraped."))
