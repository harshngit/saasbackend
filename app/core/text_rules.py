"""Shared input rules for names and codes (warehouses, products, brands, variants, roles,
users, SKUs).

- A name is trimmed and its inner runs of whitespace collapse to one space; a name that
  is empty or only spaces is refused.
- Two names are "the same" when they match after that, ignoring case: `Sales Officer`,
  `sales officer` and ` SALES   OFFICER ` are one name (`name_key`).
- An optional code / SKU is trimmed; blank or only spaces is stored as null.

Existing rows are never rewritten by these rules: they apply to what is sent from now on,
and duplicate checks compare against existing rows through the same key.
"""
import re

_SPACES = re.compile(r"\s+")


def clean_name(value: str, label: str = "Name") -> str:
    """Trimmed, inner whitespace collapsed; ValueError when nothing is left."""
    cleaned = _SPACES.sub(" ", value or "").strip()
    if not cleaned:
        raise ValueError(f"{label} cannot be blank")
    return cleaned


def clean_optional_name(value: str | None, label: str = "Name") -> str | None:
    return None if value is None else clean_name(value, label)


def name_key(value: str | None) -> str:
    """What two names are compared by: collapsed whitespace, trimmed, casefolded."""
    return _SPACES.sub(" ", value or "").strip().casefold()


def clean_code(value: str | None) -> str | None:
    """Trimmed code / SKU; blank or whitespace-only becomes None."""
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def code_key(value: str | None) -> str:
    return (value or "").strip().casefold()
