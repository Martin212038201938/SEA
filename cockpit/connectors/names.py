"""Aktuelle Kampagnennamen und -status auf die gespeicherte Historie übertragen.

Die Leistungsberichte liefern nur Tage mit Impressionen. Wird eine pausierte Kampagne umbenannt, käme der neue
Name sonst nie an, und nach einer Umbenennung stünden alte und neue Namen nebeneinander. Deshalb liest der
Nachtlauf Name und Status direkt aus der Kampagnenverwaltung und schreibt sie auf alle Zeilen der Kampagne.
"""
from __future__ import annotations

from sqlalchemy import func, update
from sqlalchemy.orm import Session

from ..models import AdGroupDaily, CampaignDaily


def sync_campaigns(session: Session, platform: str, campaigns: dict[str, dict[str, str]]) -> int:
    """campaigns: {campaign_id: {"name": ..., "status": ..., "bidding_strategy": ... (optional),
    "end_date": "YYYY-MM-DD" oder "" (optional), "end_date_source": ... (optional)}}.
    end_date wird nur gesetzt, wenn der Schlüssel vorhanden ist; "" löscht ein früheres Enddatum.
    Gibt die Zahl der Kampagnen zurück, bei denen sich etwas geändert hat."""
    changed = 0
    for cid, info in campaigns.items():
        cid = str(cid)
        values = {k: v for k, v in (("campaign_name", info.get("name")), ("status", info.get("status")), ("bidding_strategy", info.get("bidding_strategy"))) if v}
        if "end_date" in info:
            values["end_date"] = info.get("end_date") or ""
            values["end_date_source"] = info.get("end_date_source") or ""
        if not values:
            continue
        differs = None
        for col, val in values.items():
            cond = func.coalesce(getattr(CampaignDaily, col), "") != val  # neue Spalten sind in Altzeilen NULL
            differs = cond if differs is None else (differs | cond)
        res = session.execute(
            update(CampaignDaily)
            .where(CampaignDaily.platform == platform, CampaignDaily.campaign_id == cid)
            .where(differs)
            .values(**values)
        )
        if info.get("name"):
            session.execute(
                update(AdGroupDaily)
                .where(AdGroupDaily.platform == platform, AdGroupDaily.campaign_id == cid, AdGroupDaily.campaign_name != info["name"])
                .values(campaign_name=info["name"])
            )
        if res.rowcount:
            changed += 1
    return changed
