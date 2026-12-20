"""Import energy-label data for the appliance efficiency card (#22).

The curated seed in ``scripts/seed/appliance_efficiency.csv`` is loaded with
``scripts/import_appliance_efficiency.py``. The same importer accepts any CSV or
JSON with the same columns, so a future EPREL export can be loaded unchanged.

* ``appliance_efficiency/{sha1(brand|model)}`` is stable: importing twice never
  duplicates a label.
* A row without a real energy class and annual consumption is rejected, never
  stored with invented numbers.
* ``dry_run`` computes the same report without writing anything.
"""

from __future__ import annotations

import dataclasses
import pathlib
from typing import Any

import appliance_efficiency
import catalogue_import

COLLECTION = appliance_efficiency.COLLECTION
FIELDS = ("brand", "model", "category", "energy_class", "annual_kwh", "water_l", "noise_db", "source")


class RowError(ValueError):
    """A row that cannot be imported; the message is shown in the report."""


def _number(row: dict[str, Any], field: str) -> float | None:
    raw = str(row.get(field) or "").strip().replace(",", ".")
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        raise RowError(f"{field} must be a number") from None


def normalise(row: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Return (document id, document) for one row, or raise ``RowError``."""
    brand = str(row.get("brand") or "").strip()
    model = str(row.get("model") or "").strip()
    category = str(row.get("category") or "").strip().lower()
    if not brand:
        raise RowError("brand is required")
    if not model:
        raise RowError("model is required")
    if not category:
        raise RowError("category is required")

    energy_class = str(row.get("energy_class") or "").strip().upper()
    if energy_class not in appliance_efficiency.CLASS_ORDER:
        raise RowError(f"energy_class must be one of {', '.join(appliance_efficiency.CLASS_ORDER)}")

    annual_kwh = _number(row, "annual_kwh")
    if annual_kwh is None or annual_kwh <= 0:
        raise RowError("annual_kwh is required and must be positive")

    water_l = _number(row, "water_l")
    noise_db = _number(row, "noise_db")
    if water_l is not None and water_l < 0:
        raise RowError("water_l must not be negative")
    if noise_db is not None and noise_db < 0:
        raise RowError("noise_db must not be negative")

    return appliance_efficiency.doc_id(brand, model), {
        "brand": brand,
        "model": model,
        "category": category,
        "energy_class": energy_class,
        "annual_kwh": annual_kwh,
        "water_l": int(water_l) if water_l is not None else None,
        "noise_db": int(noise_db) if noise_db is not None else None,
        "source": str(row.get("source") or "").strip() or None,
    }


@dataclasses.dataclass
class Report:
    new: list[str] = dataclasses.field(default_factory=list)
    updated: dict[str, list[str]] = dataclasses.field(default_factory=dict)
    unchanged: int = 0
    rejected: list[str] = dataclasses.field(default_factory=list)

    @property
    def failed(self) -> bool:
        return bool(self.rejected) and not (self.new or self.updated)

    def summary(self) -> str:
        return (
            f"appliance_efficiency: {len(self.new)} new, {len(self.updated)} updated, "
            f"{self.unchanged} unchanged, {len(self.rejected)} rejected"
        )

    def details(self) -> list[str]:
        lines = [f"  + {doc_id}" for doc_id in self.new]
        lines += [f"  ~ {doc_id}: {', '.join(fields)}" for doc_id, fields in self.updated.items()]
        lines += [f"  ! {reason}" for reason in self.rejected]
        return lines


def import_rows(store, rows: list[tuple[int, dict[str, Any]]], *, dry_run: bool = False) -> Report:
    """Validate rows, then write the changed documents (unless ``dry_run``)."""
    existing = store.read(COLLECTION)
    report = Report()
    documents: dict[str, dict[str, Any]] = {}
    to_write: dict[str, dict[str, Any]] = {}

    for line, row in rows:
        try:
            doc_id, document = normalise(row)
        except RowError as exc:
            report.rejected.append(f"line {line}: {exc}")
            continue
        if doc_id in documents:
            report.rejected.append(f"line {line}: duplicate of {documents[doc_id]['brand']} {documents[doc_id]['model']}")
            continue
        documents[doc_id] = document

    for doc_id, document in documents.items():
        old = existing.get(doc_id)
        if old is None:
            report.new.append(doc_id)
            to_write[doc_id] = document
        else:
            changed = [field for field in FIELDS if old.get(field) != document[field]]
            if changed:
                report.updated[doc_id] = changed
                to_write[doc_id] = document
            else:
                report.unchanged += 1

    if not dry_run and to_write:
        store.write(COLLECTION, to_write)
    return report


def import_file(store, path: pathlib.Path, *, dry_run: bool = False) -> Report:
    return import_rows(store, catalogue_import.read_rows(path), dry_run=dry_run)
