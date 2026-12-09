"""Lexoffice (Lexware Office Public API) nur lesend: Auftragswert und Umsatz eines Leads über die Angebotsnummer.

Verknüpfung statt Namensraten: Auf der Trello-Karte stehen beim Anlegen des Angebots zwei Zeilen
    Lexoffice-Kontakt: <Kontakt-ID>
    Lexoffice-Angebot: AG0042          (Belegnummer oder Angebots-ID; mehrere kommagetrennt erlaubt)
Ein Entwurf hat in Lexoffice noch keine Belegnummer. Der Angebots-Skill schreibt deshalb die Angebots-ID (UUID), die
beim Fertigstellen gleich bleibt; Belegnummern von Hand eingetragener Angebote funktionieren ebenso.
Daraus folgt eindeutig:
    Schritt A (value):   Netto-Summe der Angebote mit Status „accepted“. Ein Angebot, aus dem schon eine Rechnung
                         entstanden ist, zählt ebenfalls als angenommen (in Lexoffice wird „angenommen“ oft nicht gesetzt).
    Schritt B (revenue): Netto-Summe der Rechnungen (Status open/paid), die als Folgebeleg am Angebot hängen
                         (relatedVouchers), minus Gutschriften (open/paidoff), die an diesen Rechnungen hängen.
Nicht gezählt: Entwürfe, stornierte Belege, abgelehnte Angebote und Rechnungen desselben Kunden ohne Bezug zum Angebot
(Folgegeschäft wird nicht der Anzeige zugeschrieben). Netto immer aus totalPrice.totalNetAmount des Einzelbelegs.

Vorrang: Lexoffice-Werte (ref "lexoffice:…") schlagen Excel und Trello. Die Excel überschreibt sie nicht mehr.
Steht auf der Karte eine Kontakt-ID, muss das Angebot zu diesem Kontakt gehören; sonst wird nichts übernommen.
Zugriff: API-Schlüssel mit individuellen Leserechten (Kontakte, Angebote, Rechnungen, Gutschriften). Es gibt hier
keinen schreibenden Aufruf. Rate-Limit der API: 2 Anfragen/Sekunde, bei 429 wird gewartet und wiederholt.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import Lead, RevenueLog

log = logging.getLogger(__name__)

UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
VOUCHER_NO = re.compile(r"^[A-Za-z]{0,6}[-_/]?\d{2,}[A-Za-z0-9\-_/]*$")
COUNTED_INVOICE = {"open", "paid"}
COUNTED_CREDIT = {"open", "paidoff", "paid"}
ENDPOINT = {"quotation": "quotations", "invoice": "invoices", "creditnote": "credit-notes"}


def parse_numbers(raw: str) -> list[str]:
    """„AG0042, AG0050“ → ["AG0042", "AG0050"]; Angebots-IDs (UUID) bleiben klein; Freitext wird verworfen."""
    out = []
    for part in re.split(r"[,;\s]+", raw or ""):
        part = part.strip().strip(".")
        if UUID.match(part):
            part = part.lower()
        elif part and VOUCHER_NO.match(part):
            part = part.upper()
        else:
            continue
        if part not in out:
            out.append(part)
    return out


class Api:
    """Dünner Lese-Client: nur GET, Abstand zwischen Anfragen, 429 → warten und wiederholen."""

    def __init__(self, key: str | None = None, base: str | None = None, min_interval: float = 0.55, sleep: Callable[[float], None] = time.sleep):
        self.base = (base or settings.lexoffice_api_url).rstrip("/")
        self.client = httpx.Client(headers={"Authorization": f"Bearer {key or settings.lexoffice_api_key}", "Accept": "application/json"}, timeout=30)
        self.min_interval, self.sleep, self._last = min_interval, sleep, 0.0

    def get(self, path: str, **params) -> Any:
        for attempt in range(6):
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                self.sleep(wait)
            self._last = time.monotonic()
            r = self.client.get(f"{self.base}{path}", params=params or None)
            if r.status_code == 429:
                self.sleep(min(2 ** attempt, 30))
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError(f"Lexoffice: Rate-Limit nach 6 Versuchen für {path}")

    def voucher(self, kind: str, voucher_id: str) -> dict[str, Any]:
        return self.get(f"/v1/{ENDPOINT[kind]}/{voucher_id}")

    def find_quotation(self, number: str) -> dict[str, Any] | None:
        res = self.get("/v1/voucherlist", voucherType="quotation", voucherStatus="any", voucherNumber=number)
        hits = [v for v in res.get("content", []) if str(v.get("voucherNumber", "")).upper() == number.upper()]
        return hits[0] if hits else None


def _net(doc: dict[str, Any]) -> float:
    return float((doc.get("totalPrice") or {}).get("totalNetAmount") or 0.0)


def _related(doc: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [r for r in doc.get("relatedVouchers") or [] if r.get("voucherType") == kind]


@dataclass
class LeadResult:
    value: float = 0.0
    revenue: float = 0.0
    quote_docs: list[str] = field(default_factory=list)
    invoice_docs: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def evaluate(api: Api, numbers: list[str], contact_id: str = "") -> LeadResult:
    """Angebote → Rechnungen → Gutschriften eines Leads auswerten. Liest nur, schreibt nichts."""
    res = LeadResult()
    seen_invoices: set[str] = set()
    for number in numbers:
        if UUID.match(number):
            try:
                quote, hit = api.voucher("quotation", number), {}
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise
                res.problems.append(f"Angebot {number} nicht in Lexoffice gefunden")
                continue
        else:
            hit = api.find_quotation(number)
            if hit is None:
                res.problems.append(f"Angebot {number} nicht in Lexoffice gefunden")
                continue
            quote = api.voucher("quotation", hit["id"])
        actual = hit.get("contactId") or (quote.get("address") or {}).get("contactId") or ""
        if contact_id and actual and actual != contact_id:
            res.problems.append(f"Angebot {number} gehört nicht zum Kontakt {contact_id}")
            continue
        status = quote.get("voucherStatus", "")
        if status in ("draft",):
            res.problems.append(f"Angebot {number} ist Entwurf")
            continue
        invoices = []
        for rel in _related(quote, "invoice"):
            if rel["id"] in seen_invoices:
                continue
            seen_invoices.add(rel["id"])
            inv = api.voucher("invoice", rel["id"])
            if inv.get("voucherStatus") not in COUNTED_INVOICE:
                continue
            invoices.append(inv)
        if status == "accepted" or invoices:
            res.value += _net(quote)
            res.quote_docs.append(str(quote.get("voucherNumber") or number))
        elif status == "rejected":
            res.problems.append(f"Angebot {number} abgelehnt")
        for inv in invoices:
            res.revenue += _net(inv)
            res.invoice_docs.append(str(inv.get("voucherNumber") or inv.get("id", ""))[:40])
            for cn_rel in _related(inv, "creditnote"):
                cn = api.voucher("creditnote", cn_rel["id"])
                if cn.get("voucherStatus") in COUNTED_CREDIT:
                    res.revenue -= abs(_net(cn))
                    res.invoice_docs.append(f"-{cn.get('voucherNumber', cn_rel.get('voucherNumber', ''))}")
    res.value, res.revenue = round(res.value, 2), round(max(res.revenue, 0.0), 2)
    return res


def apply(session: Session, api: Api | None = None, dry_run: bool = False, log_fn=None) -> dict[str, int]:
    """Für alle Leads mit Angebotsnummer Auftragswert/Umsatz aus Lexoffice setzen; jede Änderung wird protokolliert.
    Werte werden nie durch einen fehlgeschlagenen Abruf auf 0 gesetzt: Nur ein erfolgreich gelesenes Ergebnis zählt."""
    log_fn = log_fn or (lambda s: log.info(s))
    api = api or Api()
    stats = {"gesetzt": 0, "geändert": 0, "entfernt": 0, "unverändert": 0, "probleme": 0, "nur-kontakt": 0}
    prefix = "TROCKENLAUF " if dry_run else ""
    leads = session.execute(select(Lead).where(Lead.lexoffice_quotes != "")).scalars().all()
    for lead in leads:
        numbers = parse_numbers(lead.lexoffice_quotes)
        if not numbers:
            continue
        try:
            res = evaluate(api, numbers, lead.lexoffice_contact_id)
        except Exception as exc:  # Netz/API-Fehler: Lead überspringen, vorhandene Werte bleiben
            stats["probleme"] += 1
            log_fn(f"{prefix}Lexoffice Lead {lead.id} {lead.company}: Abruf fehlgeschlagen ({str(exc)[:120]}), Werte unverändert")
            continue
        for p in res.problems:
            stats["probleme"] += 1
            log_fn(f"{prefix}Lexoffice Lead {lead.id} {lead.company}: {p}")
        steps = [("A", "value", "value_ref", res.value, ",".join(res.quote_docs)), ("B", "revenue", "revenue_ref", res.revenue, ",".join(res.invoice_docs))]
        changed = False
        for step, fld, ref_fld, amount, docs in steps:
            current, ref = getattr(lead, fld) or 0.0, getattr(lead, ref_fld) or ""
            new_ref = f"lexoffice:{step} {docs}".strip()[:255] if amount else ""
            if not amount and not ref.startswith("lexoffice:"):
                continue  # nichts gefunden: Excel- oder Trello-Wert nicht anfassen
            if abs(current - amount) <= 0.005 and ref == new_ref:
                continue
            if res.problems and amount < current:
                log_fn(f"{prefix}Lexoffice {step} Lead {lead.id} {lead.company}: neuer Wert {amount:.2f} kleiner als {current:.2f}, aber Abruf unvollständig, Wert bleibt")
                continue
            action = "entfernt" if not amount else ("gesetzt" if not ref.startswith("lexoffice:") else "geändert")
            stats[action] += 1
            note = f"{fld} {current:.2f} → {amount:.2f} (Lexoffice)"
            log_fn(f"{prefix}Lexoffice {step} Lead {lead.id} {lead.company}: {action}, {note}, Belege {docs or '-'}")
            if not dry_run:
                setattr(lead, fld, amount)
                setattr(lead, ref_fld, new_ref)
                session.add(RevenueLog(lead_id=lead.id, column="", step=step, amount=amount, doc=docs[:255], action=action, note=note))
            changed = True
        if not changed:
            stats["unverändert"] += 1
        if not dry_run and ((lead.value or 0) > 0 or (lead.revenue or 0) > 0) and lead.status != "gewonnen":
            log_fn(f"Status Lead {lead.id} {lead.company}: {lead.status} → gewonnen (Lexoffice-Beleg)")
            lead.status = "gewonnen"
    stats["nur-kontakt"] = len(session.execute(select(Lead.id).where(Lead.lexoffice_contact_id != "", Lead.lexoffice_quotes == "")).all())
    if not dry_run:
        session.flush()
    return stats


def pull(session: Session, log_fn=None, dry_run: bool = False) -> dict[str, int]:
    log_fn = log_fn or (lambda s: log.info(s))
    stats = apply(session, dry_run=dry_run, log_fn=log_fn)
    log_fn(f"Lexoffice → Leads: {stats['gesetzt']} neu, {stats['geändert']} geändert, {stats['entfernt']} entfernt, {stats['unverändert']} unverändert, {stats['probleme']} Hinweise, {stats['nur-kontakt']} Leads nur mit Kontakt-ID (ohne Angebot nichts übernommen)")
    return stats


def test_connection() -> str:
    api = Api()
    res = api.get("/v1/voucherlist", voucherType="quotation", voucherStatus="any", size=1)
    return f"Verbunden: {res.get('totalElements', '?')} Angebote lesbar"
