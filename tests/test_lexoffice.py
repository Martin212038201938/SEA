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
    assert (r.value, r.revenue) == (7600.0, 7000.0) and r.invoice_docs == ["RE0100", "-GS0001"]
    r = lexoffice.evaluate(api, ["AG0050"], K1)
    assert (r.value, r.revenue) == (4500.0, 4500.0) and r.invoice_docs == ["RE0101"]  # storniert nicht gezählt
    r = lexoffice.evaluate(api, ["AG0060", "AG0070", "AG0080", "AG9999", "99999999-0000-0000-0000-000000000000"], K1)
    assert (r.value, r.revenue) == (0.0, 0.0) and len(r.problems) == 5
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
    assert st["gesetzt"] == 2 and lead.value == 7600.0 and lead.revenue == 7000.0 and lead.status == "gewonnen"
    assert lead.value_ref == "lexoffice:A AG0042" and lead.revenue_ref.startswith("lexoffice:B RE0100")
    assert session.query(RevenueLog).filter_by(lead_id=lead.id).count() == 2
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
