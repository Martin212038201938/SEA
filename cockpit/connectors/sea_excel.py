"""Excel „Conversions SEA“ (SharePoint) lesen: je Spalte ein Lead aus der Anzeigenwerbung mit Nettoumsatz.

Aufbau (spaltenweise ab B, ein Lead je Spalte). Die Zeilen werden am Inhalt erkannt, nicht an festen Nummern
(Stand 09.12.2026: 2 Datum, 4 „Vorname: …“, 6 „Nachname: …“, 8 „E-Mail: …“, 10 „Unternehmen: …“, 12 „Telefon: …“,
16 Trello-Link). Zeile mit Beschriftung „Umsatz“ (früher „Status“) in Spalte A = Nettoumsatz, Zeile „Erlös“ = Marge
(Formel). Dazu die Zeilen, die die
Sales-Assistant-Aufgabe pflegt: „Auftragswert (gewonnen)“ und „Beleg A“ (Schritt A, Karte gewonnen, angenommenes
Angebot), „Umsatz final (erledigt)“ und „Beleg B“ (Schritt B, Karte erledigt, bezahlte Rechnungen). Alle diese Zeilen
werden über die Beschriftung in Spalte A gesucht, damit eingefügte Zeilen nichts kaputt machen.
Die Marge rechnet das Cockpit aus der Formel selbst nach: Speichert ein Skript die Datei, fehlen sonst neu berechnete
Formelwerte und es stünde der alte Wert drin.
Übernahme in die Leads (apply_to_leads): Zuordnung über den Trello-Link, sonst die E-Mail. Die Excel (gepflegt aus
Lexoffice) ist führend: Korrekturen werden nachgezogen und protokolliert; der Trello-Abgleich überschreibt diese Werte
und den Status nicht (Lead.value_ref / revenue_ref).
Werte, die das Cockpit direkt aus Lexoffice über die Angebotsnummer gesetzt hat (ref "lexoffice:…"), haben Vorrang und
werden von der Excel nicht überschrieben.
Zugriff: Microsoft Graph, App-only (Client Credentials), Berechtigung Sites.Selected mit Leserecht auf die eine Site.
"""
from __future__ import annotations

import datetime as dt
import io
import logging
import re
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import Lead, RevenueLog, SeaRevenue, utcnow

log = logging.getLogger(__name__)
GRAPH = "https://graph.microsoft.com/v1.0"
FIELD_ROWS = {"date": 2, "first": 4, "last": 6, "email": 8, "company": 10, "phone": 12, "trello": 16}  # Rückfall
FIELD_PREFIX = {"first": "Vorname", "last": "Nachname", "email": "E-Mail", "company": "Unternehmen", "phone": "Telefon"}
NET_LABELS = ("umsatz", "status")  # genaue Beschriftung in Spalte A, erste vorhandene gewinnt


def _rows_of(grid: list[list[Any]]) -> list[list[Any]]:
    return [list(r) for r in grid]


def detect_rows(grid: list[list[Any]]) -> dict[str, int]:
    """Zeilennummern (1-basiert) der Lead-Felder am Inhalt erkennen: Präfix „Vorname:“ usw., Trello-Links, Datumswerte.
    Fehlt ein Feld ganz, gilt der Rückfallwert aus FIELD_ROWS."""
    score: dict[str, dict[int, int]] = {k: {} for k in FIELD_ROWS}
    for r, row in enumerate(grid, start=1):
        for v in row[1:]:
            if v is None or str(v).strip() == "":
                continue
            s = str(v).strip()
            for key, prefix in FIELD_PREFIX.items():
                if re.match(rf"{prefix}\s*:", s, re.I) or (key == "email" and re.match(r"email\s*:", s, re.I)):
                    score[key][r] = score[key].get(r, 0) + 1
            if "trello.com/c/" in s:
                score["trello"][r] = score["trello"].get(r, 0) + 1
            if isinstance(v, (dt.date, dt.datetime)) or (isinstance(v, (int, float)) and 40000 <= v <= 60000 and not isinstance(v, bool)) or re.fullmatch(r"\d{4}-\d{2}-\d{2}.*|\d{1,2}\.\d{1,2}\.\d{4}", s):
                score["date"][r] = score["date"].get(r, 0) + 1
    return {k: (max(v, key=v.get) if v else FIELD_ROWS[k]) for k, v in score.items()}


def label_rows(grid: list[list[Any]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for r, row in enumerate(grid, start=1):
        lab = re.sub(r"\s+", " ", str((row[0] if row else None) or "").strip().lower())
        if lab and lab not in out:
            out[lab] = r
    return out


def net_row(labels: dict[str, int]) -> int | None:
    for lab in NET_LABELS:
        if lab in labels:
            return labels[lab]
    return None


def _token() -> str:
    r = httpx.post(
        f"https://login.microsoftonline.com/{settings.graph_tenant_id}/oauth2/v2.0/token",
        data={"grant_type": "client_credentials", "client_id": settings.graph_client_id, "client_secret": settings.graph_client_secret, "scope": "https://graph.microsoft.com/.default"},
        timeout=30,
    )
    r.raise_for_status()
    return r.json()["access_token"]


def _get(client: httpx.Client, url: str) -> httpx.Response:
    r = client.get(url, timeout=60, follow_redirects=True)
    r.raise_for_status()
    return r


def download() -> bytes:
    with httpx.Client(headers={"Authorization": f"Bearer {_token()}"}) as c:
        site = _get(c, f"{GRAPH}/sites/{settings.sea_excel_site}").json()
        item = f"{GRAPH}/sites/{site['id']}/drive/root:/{quote(settings.sea_excel_path)}:/content"
        return _get(c, item).content


def _strip_label(v: Any) -> str:
    s = "" if v is None else str(v).strip()
    return re.sub(r"^(vorname|nachname|e-?mail|unternehmen|telefon)\s*:\s*", "", s, flags=re.I).strip()


def _num(v: Any) -> float | None:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = re.sub(r"[^\d,.\-]", "", str(v))
    if not s:
        return None
    if "," in s:  # deutsches Format 7.600,50
        s = s.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"-?\d{1,3}(\.\d{3})+", s):  # 7.600
        s = s.replace(".", "")
    try:
        return float(s)
    except ValueError:
        return None


def _date(v: Any) -> dt.date | None:
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    if isinstance(v, (int, float)) and not isinstance(v, bool) and 40000 <= v <= 60000:  # Excel-Seriennummer
        return dt.date(1899, 12, 30) + dt.timedelta(days=int(v))
    s = str(v or "").strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%m/%d/%Y"):
        try:
            return dt.datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _label_rows(ws) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in range(1, ws.max_row + 1):
        label = re.sub(r"\s+", " ", str(ws.cell(row=r, column=1).value or "").strip().lower())
        if label and label not in out:
            out[label] = r
    return out


def _find(labels: dict[str, int], *prefixes: str) -> int | None:
    for p in prefixes:
        for label, row in labels.items():
            if label.startswith(p):
                return row
    return None


def _margin(formula: Any, cached: Any, net: float | None) -> float | None:
    """Marge aus der Formel (=B20*0.2) nachrechnen; nur ohne erkennbare Formel den gespeicherten Wert nehmen."""
    m = re.fullmatch(r"=\s*\$?[A-Z]+\$?\d+\s*\*\s*([\d.,]+)", str(formula or "").strip())
    if m:
        factor = _num(m.group(1))
        return round(net * factor, 2) if (net is not None and factor is not None) else None
    return _num(cached)


def parse(content: bytes) -> list[dict[str, Any]]:
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter

    ws = load_workbook(io.BytesIO(content), data_only=True).worksheets[0]
    wf = load_workbook(io.BytesIO(content), data_only=False).worksheets[0]
    grid = [list(r) for r in ws.iter_rows(values_only=True)]
    rows = detect_rows(grid)
    labels = _label_rows(ws)
    status_row = net_row(labels)
    margin_row = labels.get("erlös") or labels.get("erloes")
    order_row = _find(labels, "auftragswert")
    order_doc_row = _find(labels, "beleg a")
    final_row = _find(labels, "umsatz final")
    final_doc_row = _find(labels, "beleg b")
    offer_row = _find(labels, "angebotssumme")
    offer_doc_row = _find(labels, "angebotsbeleg")

    def cell(row: int | None, col: int, sheet=ws) -> Any:
        return sheet.cell(row=row, column=col).value if row else None

    out = []
    for col in range(2, ws.max_column + 1):
        email = _strip_label(ws.cell(row=rows["email"], column=col).value).lower()
        if "@" not in email:
            continue
        name = " ".join(x for x in (_strip_label(ws.cell(row=rows["first"], column=col).value), _strip_label(ws.cell(row=rows["last"], column=col).value)) if x)
        net = _num(cell(status_row, col))
        out.append(
            {
                "column": get_column_letter(col),
                "date": _date(ws.cell(row=rows["date"], column=col).value),
                "name": name,
                "email": email,
                "company": _strip_label(ws.cell(row=rows["company"], column=col).value),
                "trello_url": _strip_label(ws.cell(row=rows["trello"], column=col).value),
                "net_revenue": net,
                "margin": _margin(cell(margin_row, col, wf), cell(margin_row, col), net) if margin_row else None,
                "order_value": _num(cell(order_row, col)),
                "order_doc": str(cell(order_doc_row, col) or "").strip()[:255],
                "final_revenue": _num(cell(final_row, col)),
                "final_doc": str(cell(final_doc_row, col) or "").strip()[:255],
                "offer_value": _num(cell(offer_row, col)),
                "offer_doc": str(cell(offer_doc_row, col) or "").strip()[:255],
            }
        )
    return out


def store(session: Session, rows: list[dict[str, Any]]) -> int:
    existing = {r.column: r for r in session.execute(select(SeaRevenue)).scalars()}
    seen = set()
    for row in rows:
        obj = existing.get(row["column"]) or SeaRevenue(column=row["column"])
        for k, v in row.items():
            setattr(obj, k, v)
        obj.synced_at = utcnow()
        session.add(obj)
        seen.add(row["column"])
    for col, obj in existing.items():
        if col not in seen:
            session.delete(obj)
    session.flush()
    return len(rows)


def _short(url: str) -> str:
    m = re.search(r"trello\.com/c/([A-Za-z0-9]+)", url or "")
    return m.group(1) if m else ""


def _lead_for(session: Session, row: SeaRevenue) -> Lead | None:
    short = _short(row.trello_url)
    if short:
        for lead in session.execute(select(Lead).where(Lead.url.like(f"%/c/{short}%"))).scalars():
            return lead
    if row.email:
        return session.execute(select(Lead).where(Lead.email == row.email).order_by(Lead.created_on)).scalars().first()
    return None


def apply_to_leads(session: Session, dry_run: bool = False, log_fn=None) -> dict[str, int]:
    """Auftragswert (A, angenommene Angebote) und Umsatz (B, bezahlte Rechnungen) aus der Excel in die Leads spiegeln.

    Führend ist Lexoffice über die Excel: Werte werden bei jeder Korrektur nachgezogen, jede Änderung wird protokolliert.
    Ein Lead mit Auftragswert oder Umsatz gilt als gewonnen, unabhängig von der Trello-Liste. Ohne Excel-Zeilen für
    A/B gilt der Nettoumsatz (Zeile „Status“) als Umsatz. dry_run: nur berichten, nichts schreiben."""
    log_fn = log_fn or (lambda s: log.info(s))
    stats = {"gesetzt": 0, "geändert": 0, "entfernt": 0, "kein-lead": 0}
    prefix = "TROCKENLAUF " if dry_run else ""
    for row in session.execute(select(SeaRevenue).order_by(SeaRevenue.column)).scalars():
        final = row.final_revenue if row.final_revenue is not None else (row.net_revenue if row.order_value is None else None)
        steps = [("A", row.order_value, row.order_doc, "value", "value_ref"), ("B", final, row.final_doc or ("Zeile Status" if final is not None and row.final_revenue is None else ""), "revenue", "revenue_ref")]
        lead = _lead_for(session, row)
        if lead is None:
            if any(v for _, v, *_ in steps):
                stats["kein-lead"] += 1
                note = f"Kein Lead zu Spalte {row.column} ({row.company}, {row.trello_url or row.email})"
                log_fn(f"{prefix}Umsatz Spalte {row.column}: {note}")
                if not dry_run:
                    session.add(RevenueLog(lead_id=None, column=row.column, step="-", amount=None, doc="", action="kein-lead", note=note))
            continue
        for step, amount, doc, field, ref_field in steps:
            current, ref = getattr(lead, field) or 0.0, getattr(lead, ref_field)
            if (ref or "").startswith("lexoffice:"):
                continue  # direkt aus Lexoffice über die Angebotsnummer gesetzt: hat Vorrang vor der Excel
            amount = amount or 0.0
            new_ref = f"excel:{row.column} {step} {doc}".strip()[:255] if amount else ""
            if amount and not ref:
                action = "gesetzt"
            elif amount and abs(current - amount) > 0.005:
                action = "geändert"
            elif not amount and ref:
                action = "entfernt"
            else:
                if amount and ref != new_ref and not dry_run:
                    setattr(lead, ref_field, new_ref)  # nur Belegangabe aktualisiert
                continue
            note = f"{field} {current:.2f} → {amount:.2f}"
            stats[action] += 1
            log_fn(f"{prefix}Umsatz {step} Lead {lead.id} Spalte {row.column} {row.company}: {action}, {note}, Beleg {doc or '-'}")
            if not dry_run:
                setattr(lead, field, amount)
                setattr(lead, ref_field, new_ref)
                session.add(RevenueLog(lead_id=lead.id, column=row.column, step=step, amount=amount, doc=doc, action=action, note=note))
        # Status folgt Lexoffice: Auftragswert oder Umsatz vorhanden = gewonnen
        if not dry_run and ((lead.value or 0) > 0 or (lead.revenue or 0) > 0) and lead.status != "gewonnen":
            log_fn(f"Status Lead {lead.id} {row.company}: {lead.status} → gewonnen (Lexoffice-Beleg vorhanden)")
            lead.status = "gewonnen"
    if not dry_run:
        session.flush()
    return stats


def pull(session: Session, log_fn=None, dry_run: bool = False) -> int:
    log_fn = log_fn or (lambda s: log.info(s))
    rows = parse(download())
    n = store(session, rows)
    log_fn(f"Excel Conversions SEA: {n} Leads, Umsatz gesamt {sum(r['net_revenue'] or 0 for r in rows):.0f} €")
    stats = apply_to_leads(session, dry_run=dry_run, log_fn=log_fn)
    log_fn(f"Excel → Leads: {stats['gesetzt']} neu, {stats['geändert']} geändert, {stats['entfernt']} entfernt, {stats['kein-lead']} ohne Lead")
    return n


def test_connection() -> str:
    rows = parse(download())
    return f"Gelesen: {len(rows)} Leads, davon {sum(1 for r in rows if r['net_revenue'])} mit Umsatz"
