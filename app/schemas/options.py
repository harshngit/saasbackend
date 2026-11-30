"""Minimal read-only pickers: just what a dropdown needs."""

from pydantic import BaseModel, ConfigDict


class IdNameOption(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str


class ProductOption(IdNameOption):
    sku: str | None = None
