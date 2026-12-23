"""Excel „Conversions SEA“ zellgenau befüllen (Microsoft Graph, Excel-Arbeitsmappen-API).

Warum zellgenau: Wer die ganze Datei herunterlädt und wieder hochlädt, überschreibt alles, was Chris in der Zwischenzeit
eingetragen hat. Hier wird jede Zelle einzeln über die Arbeitsmappen-API gesetzt; alle anderen Zellen bleiben unberührt,
auch wenn die Datei gerade geöffnet ist.

Was geschrieben wird (nur Werte, die das Cockpit selbst aus Lexoffice über die Angebotsverknüpfung kennt):
    Angebotssumme / Angebotsbeleg, Auftragswert (gewonnen) / Beleg A, Beleg B (Rechnungen),
    Umsatz (= Nettoumsatz, Grundlage der Margenformel „Erlös“ und des ROAS; ältere Fassung: Beschriftung „Status“).
Neue Ads-Leads (Kanal google/microsoft), die noch keine Spalte haben, bekommen rechts eine neue Spalte mit Datum,
Vorname, Nachname, E-Mail, Unternehmen und Trello-Link.
Schutzregeln: Eine Zelle wird nur beschrieben, wenn sie leer ist oder noch genau den Wert enthält, den das Cockpit zuletzt
geschrieben hat (Tabelle excel_cell_writes). Von Hand geänderte Zellen bleiben stehen und werden als Konflikt
protokolliert. Es wird nie ein leerer Wert oder 0 geschrieben, keine Zeile und keine Spalte gelöscht, nichts umsortiert.
Fehlende Zeilen (z. B. „Angebotssumme“) werden unten angehängt, Beschriftung in Spalte A.
Zugriff: App-Registrierung mit Sites.Selected, Rolle „write“ auf die Site (Leserecht allein reicht nicht).
"""
from __future__ import annotations

import datetime as dt
import logging
import re
from typing import Any
from urllib.parse import quote

import httpx
from openpyxl.utils import column_index_from_string, get_column_letter
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import ExcelCellWrite, Lead, utcnow
from . import sea_excel

log = logging.getLogger(__name__)
GRAPH = sea_excel.GRAPH
ADS_CHANNELS = ("google", "microsoft")

# Beschriftung in Spalte A → (Suchpräfix, Lead-Feld, Art). Präfixe sind kollisionsfrei gewählt.
VALUE_ROWS = [
    ("Angebotssumme", "angebotssumme", "offer_value", "num"),
    ("Angebotsbeleg", "angebotsbeleg", "offer_ref", "doc"),
    ("Auftragswert (gewonnen)", "auftragswert", "value", "num"),
    ("Beleg A", "beleg a", "value_ref", "doc"),
    ("Beleg B", "beleg b", "revenue_ref", "doc"),
    ("Umsatz", "=net", "revenue", "num"),  # Nettoumsatz: Zeile „Umsatz“ (oder alt „Status“), genaue Beschriftung
]
REF_OF = {"offer_value": "offer_ref", "value": "value_ref", "revenue": "revenue_ref"}


class Workbook:
    """Zugriff auf die eine Arbeitsmappe; nur Lesen des benutzten Bereichs und Setzen einzelner Zellen."""

    def __init__(self, client: httpx.Client | None = None):
        self.client = client or httpx.Client(headers={"Authorization": f"Bearer {sea_excel._token()}"}, timeout=60)
        site = self._get(f"{GRAPH}/sites/{settings.sea_excel_site}")
        item = self._get(f"{GRAPH}/sites/{site['id']}/drive/root:/{quote(settings.sea_excel_path)}")
        self.base = f"{GRAPH}/sites/{site['id']}/drive/items/{item['id']}/workbook"
        sheet = self._get(f"{self.base}/worksheets")["value"][0]
        self.sheet = f"{self.base}/worksheets/{quote(sheet['id'], safe='')}"

    def _get(self, url: str) -> dict[str, Any]:
        r = self.client.get(url)
        r.raise_for_status()
        return r.json()

    def used_values(self) -> list[list[Any]]:
        """Werte ab A1 (Leerzeilen/-spalten vor dem benutzten Bereich werden aufgefüllt)."""
        return self._grid(self._get(f"{self.sheet}/usedRange(valuesOnly=true)"), "values")

    def used_formulas(self) -> list[list[Any]]:
        """Formeln ab A1 (bei Zellen ohne Formel steht dort der Wert)."""
        return self._grid(self._get(f"{self.sheet}/usedRange"), "formulas")

    @staticmethod
    def _grid(data: dict[str, Any], field: str) -> list[list[Any]]:
        m = re.search(r"!?\$?([A-Z]+)\$?(\d+)", (data.get("address") or "A1").split("!")[-1])
        col0, row0 = (column_index_from_string(m.group(1)), int(m.group(2))) if m else (1, 1)
        values = data.get(field) or []
        grid = [[None] * (col0 - 1) + list(row) for row in values]
        return [[None] * (len(grid[0]) if grid else 0) for _ in range(row0 - 1)] + grid

    def set(self, address: str, value: Any, kind: str = "doc") -> None:
        body = {"formulas": [[value]]} if kind == "formula" else {"values": [[value]]}
        r = self.client.patch(f"{self.sheet}/range(address='{address}')", json=body)
        r.raise_for_status()


def _cell(grid: list[list[Any]], row: int, col: int) -> Any:
    if row - 1 < len(grid) and col - 1 < len(grid[row - 1]):
        return grid[row - 1][col - 1]
    return None


def _empty(v: Any) -> bool:
    return v is None or str(v).strip() == ""


def _same(a: Any, b: Any, kind: str) -> bool:
    if kind == "num":
        na, nb = sea_excel._num(a), sea_excel._num(b)
        return na is not None and nb is not None and abs(na - nb) < 0.005
    return str(a or "").strip() == str(b or "").strip()


def _doc_text(ref: str) -> str:
    """„lexoffice:B RE0100,-GS0001“ → „RE0100, -GS0001“"""
    return re.sub(r"^lexoffice:[A-Z]\s*", "", ref or "").replace(",", ", ").strip()


def _split_name(name: str) -> tuple[str, str]:
    parts = (name or "").split()
    return (" ".join(parts[:-1]), parts[-1]) if len(parts) > 1 else ((parts[0] if parts else ""), "")


MARGIN_FORMULA = re.compile(r"^=\$?([A-Z]+)\$?(\d+)\s*\*\s*([\d.,]+)$")


def plan(session: Session, grid: list[list[Any]], formulas: list[list[Any]] | None = None) -> tuple[list[tuple[str, str, Any, str]], list[str]]:
    """Welche Zellen sollen gesetzt werden? → ([(Adresse, Beschriftung, Wert, Art)], Hinweise). Rein, ohne Netz."""
    labels = sea_excel.label_rows(grid)
    rows = sea_excel.detect_rows(grid)
    max_row = len(grid)
    writes: list[tuple[str, str, Any, str]] = []
    notes: list[str] = []

    def row_for(label: str, prefix: str) -> int:
        nonlocal max_row
        if prefix == "=net":
            r = sea_excel.net_row(labels)
            if r:
                return r
        else:
            for lab, r in labels.items():
                if lab.startswith(prefix):
                    return r
        max_row += 1
        labels[label.lower()] = max_row
        writes.append((f"A{max_row}", "_label", label, "doc"))
        return max_row

    # vorhandene Lead-Spalten: Trello-Kurzlink und E-Mail → Spalte. Neue Spalten nur rechts der letzten Spalte, in der
    # irgendetwas steht (auch Telefon, Beträge, Notizen), damit nie in eine belegte Spalte geschrieben wird.
    by_short: dict[str, int] = {}
    by_mail: dict[str, int] = {}
    first_date = None
    width = max((len(r) for r in grid), default=1)
    last_col = max([1] + [c for c in range(2, width + 1) if any(not _empty(_cell(grid, r, c)) for r in range(1, len(grid) + 1))])
    for col in range(2, width + 1):
        mail = sea_excel._strip_label(_cell(grid, rows["email"], col)).lower()
        short = sea_excel._short(sea_excel._strip_label(_cell(grid, rows["trello"], col)))
        if short:
            by_short.setdefault(short, col)
        if "@" in mail:
            by_mail.setdefault(mail, col)
        if "@" in mail or short:
            d = sea_excel._date(_cell(grid, rows["date"], col))
            if d and (first_date is None or d < first_date):
                first_date = d

    lead_cols: set[int] = set(by_short.values()) | set(by_mail.values())
    leads = session.execute(select(Lead).where(Lead.source == "trello").order_by(Lead.created_on, Lead.id)).scalars().all()
    for lead in leads:
        has_lexo = any((getattr(lead, f) or "").startswith("lexoffice:") for f in REF_OF.values())
        col = by_short.get(sea_excel._short(lead.url)) or by_mail.get((lead.email or "").lower())
        if col is None:
            is_new_ads = lead.channel in ADS_CHANNELS and (first_date is None or lead.created_on >= first_date)
            if not is_new_ads:
                if has_lexo and lead.channel in ADS_CHANNELS:
                    notes.append(f"{lead.company or lead.name}: Lexoffice-Werte vorhanden, aber vor Beginn der Excel – nicht angelegt")
                continue
            last_col += 1
            col = last_col
            first, last = _split_name(lead.name)
            letter = get_column_letter(col)
            for key, val in (("date", lead.created_on.isoformat()), ("first", first), ("last", last), ("email", lead.email), ("company", lead.company), ("phone", lead.phone), ("trello", lead.url)):
                if val:
                    prefix = sea_excel.FIELD_PREFIX.get(key)
                    writes.append((f"{letter}{rows[key]}", f"_{key}", f"{prefix}: {val}" if prefix else val, "doc"))
            notes.append(f"{lead.company or lead.name}: neue Spalte {letter} (Ads-Lead {lead.channel}, {lead.created_on.isoformat()})")
        lead_cols.add(col)
        if not has_lexo:
            continue
        letter = get_column_letter(col)
        for label, prefix, fld, kind in VALUE_ROWS:
            ref = getattr(lead, REF_OF.get(fld, fld)) or ""
            if not ref.startswith("lexoffice:"):
                continue  # nur Werte schreiben, die aus Lexoffice über die Verknüpfung stammen
            val = round(float(getattr(lead, fld) or 0), 2) if kind == "num" else _doc_text(ref)
            if not val:
                continue  # nie 0 oder leer schreiben
            writes.append((f"{letter}{row_for(label, prefix)}", label, val, kind))

    # Margenformel „Erlös“ in jede Lead-Spalte, in der sie fehlt – nach dem Muster der vorhandenen Formel (=B18*0.2)
    margin_row = labels.get("erlös") or labels.get("erloes")
    fgrid = formulas or grid
    if margin_row:
        pattern = None
        for c in range(2, max((len(r) for r in fgrid), default=1) + 1):
            m = MARGIN_FORMULA.match(str(_cell(fgrid, margin_row, c) or "").strip())
            if m and m.group(1) == get_column_letter(c):
                pattern = (int(m.group(2)), m.group(3))
                break
        if pattern:
            for c in sorted(lead_cols):
                if _empty(_cell(fgrid, margin_row, c)) and _empty(_cell(grid, margin_row, c)):
                    letter = get_column_letter(c)
                    writes.append((f"{letter}{margin_row}", "_erloes", f"={letter}{pattern[0]}*{pattern[1]}", "formula"))
        else:
            notes.append("Erlös-Formel: kein Muster (=B18*0.2) gefunden, fehlende Formeln nicht ergänzt")
    return writes, notes


def apply(session: Session, wb: Workbook | Any, dry_run: bool = False, log_fn=None) -> dict[str, int]:
    log_fn = log_fn or (lambda s: log.info(s))
    prefix = "TROCKENLAUF " if dry_run else ""
    grid = wb.used_values()
    formulas = wb.used_formulas() if hasattr(wb, "used_formulas") else None
    writes, notes = plan(session, grid, formulas)
    for n in notes:
        log_fn(f"{prefix}Excel: {n}")
    done = {(w.column, w.label): w for w in session.execute(select(ExcelCellWrite)).scalars()}
    stats = {"geschrieben": 0, "gleich": 0, "konflikt": 0}
    for address, label, value, kind in writes:
        m = re.match(r"([A-Z]+)(\d+)", address)
        col, row = m.group(1), int(m.group(2))
        current = _cell(formulas if (kind == "formula" and formulas) else grid, row, column_index_from_string(col))
        key = (col, label if not label.startswith("_") else f"{label}:{row}")
        mine = done.get(key)
        if not _empty(current) and _same(current, value, kind):
            stats["gleich"] += 1
            continue
        if not _empty(current) and not (mine and _same(current, mine.value, kind)):
            stats["konflikt"] += 1
            log_fn(f"{prefix}Excel {address} ({label.lstrip('_')}): steht „{current}“, Lexoffice sagt „{value}“ – von Hand geändert, bleibt stehen")
            continue
        log_fn(f"{prefix}Excel {address} ({label.lstrip('_')}): {'' if _empty(current) else f'{current} → '}{value}")
        stats["geschrieben"] += 1
        if dry_run:
            continue
        wb.set(address, value, kind) if kind == "formula" else wb.set(address, value)
        if mine:
            mine.value, mine.written_at = str(value), utcnow()
        else:
            mine = ExcelCellWrite(column=col, label=key[1], value=str(value))
            session.add(mine)
            done[key] = mine
    if not dry_run:
        session.flush()
    return stats


def push(session: Session, log_fn=None, dry_run: bool = False) -> dict[str, int]:
    log_fn = log_fn or (lambda s: log.info(s))
    stats = apply(session, Workbook(), dry_run=dry_run, log_fn=log_fn)
    log_fn(f"Excel zellgenau: {stats['geschrieben']} Zellen geschrieben, {stats['gleich']} schon richtig, {stats['konflikt']} Konflikte (von Hand geändert, nicht überschrieben)")
    return stats
