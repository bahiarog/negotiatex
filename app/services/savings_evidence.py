"""
NX-036: Belegte Einsparungen.

Verhandlungsergebnis (neue Angebotsversion) und abgerechneter Betrag zaehlen nur mit Nachweis:
  * Beleg: ein Dokument im Data Center desselben Mandanten (z. B. Bestaetigung des Anbieters, Rechnung), oder
  * manuell: eine Begruendung (mind. 10 Zeichen), dann sichtbar als "manuell" gekennzeichnet.
Werte aus der Zeit davor ohne Nachweis erscheinen als "ohne Nachweis" (nie stillschweigend als belegt).
"""
import csv
import io
import uuid
from datetime import datetime
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models_mdc import MDCDocument

MIN_REASON = 10
LABELS = {"document": "Beleg", "manual": "manuell", "none": "ohne Nachweis"}


def _field(field, message):
    return HTTPException(422, {"field": field, "message": message})


def project_scope(project_id) -> str:
    """Vermerk am Dokument: als Beleg fuer dieses Vorhaben hochgeladen (MDCDocument.usage_scope)."""
    return f"vorhaben:{project_id}"


async def build_evidence(db: AsyncSession, tenant_id, user_id: str, document_id: Optional[str],
                         manual_reason: Optional[str], project_id=None, project_doc_ids=frozenset()) -> dict:
    """Nachweis pruefen und als JSON-Struktur liefern. Beleg hat Vorrang vor der Begruendung.
    Als Beleg zaehlt nur ein Dokument desselben Mandanten, das zu DIESEM Vorhaben gehoert: fuer das Vorhaben
    hochgeladen (usage_scope) oder bereits in seiner Dokumentliste."""
    if document_id:
        try:
            did = uuid.UUID(str(document_id))
        except ValueError:
            raise _field("evidence", "Der Beleg wurde nicht gefunden.")
        doc = (await db.execute(select(MDCDocument).where(MDCDocument.id == did,
                                                          MDCDocument.tenant_id == tenant_id))).scalar_one_or_none()
        if doc is None or doc.rights_revoked_at:
            raise _field("evidence", "Der Beleg wurde nicht gefunden.")
        if did not in project_doc_ids and (project_id is None or doc.usage_scope != project_scope(project_id)):
            raise _field("evidence", "Dieser Beleg gehört nicht zu diesem Vorhaben. Bitte hier hochladen.")
        return {"kind": "document", "document_id": str(doc.id), "by": user_id, "at": datetime.utcnow().isoformat()}
    reason = (manual_reason or "").strip()
    if len(reason) < MIN_REASON:
        raise _field("evidence", "Bitte einen Beleg hochladen oder begründen, warum der Wert ohne Beleg erfasst wird "
                                 f"(mindestens {MIN_REASON} Zeichen).")
    return {"kind": "manual", "reason": reason[:1000], "by": user_id, "at": datetime.utcnow().isoformat()}


def offer_evidence(offer) -> dict:
    """Nachweis fuer den Preis einer Angebotsversion."""
    raw = getattr(offer, "raw_extracted_json", None) if offer is not None else None
    raw = raw if isinstance(raw, dict) else {}
    ev = raw.get("evidence")
    if isinstance(ev, dict) and ((ev.get("kind") == "document" and _doc_id(ev)) or ev.get("kind") == "manual"):
        return ev
    if raw.get("source") == "verhandlungsergebnis":
        return {"kind": "none"}  # vor NX-036 ohne Nachweis eingetragen
    if raw.get("mdc_document_id") or getattr(offer, "source_document_id", None):
        return {"kind": "document", "document_id": raw.get("mdc_document_id"), "implicit": True}
    return {"kind": "none"}


def project_invoice_evidence(p) -> Optional[dict]:
    if getattr(p, "invoiced_amount", None) is None:
        return None
    ev = getattr(p, "invoice_evidence_json", None)
    if isinstance(ev, dict) and ((ev.get("kind") == "document" and _doc_id(ev)) or ev.get("kind") == "manual"):
        return ev
    return {"kind": "none"}


def _doc_id(ev) -> Optional[uuid.UUID]:
    if not isinstance(ev, dict) or ev.get("kind") != "document" or not ev.get("document_id"):
        return None
    try:
        return uuid.UUID(str(ev["document_id"]))
    except ValueError:
        return None


def evidence_document_ids(offers, p) -> set:
    """Dokument-IDs aus gespeicherten Nachweisen; ungueltige Eintraege werden uebersprungen."""
    ids = set()
    for o in offers:
        raw = o.raw_extracted_json if isinstance(o.raw_extracted_json, dict) else {}
        did = _doc_id(raw.get("evidence"))
        if did:
            ids.add(did)
    did = _doc_id(getattr(p, "invoice_evidence_json", None))
    if did:
        ids.add(did)
    return ids


def label(ev: Optional[dict]) -> Optional[str]:
    if not ev:
        return None
    text = LABELS.get(ev.get("kind"), ev.get("kind"))
    if ev.get("kind") == "manual" and ev.get("reason"):
        text += ": " + ev["reason"]
    return text


# ---------------------------------------------------------------------------
# CSV-Export
# ---------------------------------------------------------------------------

CSV_COLUMNS = [
    ("title", "Vorhaben"), ("phase_label", "Status"), ("supplier", "Beauftragter Anbieter"), ("currency", "Währung"),
    ("baseline", "Ausgangsbasis"), ("baseline_label", "Bezug Ausgangsbasis"), ("baseline_date", "Datum Ausgangsbasis"),
    ("agreed", "Vereinbart"), ("agreed_at", "Entscheidung am"), ("agreed_evidence_label", "Nachweis vereinbart"),
    ("invoiced_amount", "Abgerechnet"), ("realized", "Realisiert"), ("realized_at", "Abrechnung am"),
    ("realized_evidence_label", "Nachweis realisiert"), ("potential", "Potenzial"), ("fee_pct", "Gebührensatz %"),
    ("fee", "Gebühr"), ("net", "Nettoeffekt"), ("project_id", "Vorhaben-ID"),
]
MONEY_KEYS = {"baseline", "agreed", "invoiced_amount", "realized", "potential", "fee", "net", "fee_pct"}
DATE_KEYS = {"baseline_date", "agreed_at", "realized_at"}


def _cell(key, value) -> str:
    if value is None:
        return ""
    s = str(value)
    if key in MONEY_KEYS:
        return s.replace(".", ",")          # deutsches Dezimalkomma, ohne Tausenderpunkt (Excel-tauglich)
    if key in DATE_KEYS:
        return s[:10]
    if s[:1] in ("=", "+", "-", "@", "\t", "\r", "\n") or s.lstrip()[:1] in ("=", "+", "-", "@"):
        s = "'" + s                         # keine Formeln in Tabellenprogrammen (CSV-Injection)
    return s


def savings_csv(rows: list[dict]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    w.writerow([h for _, h in CSV_COLUMNS])
    for r in rows:
        w.writerow([_cell(k, r.get(k)) for k, _ in CSV_COLUMNS])
    return ("﻿" + buf.getvalue()).encode("utf-8")  # BOM: Umlaute in Excel korrekt
