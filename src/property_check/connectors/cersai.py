"""CERSAI: security interests registered by banks and financial institutions (SARFAESI Act, 2002)."""
from .registry import SourceSpec, register
from .schemas import Field, SourceSchema

SCHEMA = SourceSchema("CERSAI", key="security_interest_id", fields=(
    Field("security_interest_id", "pattern", pattern=r"\d{5,15}"),
    Field("asset_id", required=False),
    Field("borrower_name"),
    Field("borrower_type", "enum", choices=("Individual", "Company")),
    Field("secured_creditor"),
    Field("amount_secured_inr", "amount"),
    Field("date_of_creation", "date", fmt="%d-%b-%Y"),
    Field("date_of_satisfaction", "date", fmt="%d-%b-%Y", allow_empty=True),
    Field("status", "enum", choices=("ACTIVE", "SATISFIED")),
    Field("asset_type", required=False),
    Field("asset_address"),
))

SPEC = register(SourceSpec(
    source="CERSAI", title="CERSAI · bank and FI loans", schema=SCHEMA, feeds="CERSAI",
    csv_file="cersai_search.csv",
    permissions="Registered user access with CERSAI. Searches are fee-based; terms for bulk or "
                "programmatic access must be agreed with CERSAI before any automated retrieval. "
                "Not to be automated through the public search pages."))
