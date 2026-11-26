import json
import re
from datetime import datetime
from typing import Annotated, Any, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

KEY = re.compile(r"^[a-z][a-z0-9_.:-]{0,59}$")
MAX_VALUE_BYTES = 16384


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PreferencesOut(BaseModel):
    data: dict[str, Any]
    updated_at: datetime | None


class PreferencesPatch(Strict):
    """Set some keys and remove others in one call. Every other key is left as it is, so two
    browser tabs changing different settings do not undo each other."""

    values: Annotated[dict[str, Any], Field(max_length=60)] = {}
    remove: Annotated[list[str], Field(max_length=60)] = []

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not self.values and not self.remove:
            raise ValueError("send values to set or keys to remove")
        for key in [*self.values, *self.remove]:
            if not KEY.match(key):
                raise ValueError(
                    "a key starts with a lowercase letter and uses lowercase letters, digits and "
                    "_ . : - (at most 60 characters)"
                )
        if set(self.values) & set(self.remove):
            raise ValueError("a key cannot be both set and removed")
        for key, value in self.values.items():
            if len(json.dumps(value)) > MAX_VALUE_BYTES:
                raise ValueError(f"the value of '{key}' is too large")
        return self
