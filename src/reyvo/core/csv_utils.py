"""Shared helpers for the CSV exports.

Spreadsheet programs execute cells that start with ``=``, ``+``, ``-`` or ``@``,
so every exported value is prefixed with a quote when it could be read as a
formula. Quoting alone is not enough: ``csv`` quoting only protects delimiters.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Sequence

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def safe_csv_value(value: object) -> str:
    """Render a cell so it cannot be interpreted as a spreadsheet formula."""
    text = "" if value is None else str(value)
    if text.lstrip(" \t\r\n").startswith(_FORMULA_PREFIXES):
        return f"'{text}"
    return text


def write_csv(fieldnames: Sequence[str], rows: Iterable[dict[str, object]]) -> str:
    """Serialise ``rows`` as a CSV document with a header row."""
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=list(fieldnames))
    writer.writeheader()
    for row in rows:
        writer.writerow({key: safe_csv_value(value) for key, value in row.items()})
    return output.getvalue()
