"""Offline inputs for --agymr-check-filter. Never send the workbook upstream."""

from __future__ import annotations

import json
from importlib import metadata
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from .rules import TERMS


def _xlsx(path: Path):
    """Read the term and status columns of the A814401 registration export."""
    with ZipFile(path) as book:
        strings = []
        if "xl/sharedStrings.xml" in book.namelist():
            strings = ["".join(t.text or "" for t in item.iterfind(".//{*}t"))
                       for item in ET.fromstring(book.read("xl/sharedStrings.xml"))]
        sheet = ET.fromstring(book.read("xl/worksheets/sheet1.xml"))

    def value(cell):
        if cell.get("t") == "inlineStr":
            return "".join(t.text or "" for t in cell.iterfind(".//{*}t"))
        raw = cell.findtext("{*}v") or ""
        return strings[int(raw)] if cell.get("t") == "s" else raw

    active, removed = [], []
    for row in sheet.iterfind(".//{*}row"):
        cells = {c.get("r", "").rstrip("0123456789"): value(c) for c in row.findall("{*}c")}
        term, status = cells.get("C", ""), cells.get("D", "")
        if (term, status) in (("", ""), ("词包入库数据", "是否入库")):
            continue
        if not term.strip() or status not in ("已入库", "已移除"):
            raise ValueError("Unexpected registration row")
        (active if status == "已入库" else removed).append(term)
    if not active:
        raise ValueError("Empty word list")
    return active, removed


def load(path: Path | None = None):
    try:
        if path is not None:
            active, removed = _xlsx(path)
        else:
            # Support older local codexmr installations as regression inputs.
            source = metadata.distribution("codexmr").locate_file("codexmr/assets/wordlist.json")
            data = json.loads(source.read_text(encoding="utf-8"))
            active, removed = data["active"], data["removed"]
            active = list(dict.fromkeys([*active, *TERMS]))
        # An old removal row can coexist with a later, active registration.
        current = {word.casefold() for word in active}
        return active, [word for word in removed if word.casefold() not in current]
    except (OSError, BadZipFile, ET.ParseError, IndexError, KeyError, ValueError,
            TypeError, AttributeError, metadata.PackageNotFoundError) as exc:
        if path is not None:
            raise ValueError("Expected an A814401 .xlsx export with term and status in columns C/D") from exc
        raise ValueError("--all-words requires an .xlsx export or codexmr's local wordlist.json") from exc
