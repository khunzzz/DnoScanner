from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class HarModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="allow")


class HarNameValue(HarModel):
    name: str
    value: str


class HarPostData(HarModel):
    mimeType: str = "application/octet-stream"
    text: str = ""
    encoding: str | None = None


class HarRequest(HarModel):
    method: str = Field(pattern=r"^[A-Za-z]+$")
    url: str
    httpVersion: str = "HTTP/1.1"
    headers: tuple[HarNameValue, ...] = ()
    queryString: tuple[HarNameValue, ...] = ()
    cookies: tuple[HarNameValue, ...] = ()
    postData: HarPostData | None = None


class HarContent(HarModel):
    size: int = -1
    mimeType: str = "application/octet-stream"
    text: str | None = None
    encoding: str | None = None


class HarResponse(HarModel):
    status: int = Field(ge=0, le=599)
    statusText: str = ""
    httpVersion: str = "HTTP/1.1"
    headers: tuple[HarNameValue, ...] = ()
    cookies: tuple[HarNameValue, ...] = ()
    content: HarContent = HarContent()
    redirectURL: str = ""


class HarEntry(HarModel):
    startedDateTime: datetime
    time: float = Field(default=0, ge=0)
    request: HarRequest
    response: HarResponse
    serverIPAddress: str | None = None

    @field_validator("startedDateTime")
    @classmethod
    def validate_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("HAR entry timestamp must be timezone-aware")
        return value


class HarLog(HarModel):
    version: Literal["1.2"]
    entries: tuple[HarEntry, ...]


class HarDocument(HarModel):
    log: HarLog
