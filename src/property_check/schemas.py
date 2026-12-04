"""Request bodies reject unknown fields, so a typo or an injected field is an error, not ignored."""
from pydantic import BaseModel, ConfigDict


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_max_length=10_000_000)
