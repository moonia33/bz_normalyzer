"""Savybių / variantų pavadinimų ir reikšmių vertimų žodynas (AttributeTranslation).

Verčiama ne per prekę, o kiekviena unikali reikšmė vieną kartą (`translate_attributes`).
Eksportas (`build_catalog_payload`) užkrauna žodyną ir prideda lt/pl prie feature
`name_translations` / `value_translations` bei option vertimų.
"""

from __future__ import annotations

import re

NAME = "name"
VALUE = "value"

_TABLE: dict[tuple[str, str, str], dict[str, str]] | None = None
_WORDS = re.compile(r"[^\W\d_]{3,}")
_UNITS = re.compile(r"\b(?:mm|cm|kg|lbs?|pcs|ft|oz|x*l|xs)\b", re.IGNORECASE)


def axis_key(axis: str) -> str:
    return str(axis or "").strip().lower().replace("_", "-")


def translatable(text) -> bool:
    """Ar reikšmėje yra žodžių (ne tik skaičiai, vienetai, dydžių žymėjimai)."""
    return bool(_WORDS.search(_UNITS.sub(" ", str(text or ""))))


def load() -> None:
    global _TABLE
    from apps.catalog.models import AttributeTranslation

    table: dict[tuple[str, str, str], dict[str, str]] = {}
    rows = AttributeTranslation.objects.exclude(text="").values_list(
        "kind", "axis", "source", "language", "text"
    )
    for kind, axis, source, language, text in rows:
        table.setdefault((kind, axis, source), {})[language] = text
    _TABLE = table


def clear() -> None:
    global _TABLE
    _TABLE = None


def lookup(kind: str, axis: str, source) -> dict[str, str]:
    """{kalba: vertimas} arba {} (žodynas neužkrautas / vertimo nėra)."""
    if not _TABLE or not source:
        return {}
    return dict(_TABLE.get((kind, axis_key(axis), str(source).strip()), {}))
