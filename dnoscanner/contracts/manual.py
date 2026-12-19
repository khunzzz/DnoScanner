from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, model_validator

from dnoscanner.contracts.traffic import BodySpec, HeaderSpec, QueryParam


class RequestEdit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    method: str | None = Field(default=None, pattern=r"^[A-Z]+$")
    path: str | None = None
    query: tuple[QueryParam, ...] | None = None
    set_headers: tuple[HeaderSpec, ...] = ()
    drop_headers: tuple[str, ...] = ()
    body: BodySpec | None = None
    clear_body: bool = False

    @model_validator(mode="after")
    def validate_edit(self) -> RequestEdit:
        if self.body is not None and self.clear_body:
            raise ValueError("Request edit cannot set and clear the body")
        if len(set(self.drop_headers)) != len(self.drop_headers):
            raise ValueError("Dropped header names must be unique")
        return self
