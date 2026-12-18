from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict


class StorageStateModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class StorageCookie(StorageStateModel):
    name: str
    value: str
    domain: str
    path: str = "/"
    expires: float = -1
    httpOnly: bool = False
    secure: bool = False
    sameSite: Literal["Strict", "Lax", "None"] = "Lax"


class StorageValue(StorageStateModel):
    name: str
    value: str


class StorageOrigin(StorageStateModel):
    origin: str
    localStorage: tuple[StorageValue, ...] = ()


class StorageState(StorageStateModel):
    cookies: tuple[StorageCookie, ...] = ()
    origins: tuple[StorageOrigin, ...] = ()
