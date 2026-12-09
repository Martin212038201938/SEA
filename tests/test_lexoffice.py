"""Lexoffice-Abgleich über die Angebotsnummer: ohne Netz, mit nachgebauter API."""
import datetime as dt

import httpx

from cockpit.connectors import lexoffice, sea_excel, trello
from cockpit.models import Lead, RevenueLog

K1 = "11111111-1111-1111-1111-111111111111"
K2 = "22222222-2222-2222-2222-222222222222"
Q1 = "aaaaaaaa-0000-0000-0000-000000000001"


def _doc(id_, number, status, net, related=(), contact=K1):
    return {"id": id_, "voucherNumber": number, "voucherStatus": status, "address": {"contactId": contact},
            "totalPrice": {"totalNetAmount": net, "totalGrossAmount": round(net * 1.19, 2)},
            "relatedVouchers": [{"id": r[0], "voucherNumber": r[1], "voucherType": r[2]} for r in related]}


DOCS = {
    # Angebot angenommen, eine bezahlte Rechnung, eine Gutschrift dazu
    f"/v1/quotations/{Q1}": _doc(Q1, "AG0042", "accepted", 7600.0, [("i1", "RE0100", "invoice")]),
    "/v1/quotations/q1": _doc("q1", "AG0042", "accepted", 7600.0, [("i1", "RE0100", "invoice")]),
    "/v1/invoices/i1": _doc("i1", "RE0100", "paid", 7600.0, [("q1", "AG0042", "quotation"), ("c1", "GS0001", "creditnote")]),
    "/v1/credit-notes/c1": _doc("c1", "GS0001", "open", 600.0),
    # Angebot nur „open“, aber Rechnung (offen) existiert → zählt als angenommen; stornierte Rechnung zählt nicht
    "/v1/quotations/q2": _doc("q2", "AG0050", "open", 4500.0, [("i2", "RE0101", "invoice"), ("i3", "RE0102", "invoice")]),
    "/v1/invoices/i2": _doc("i2", "RE0101", "open", 4500.0),
    "/v1/invoices/i3": _doc("i3", "RE0102", "voided", 4500.0),
    # abgelehnt
    "/v1/quotations/q3": _doc("q3", "AG0060", "rejected", 3000.0),
    # Entwurf
    "/v1/quotations/q4": _doc("q4", "AG0070", "draft", 2800.0),
    # gehört zu anderem Kontakt
    "/v1/quotations/q5": _doc("q5", "AG0080", "accepted", 9999.0, contact=K2),
}
BY_NUMBER = {d["voucherNumber"]: {"id": d["id"], "voucherNumber": d["voucherNumber"], "contactId": d["address"]["contactId"]} for p, d in DOCS.items() if p.startswith("/v1/quotations/q")}


def fake_api(rate_limit_first: int = 0):
    calls = {"n": 0, "429": 0, "methods": set()}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        calls["methods"].add(request.method)
        if calls["429"] < rate_limit_first:
            calls["429"] += 1
            return httpx.Response(429)
        path = request.url.path
        if path == "/v1/voucherlist":
            hit = BY_NUMBER.get(request.url.params.get("voucherNumber", ""))
            return httpx.Response(200, json={"content": [hit] if hit else [], "totalElements": 1 if hit else 0})
        if path in DOCS:
            return httpx.Response(200, json=DOCS[path])
        return httpx.Response(404)

    api = lexoffice.Api(key="test", base="https://api.example", min_interval=0, sleep=lambda s: None)
    api.client = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://api.example")
    return api, calls


def test_parse_numbers_and_trello_lines():
    assert lexoffice.parse_numbers("AG0042, ag0050; AG0042") == ["AG0042", "AG0050"]
    assert lexoffice.parse_numbers("bitte bis Freitag") == []
    assert lexoffice.parse_numbers("Q1Q1Q1Q1-0000-0000-0000-000000000000") == []
    assert lexoffice.parse_numbers("ABCDEF12-0000-0000-0000-000000000000") == ["abcdef12-0000-0000-0000-000000000000"]
    desc = f"E-Mail: a@b.de\nLexoffice-Kontakt: {K1}\n**Lexoffice-Angebot:** AG0042, AG0050\n"
    f = trello.parse_description(desc)
    assert trello._lexoffice_contact(f) == K1 and trello._lexoffice_quotes(f) == "AG0042,AG0050"
    # „Angebot:“ mit Freitext aus der Kundennachricht wird nicht als Belegnummer gelesen
    assert trello._lexoffice_quotes(trello.parse_description("Angebot: gern bis Ende Mai")) == ""


def test_evaluate_rules():
    api, calls = fake_api()
    r = lexoffice.evaluate(api, ["AG0042"], K1)
    assert (r.offer_value, r.value, r.revenue) == (7600.0, 7600.0, 7000.0) and r.invoice_docs == ["RE0100", "-GS0001"]
    r = lexoffice.evaluate(api, ["AG0050"], K1)
    assert (r.value, r.revenue) == (4500.0, 4500.0) and r.invoice_docs == ["RE0101"]  # storniert nicht gezählt
    r = lexoffice.evaluate(api, ["AG0060", "AG0070", "AG0080", "AG9999", "99999999-0000-0000-0000-000000000000"], K1)
    # abgelehnt zählt zur Angebotssumme, nicht zum Auftrag; Entwurf zählt gar nicht; nur echte Fehler sind „problems“
    assert (r.offer_value, r.value, r.revenue) == (3000.0, 0.0, 0.0) and len(r.problems) == 3 and len(r.notes) == 2
    # Angebots-ID (UUID), wie sie der Angebots-Skill beim Entwurf schreibt
    r = lexoffice.evaluate(api, [Q1], K1)
    assert r.value == 7600.0 and r.quote_docs == ["AG0042"]
    assert calls["methods"] == {"GET"}  # nur lesend


def test_rate_limit_retry():
    api, calls = fake_api(rate_limit_first=2)
    assert lexoffice.evaluate(api, ["AG0042"], K1).value == 7600.0 and calls["429"] == 2


def test_apply_priority_and_no_zero_overwrite(session):
    lead = Lead(source="trello", external_id="lexo-test-1", created_on=dt.date(2026, 10, 1), company="APS Test", email="x@aps.de",
                status="angebot", lexoffice_contact_id=K1, lexoffice_quotes="AG0042")
    session.add(lead)
    session.flush()
    api, _ = fake_api()
    st = lexoffice.apply(session, api=api)
    assert st["gesetzt"] == 3 and lead.offer_value == 7600.0 and lead.value == 7600.0 and lead.revenue == 7000.0 and lead.status == "gewonnen"
    assert lead.value_ref == "lexoffice:A AG0042" and lead.revenue_ref.startswith("lexoffice:B RE0100")
    assert session.query(RevenueLog).filter_by(lead_id=lead.id).count() == 3
    # zweiter Lauf: nichts zu tun
    assert lexoffice.apply(session, api=api)["unverändert"] >= 1
    # Excel darf Lexoffice-Werte nicht überschreiben
    session.add(sea_excel.SeaRevenue(column="Z", email="x@aps.de", trello_url="", order_value=1.0, final_revenue=2.0))
    session.flush()
    sea_excel.apply_to_leads(session)
    assert lead.value == 7600.0 and lead.revenue == 7000.0
    # Abruf schlägt fehl → Werte bleiben stehen
    broken = lexoffice.Api(key="t", base="https://api.example", min_interval=0, sleep=lambda s: None)
    broken.client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)), base_url="https://api.example")
    assert lexoffice.apply(session, api=broken)["probleme"] >= 1 and lead.value == 7600.0
    # unvollständiger Abruf (Angebot nicht gefunden) senkt keinen Wert
    lead.lexoffice_quotes = "AG9999"
    lexoffice.apply(session, api=api)
    assert lead.value == 7600.0 and lead.revenue == 7000.0
    session.delete(lead)
    session.query(sea_excel.SeaRevenue).filter_by(column="Z").delete()
    session.flush()


def test_mail_only_for_new_google_acceptance(session, monkeypatch):
    from cockpit import config

    monkeypatch.setattr(config.settings, "revenue_mail_to", ["chris@example.de"])
    monkeypatch.setattr(config.settings, "revenue_mail_channels", ["google"])
    sent = []
    send = lambda subject, body, to=None: sent.append((subject, body, to)) or True
    # Altfall: nachträglich verknüpft, Angebot längst angenommen → keine Mail
    alt = Lead(source="trello", external_id="lexo-alt", created_on=dt.date(2026, 9, 1), company="Altkunde", channel="google",
               lexoffice_contact_id=K1, lexoffice_quotes="AG0042")
    # neuer Lead: zuerst als Entwurf verknüpft (Angebots-Skill), später angenommen → genau eine Mail
    neu = Lead(source="trello", external_id="lexo-new", created_on=dt.date(2026, 11, 19), company="Neukunde", channel="google",
               click_id_type="gclid", click_id="abc", lexoffice_contact_id=K1, lexoffice_quotes="AG0070")
    bing = Lead(source="trello", external_id="lexo-bing", created_on=dt.date(2026, 11, 20), company="Bingkunde", channel="microsoft",
                lexoffice_contact_id=K1, lexoffice_quotes="AG0070")
    session.add_all([alt, neu, bing])
    session.flush()
    api, _ = fake_api()
    stats = lexoffice.apply(session, api=api)
    assert stats["neu_angenommen"] == [] and alt.value == 7600.0 and neu.lexoffice_checked_at is not None
    neu.lexoffice_quotes = bing.lexoffice_quotes = "AG0042"  # Entwurf → angenommen (im Test: anderes Angebot)
    stats = lexoffice.apply(session, api=api)
    assert {l.company for l in stats["neu_angenommen"]} == {"Neukunde", "Bingkunde"}
    assert lexoffice.notify_accepted(session, stats["neu_angenommen"], send=send) == 1
    assert sent[0][0] == "Neuer Auftrag aus Google Ads: Neukunde" and "7.600,00 €" in sent[0][1] and "Click-ID (gclid)" in sent[0][1]
    assert sent[0][2] == ["chris@example.de"]
    stats = lexoffice.apply(session, api=api)
    assert lexoffice.notify_accepted(session, stats["neu_angenommen"], send=send) == 0 and len(sent) == 1
    for l in (alt, neu, bing):
        session.delete(l)
    session.flush()


class FakeWorkbook:
    def __init__(self, grid):
        self.grid, self.sets = grid, []

    def used_values(self):
        return [list(r) for r in self.grid]

    def set(self, address, value):
        from openpyxl.utils import column_index_from_string
        import re as _re

        m = _re.match(r"([A-Z]+)(\d+)", address)
        col, row = column_index_from_string(m.group(1)), int(m.group(2))
        while len(self.grid) < row:
            self.grid.append([None] * len(self.grid[0]))
        for r in self.grid:
            while len(r) < col:
                r.append(None)
        self.grid[row - 1][col - 1] = value
        self.sets.append((address, value))


def _excel_grid():
    rows = 22
    g = [[None, None, None] for _ in range(rows)]
    labels = {2: "Datum", 6: "Vorname", 8: "Nachname", 10: "E-Mail", 12: "Unternehmen", 18: "Trello-Link", 19: "Status", 20: "Erlös", 21: "Auftragswert (gewonnen)", 22: "Beleg A"}
    for r, lab in labels.items():
        g[r - 1][0] = lab
    # Spalte B: APS (Chris hat Auftragswert von Hand eingetragen), Spalte C: anderer Lead
    g[1][1], g[9][1], g[11][1], g[17][1], g[20][1] = "2026-10-01", "einkauf@aps.de", "APS", "https://trello.com/c/APS123", 7000
    g[1][2], g[9][2], g[11][2] = "2026-10-05", "x@other.de", "Other"
    return g


def test_excel_cellwise_rules(session):
    from cockpit.connectors import sea_excel_write
    from cockpit.models import ExcelCellWrite

    session.query(ExcelCellWrite).delete()
    aps = Lead(source="trello", external_id="xl-aps", created_on=dt.date(2026, 10, 1), company="APS", email="einkauf@aps.de", url="https://trello.com/c/APS123",
               channel="google", offer_value=7600, offer_ref="lexoffice:O AG0042", value=7600, value_ref="lexoffice:A AG0042", revenue=0, revenue_ref="")
    neu = Lead(source="trello", external_id="xl-neu", created_on=dt.date(2026, 12, 2), name="Anna Maria Muster", company="ASZ Bocholt", email="a@asz.de",
               url="https://trello.com/c/ASZ999", channel="google")
    org = Lead(source="trello", external_id="xl-org", created_on=dt.date(2026, 12, 3), company="Organisch GmbH", email="o@org.de", channel="organisch")
    session.add_all([aps, neu, org])
    session.flush()
    wb = FakeWorkbook(_excel_grid())
    dry = sea_excel_write.apply(session, wb, dry_run=True)
    assert wb.sets == [] and dry["konflikt"] == 1
    st = sea_excel_write.apply(session, wb)
    sets = dict(wb.sets)
    assert "B21" not in sets and st["konflikt"] == 1  # von Hand eingetragene 7000 bleiben stehen
    assert sets["B22"] == "AG0042"  # leere Zelle Beleg A wird gefüllt
    assert sets["A23"] == "Angebotssumme" and sets["B23"] == 7600.0 and sets["A24"] == "Angebotsbeleg"
    assert "B19" not in sets  # kein Umsatz → Status bleibt leer, nie 0
    assert sets["D10"] == "a@asz.de" and sets["D6"] == "Anna Maria" and sets["D8"] == "Muster" and sets["D18"] == "https://trello.com/c/ASZ999"
    assert not any(a.startswith("E") for a in sets)  # organischer Lead bekommt keine Spalte
    # zweiter Lauf: alles steht, nichts wird geschrieben
    wb.sets.clear()
    assert sea_excel_write.apply(session, wb)["geschrieben"] == 0 and wb.sets == []
    # Lexoffice-Wert ändert sich: eigene Zelle wird nachgezogen, von Hand geänderte nicht
    aps.offer_value = 8000
    wb.sets.clear()
    sea_excel_write.apply(session, wb)
    assert dict(wb.sets).get("B23") == 8000.0
    wb.grid[22][1] = 9999  # Chris überschreibt von Hand
    aps.offer_value = 8100
    wb.sets.clear()
    assert sea_excel_write.apply(session, wb)["konflikt"] >= 1 and "B23" not in dict(wb.sets)
    for l in (aps, neu, org):
        session.delete(l)
    session.query(ExcelCellWrite).delete()
    session.flush()
