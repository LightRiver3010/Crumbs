"""Validated extraction contract. Amounts are integer cents, never floats."""
from datetime import date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

AmountBasis = Literal["unit", "line", "unknown"]
DatePrecision = Literal["timestamp", "date", "unknown"]

_NY_TZ = ZoneInfo("America/New_York")
_PROVIDER_ALIASES = {
    "ubereats": "ubereats",
    "uber eats": "ubereats",
    "uber_eats": "ubereats",
    "doordash": "doordash",
    "door dash": "doordash",
    "door_dash": "doordash",
}


def canonical_provider(provider: str | None) -> str | None:
    """Normalize known delivery provider names conservatively without guessing."""
    if not provider or not isinstance(provider, str):
        return None
    cleaned = " ".join(provider.strip().casefold().split())
    return _PROVIDER_ALIASES.get(cleaned)


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    quantity: int | None = Field(default=None, ge=1)
    price_cents: int | None = Field(default=None, ge=0)
    amount_basis: AmountBasis = "unknown"
    confirmed_unit_cents: int | None = Field(default=None, ge=0)
    confirmed_line_cents: int | None = Field(default=None, ge=0)

    @model_validator(mode="before")
    @classmethod
    def _accept_v2_aliases(cls, data):
        if not isinstance(data, dict):
            return data
        updated = dict(data)
        if "name" not in updated and updated.get("original_name") is not None:
            updated["name"] = updated.pop("original_name")
        if "price_cents" not in updated and "receipt_amount_cents" in updated:
            updated["price_cents"] = updated.pop("receipt_amount_cents")
        # Drop storage-only metadata keys when validating from a read_orders() item dict.
        for extra_key in ("line_id", "line_number", "normalized_name", "receipt_amount_cents"):
            updated.pop(extra_key, None)
        if updated.get("amount_basis") is None:
            updated["amount_basis"] = "unknown"
        return updated

    @property
    def receipt_amount_cents(self) -> int | None:
        return self.price_cents


class Order(BaseModel):
    model_config = ConfigDict(extra="forbid")
    restaurant: str | None = None
    restaurant_id: str | None = None
    provider: str | None = None
    order_reference: str | None = None
    order_date: date | None = None
    order_at: datetime | None = None
    date_precision: DatePrecision | None = None
    order_date_text: str | None = None
    total_cents: int | None = Field(default=None, ge=0)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    items: list[Item] = Field(default_factory=list)

    @model_validator(mode="after")
    def _sync_date_precision(self):
        if self.order_at is not None:
            if self.order_date is None:
                dt = self.order_at if self.order_at.tzinfo is not None else self.order_at.replace(tzinfo=_NY_TZ)
                self.order_date = dt.astimezone(_NY_TZ).date()
            if self.date_precision is None:
                self.date_precision = "timestamp"
        elif self.order_date is not None and self.date_precision is None:
            self.date_precision = "date"
        return self


class Extraction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    orders: list[Order] = Field(default_factory=list, max_length=100)
    warnings: list[str] = Field(default_factory=list)
