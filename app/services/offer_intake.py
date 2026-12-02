"""
Angebotseingang -- ein Weg fuer alle Quellen (E-Mail-Anhang, Upload im
Vorhaben, Bestandsangebot beim Einstieg "Ich habe schon ein Angebot").

Ablauf:
  1. Datei unveraendert im Master Data Center ablegen (Dokumenttyp 'offer',
     Hash-Duplikaterkennung, Text lesen) -- das Original bleibt nachweisbar.
  2. Angebotsfelder per KI extrahieren (kein `tools=`, fehlende Felder bleiben
     leer, nichts wird geraten) und als RFQOffer speichern. Ein erneutes
     Angebot desselben Bieters wird als neue Version gefuehrt, die alte als
     'superseded' markiert.
  3. Vergleichbarkeit (deterministisch) + AGB-/Compliance-Pruefung
     (services/offer_compliance) -> OfferReview.
  4. Eingangsbestaetigung als ENTWURF (Versand erst nach Freigabe),
     Zeitstrahl-Eintrag + Meilenstein-Mail an den Kunden.
"""
import asyncio
import hashlib
import logging
import os
import tempfile
import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional

from sqlalchemy import select, desc
from sqlalchemy.ext.asyncio import AsyncSession

from models_contracts import (
    RFQ, RFQStatus, RFQInvitation, RFQAction, RFQActionStatus, RFQOffer, OfferStatus, ComparabilityFlag,
)
from models_mdc import MDCDocument, MDCDocumentVersion, MDCDocumentType, MDCImportStatus, MDCSupplier
from models_projects import Project, ProjectStatus, OfferReview
from models_sourcing import SupplierCandidate, SourcingRequest, OutreachMessage, OutreachDirection, OutreachReminderTimer
from services import operating_mode
from services.project_results import offer_total

logger = logging.getLogger(__name__)

UPLOAD_DIR = Path(os.getenv("MDC_UPLOAD_DIR", "/app/uploads/mdc"))
OFFER_EXTENSIONS = {".pdf", ".docx", ".doc", ".xlsx", ".xls", ".csv"}


def _dec(v) -> Optional[Decimal]:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float, Decimal)):
        return Decimal(str(v))
    s = str(v).strip().replace("EUR", "").replace("€", "").replace(" ", "")
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return Decimal(s)
    except (InvalidOperation, ValueError):
        return None


def _in_text(v: Optional[Decimal], text: str) -> bool:
    """Ganzzahliger Teil des Betrags muss als Ziffernfolge im Text stehen
    (1.234,00 / 1234.00 / 1 234 -> 1234) -- Schutz gegen erfundene Zahlen."""
    import re
    if v is None:
        return False
    digits = re.sub(r"\D", "", str(int(v)))
    return bool(digits) and digits in re.sub(r"\D", "", text or "")


def _price_dec(v, text: str, name: str, notes: list) -> Optional[Decimal]:
    """Preis aus der KI-Antwort. Ein Text wie "13.832" ist mehrdeutig (13.832 € oder 13,832 €): er gilt nur,
    wenn der deutsche Betrag im Dokument steht ("13.832,00" / "13.832 EUR"); sonst noch nicht ermittelt (NX-005)."""
    import re
    if isinstance(v, str):
        s = v.strip().replace("EUR", "").replace("€", "").strip()
        if re.fullmatch(r"-?[1-9]\d{0,2}(\.\d{3})+", s):
            if re.search(rf"(?<![\d.,]){re.escape(s)}(,\d{{1,2}}|\s*(€|eur)|(?![\d.,]))", text or "", re.IGNORECASE):
                return _dec_de(s)
            notes.append(f"{name} „{s}“ nicht eindeutig lesbar -- noch nicht ermittelt.")
            return None
    return _dec(v)


def reconcile_prices(extracted: dict, text: str) -> dict:
    """Bringt Einzelpreis, Menge, Zusatzkosten und ausdruecklich genannten
    Gesamtpreis in Einklang. Massgeblich ist im Zweifel der im Dokument
    stehende Gesamtpreis; Betraege ohne Beleg im Text werden verworfen."""
    notes = []
    up, qty = _price_dec(extracted.get("unit_price"), text, "Einzelpreis", notes), _dec(extracted.get("quantity"))
    fr, oc = _dec(extracted.get("freight_cost")), _dec(extracted.get("other_costs"))
    tp = _price_dec(extracted.get("total_price"), text, "Gesamtpreis", notes)
    for name, val in (("Gesamtpreis", tp), ("Einzelpreis", up)):
        if val is not None and not _in_text(val, text):
            notes.append(f"{name} {val} nicht im Dokument belegt -- verworfen.")
    tp = tp if _in_text(tp, text) else None
    up = up if _in_text(up, text) else None
    # Optionale Positionen aendern den Angebotspreis NIE (QA NX-001): der belegte Dokumentpreis bleibt
    # massgeblich fuer Vergleich, Verhandlung, Zusage und Einsparung; Optionen erscheinen nur als Hinweis.
    optional_notes, optional_verified = _optional_items(extracted.get("optional_items"), text, tp)
    extras = (fr or Decimal("0")) + (oc or Decimal("0"))
    if tp is not None:
        q = qty or Decimal("1")
        if up is None:
            up, qty = tp, Decimal("1")
            if extras == tp:  # Gesamtsumme faelschlich als Zusatzkosten erfasst
                fr = oc = Decimal("0")
        elif abs(up * q + extras - tp) > Decimal("0.01") and abs(up * q - tp) > Decimal("0.01"):
            notes.append(f"Einzelpositionen ergeben nicht den genannten Gesamtpreis {tp} -- Gesamtpreis uebernommen.")
            up, qty, fr, oc = tp, Decimal("1"), Decimal("0"), Decimal("0")
        elif abs(up * q + extras - tp) <= Decimal("0.01") and extras:
            # Zusatzkosten sind bereits im Gesamtpreis enthalten -> nicht doppelt zaehlen
            up, qty, fr, oc = tp, Decimal("1"), Decimal("0"), Decimal("0")
    out = dict(extracted)
    out.update({"unit_price": up, "quantity": qty, "freight_cost": fr, "other_costs": oc, "total_price": tp,
                "price_notes": notes, "optional_notes": optional_notes, "optional_items_verified": optional_verified})
    return out


def add_extraction_notes(review, extracted) -> None:
    """Hinweise aus der Preis-/Optionspruefung an die Pruefung haengen. `extracted` ist das Ergebnis von
    reconcile_prices oder das gespeicherte raw_extracted_json (erneute Pruefung, QA NX-001)."""
    if not isinstance(extracted, dict):
        return
    extra = [{"code": "price_extraction", "source": "regel", "severity": "info", "message": n, "quote": None}
             for n in extracted.get("price_notes") or [] if isinstance(n, str)]
    extra += [f for f in extracted.get("optional_notes") or [] if isinstance(f, dict)]
    if extra:
        review.findings_json = list(review.findings_json or []) + extra


def _dec_de(v) -> Optional[Decimal]:
    """Wie _dec, liest aber "1.580" als deutsches Tausenderformat (1580). Nur fuer Betraege aus deutschen
    Angebotszitaten (Optionspfad) -- allgemein wuerde es "0.125" faelschlich als 125 lesen (QA NX-001)."""
    import re
    if isinstance(v, str):
        s = v.strip().replace("EUR", "").replace("€", "").replace(" ", "")
        if re.fullmatch(r"-?[1-9]\d{0,2}(\.\d{3})+", s):
            return _dec(s.replace(".", ""))
    return _dec(v)


def _amounts_in(quote: str) -> list[Decimal]:
    """Alle Geldbetraege, die im Zitat als eigene Zahl stehen (deutsches Format: 1.580,00 / 580,00 / 580)."""
    import re
    out = []
    for m in re.finditer(r"(?<![\d.,])\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?(?![\d.,])|(?<![\d.,])\d+(?:,\d{1,2})?(?![\d.,])", quote or ""):
        v = _dec_de(m.group(0))
        if v is not None:
            out.append(v)
    return out


def _fmt_eur(v: Decimal) -> str:
    return f"{v:,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")


_OPTION_WORDS = ("optional", "abwählbar", "abwaehlbar", "auf wunsch", "wahlweise", "upgrade", "alternativ",
                 "nicht enthalten", "zusätzlich", "zuzüglich", "zzgl", "aufpreis", "option")
# Wendungen, die ein Options-Schlagwort verneinen ("Montage ohne Aufpreis enthalten" ist keine Option).
_NOT_OPTION_PHRASES = ("ohne aufpreis", "kein aufpreis", "keinen aufpreis", "ohne zusätzliche kosten",
                       "ohne zusaetzliche kosten", "ohne zusatzkosten", "keine zusätzlichen kosten",
                       "keine zusaetzlichen kosten")


def _option_key(quote_lower: str) -> str:
    for p in _NOT_OPTION_PHRASES:
        quote_lower = quote_lower.replace(p, " ")
    return quote_lower


def _optional_items(items, text: str, tp: Optional[Decimal]) -> tuple[list, list]:
    """Optionale/abwaehlbare Positionen (NX-001) -- nur als Hinweis, der Angebotspreis bleibt unveraendert.
    Eine Position zaehlt nur mit woertlichem Zitat; ihr Preis nur, wenn er im EIGENEN Zitat als eigene Zahl
    steht. Gleiche Positionen (gleiches Zitat) zaehlen einmal. 'included_in_total' kommt von der KI und wird
    deshalb nur fuer den Wortlaut des Hinweises genutzt, nie fuer eine Rechnung, die Entscheidungen steuert.
    Rueckgabe: (Pruefungs-Feststellungen, belegte Positionen)."""
    from services.rfq_classifier import quote_in_text
    findings, verified, seen = [], [], set()
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        desc_ = str(it.get("description") or "").strip()[:200] or "optionale Position"
        quote = it.get("quote")
        if not isinstance(quote, str) or not quote_in_text(quote, text):
            findings.append({"code": "optional_item", "source": "regel", "severity": "info", "quote": None,
                             "message": f"Optionale Position ohne Beleg im Dokument verworfen: {desc_}."})
            continue
        quote = " ".join(quote.split())[:300]
        key = quote.lower()
        if key in seen:
            continue
        seen.add(key)
        okey = _option_key(key)
        if not any(w in okey for w in _OPTION_WORDS):
            # Die KI darf eine Position nicht zur Option erklaeren, die das Angebot nicht so nennt.
            findings.append({"code": "optional_item", "source": "regel", "severity": "info", "quote": quote,
                             "message": f"Nicht als optional gekennzeichnet, daher als regulaere Position gewertet: {desc_}."})
            continue
        price = _dec_de(it.get("price"))
        price = price if price is not None and price > 0 and price in _amounts_in(quote) else None
        inc = it.get("included_in_total")
        included = inc is True or (isinstance(inc, str) and inc.strip().lower() in ("true", "ja", "yes"))
        if any(w in okey for w in ("nicht enthalten", "nicht im preis", "zusätzlich", "zzgl", "zuzüglich", "aufpreis")):
            included = False  # der Wortlaut des Angebots schlaegt die KI-Einschaetzung
        if price is not None and _amounts_in(quote) and price != _amounts_in(quote)[-1]:
            price_unclear = True  # z. B. Stueckpreis statt Zeilensumme gemeldet
        else:
            price_unclear = False
        verified.append({"description": desc_, "price": str(price) if price is not None else None,
                         "included_in_total": included, "quote": quote})
        if price is None or price_unclear:
            msg, sev = f"Optionale Position im Angebot, Preis nicht eindeutig belegt – bitte prüfen: {desc_}.", "warning"
            verified[-1]["price"] = None
        elif included and tp is not None and price < tp:
            msg, sev = (f"Abwählbare Position im Angebotspreis enthalten: {desc_} ({_fmt_eur(price)}, belegt). "
                        f"Ohne sie ergäben sich {_fmt_eur(tp - price)} (berechnet, nur zum Vergleich – "
                        f"maßgeblich bleibt der Angebotspreis)."), "info"
        elif included:
            msg, sev = f"Abwählbare Position, laut Auswertung im Preis enthalten: {desc_} ({_fmt_eur(price)}) – bitte prüfen.", "warning"
        else:
            msg, sev = f"Zusätzlich angeboten, nicht im Angebotspreis: {desc_} ({_fmt_eur(price)}).", "info"
        findings.append({"code": "optional_item", "source": "regel", "severity": sev, "quote": quote, "message": msg})
    return findings, verified


def _date(v) -> Optional[datetime]:
    if not v:
        return None
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(str(v).strip()[:10], fmt)
        except ValueError:
            continue
    return None


async def store_offer_file(db: AsyncSession, tenant_id, filename: str, data: bytes, supplier_name: Optional[str],
                           category_id=None, actor: str = "system", source: str = "email",
                           document_type: MDCDocumentType = MDCDocumentType.offer,
                           usage_purpose: str = "Angebotsbewertung im Vorhaben") -> tuple[MDCDocument, MDCDocumentVersion, str]:
    """Legt die Datei als MDC-Dokument (Typ offer) ab und liefert den Text.
    Exakt gleiche Datei (Hash) beim gleichen Mandanten -> bestehende Version."""
    from services.pdf_parser import extract_text
    suffix = Path(filename or "").suffix.lower()
    if suffix not in OFFER_EXTENSIONS:
        raise ValueError(f"Dateityp {suffix or '?'} wird nicht unterstuetzt.")
    file_hash = hashlib.sha256(data).hexdigest()
    dup = (await db.execute(select(MDCDocumentVersion).where(
        MDCDocumentVersion.tenant_id == tenant_id, MDCDocumentVersion.file_hash == file_hash)
        .order_by(MDCDocumentVersion.created_at).limit(1))).scalars().first()
    if dup:
        doc = (await db.execute(select(MDCDocument).where(MDCDocument.id == dup.document_id))).scalar_one()
        return doc, dup, dup.extracted_text or ""

    supplier_id = None
    if supplier_name:
        s = (await db.execute(select(MDCSupplier).where(MDCSupplier.tenant_id == tenant_id,
                                                         MDCSupplier.name == supplier_name.strip()))).scalar_one_or_none()
        if not s:
            s = MDCSupplier(tenant_id=tenant_id, name=supplier_name.strip())
            db.add(s)
            await db.flush()
        supplier_id = s.id

    doc = MDCDocument(tenant_id=tenant_id, category_id=category_id, supplier_id=supplier_id,
                      document_type=document_type, title=filename, created_by=str(actor),
                      usage_purpose=usage_purpose)
    db.add(doc)
    await db.flush()
    tenant_dir = UPLOAD_DIR / str(tenant_id)
    tenant_dir.mkdir(parents=True, exist_ok=True)
    stored = tenant_dir / f"{file_hash}{suffix}"
    if not stored.exists():
        stored.write_bytes(data)
    version = MDCDocumentVersion(tenant_id=tenant_id, document_id=doc.id, version_number=1, file_name=filename,
                                 file_path=str(stored), file_hash=file_hash, file_size_bytes=len(data), source=source,
                                 import_status=MDCImportStatus.uploaded, created_by=str(actor))
    db.add(version)
    await db.flush()
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(data)
        tmp_path = tmp.name
    try:
        text = await extract_text(tmp_path, filename)
    finally:
        os.unlink(tmp_path)
    if text and not text.startswith("[Error") and not text.startswith("[Unsupported"):
        version.extracted_text = text
        version.import_status = MDCImportStatus.parsed
    else:
        version.import_error = text or "Kein Text extrahiert."
        version.import_status = MDCImportStatus.needs_review
        text = ""
    from services.mdc_governance import audit
    await audit(db, tenant_id, actor, "document_uploaded", "document_version", version.id,
                document_id=str(doc.id), version_number=1, file_hash=file_hash, source=source)
    return doc, version, text


async def documents_for_offers(db: AsyncSession, offers) -> dict:
    """Beleg-Dokument je Angebot (offer.id -> MDCDocument): eigenes Dokument (rfq_offer_id) oder,
    wenn dieselbe Datei schon Beleg eines anderen Angebots ist, das verknuepfte (NX-033)."""
    import uuid as _uuid
    offers = list(offers)
    out = {}
    if not offers:
        return out
    for d in (await db.execute(select(MDCDocument).where(MDCDocument.rfq_offer_id.in_([o.id for o in offers])))).scalars().all():
        out.setdefault(d.rfq_offer_id, d)
    linked = {}
    for o in offers:
        did = (o.raw_extracted_json or {}).get("mdc_document_id") if o.id not in out else None
        try:
            linked[o.id] = _uuid.UUID(str(did)) if did else None
        except ValueError:
            linked[o.id] = None
    wanted = {v for v in linked.values() if v}
    if wanted:
        tenant_of = {o.id: o.tenant_id for o in offers}
        docs = {d.id: d for d in (await db.execute(select(MDCDocument).where(MDCDocument.id.in_(wanted)))).scalars().all()}
        for oid, did in linked.items():
            if did in docs and docs[did].tenant_id == tenant_of.get(oid):  # nur Belege desselben Mandanten
                out[oid] = docs[did]
    return out


async def project_for_rfq(db: AsyncSession, rfq: RFQ) -> Optional[Project]:
    p = (await db.execute(select(Project).where(Project.rfq_id == rfq.id))).scalars().first()
    if p:
        return p
    return (await db.execute(select(Project).where(Project.sourcing_request_id == rfq.sourcing_request_id))).scalars().first()


def compose_review_text(offer_text: str, attachments: list) -> tuple[str, list]:
    """Pruefungstext = Angebot + Text weiterer Anhaenge (gekennzeichnet). Unlesbare Anhaenge ergeben einen
    Hinweis mit Code attachment_unreadable (Klauseln dann nicht vollstaendig geprueft, NX-034)."""
    parts, notes = [offer_text or ""], []
    skipped = [str(a.get("name") or "Anhang")[:200] for a in attachments or [] if a.get("skip")]
    if skipped:
        notes.append({"code": "attachments_not_checked", "source": "regel", "severity": "warning", "quote": None,
                      "message": f"{len(skipped)} weitere(r) Anhang/Anhänge abgelegt, aber nicht auf Klauseln geprüft "
                                 f"({', '.join(skipped)[:300]}) -- bitte manuell prüfen."})
    for a in attachments or []:
        if a.get("skip"):
            continue
        name = str(a.get("name") or "Anhang")[:200]
        if (a.get("text") or "").strip():
            parts.append(f"--- Anhang: {name} ---\n{a['text']}")
        else:
            notes.append({"code": "attachment_unreadable", "source": "regel", "severity": "warning", "quote": None,
                          "message": f"Anhang „{name}“ enthält keinen lesbaren Text (z. B. Scan) -- darin enthaltene "
                                     "Bedingungen wurden nicht geprüft, bitte manuell prüfen."})
    return "\n\n".join(p for p in parts if p), notes


async def attachments_for_offer(db: AsyncSession, offer: RFQOffer) -> list:
    """Weitere Anhaenge eines Angebots (aus raw_extracted_json) mit aktuellem Text, fuer die erneute Pruefung."""
    import uuid as _uuid
    ids = []
    for x in (offer.raw_extracted_json or {}).get("attachment_document_ids") or []:
        try:
            ids.append(_uuid.UUID(str(x)))
        except ValueError:
            continue
    out = []
    for did in ids:
        d = (await db.execute(select(MDCDocument).where(MDCDocument.id == did))).scalar_one_or_none()
        if d is None or d.tenant_id != offer.tenant_id:  # nur Belege desselben Mandanten
            continue
        v = (await db.execute(select(MDCDocumentVersion).where(MDCDocumentVersion.document_id == d.id)
                              .order_by(desc(MDCDocumentVersion.version_number)))).scalars().first()
        out.append({"doc": d, "name": (v.file_name if v else d.title) or "Anhang", "text": (v.extracted_text if v else "") or "",
                    "skip": len(out) >= MAX_EXTRA_ATTACHMENTS})
    return out


async def run_review(db: AsyncSession, offer: RFQOffer, project: Optional[Project], offer_text: str, actor: str = "agent",
                     extra_findings: Optional[list] = None) -> OfferReview:
    from services.offer_compliance import review
    res = await asyncio.to_thread(review, offer, project, offer_text or "", extra_findings)
    rv = OfferReview(tenant_id=offer.tenant_id, offer_id=offer.id, project_id=project.id if project else None,
                     status=res["status"],
                     findings_json=res["findings"], offer_text_excerpt=(offer_text or "")[:4000],
                     rules_version=res["rules_version"], created_by=str(actor))
    db.add(rv)
    await db.flush()
    return rv


async def intake_offer(db: AsyncSession, rfq: RFQ, cand: SupplierCandidate, offer_text: str, actor: str = "agent",
                       doc: Optional[MDCDocument] = None, channel: str = "E-Mail", draft_receipt: bool = True,
                       preexisting: bool = False, reply_to: Optional[str] = None,
                       attachments: Optional[list] = None) -> tuple[RFQOffer, OfferReview]:
    """attachments: weitere Anhaenge derselben Mail (z. B. AGB) als [{"doc", "name", "text"}] -- sie gehen in die
    AGB-/Klauselpruefung ein, nicht in die Preisextraktion (NX-034)."""
    from services.agent_log import track
    project = await project_for_rfq(db, rfq)
    async with track("pruefer", f"Angebot von {cand.company_name} prüfen", tenant_id=rfq.tenant_id,
                     project_id=project.id if project else None, object_ref=channel) as run:
        offer, review = await _intake_offer(db, rfq, cand, offer_text, actor, doc, channel, draft_receipt, preexisting,
                                            reply_to, attachments or [])
        crit = sum(1 for f in review.findings_json or [] if f.get("severity") == "critical")
        warn = sum(1 for f in review.findings_json or [] if f.get("severity") == "warning")
        total = offer_total(offer)
        run.outcome = (f"Preis {total:.2f} {offer.currency}" if total is not None else "kein Preis erkannt") + \
                      f" · {crit} kritisch, {warn} Hinweis(e)" + (" · " + NOT_CHECKED_TEXT if review_incomplete(review) else "")
        if draft_receipt and not preexisting and cand.contact_email and channel != "E-Mail":
            run.add_pending(1)
    return offer, review


RECEIPT_BODY = ("Guten Tag,\n\nvielen Dank fuer Ihr Angebot -- es ist bei uns eingegangen (Vorgang {ref}).\n"
                "Wir pruefen es und melden uns in Kuerze bei Ihnen.\n\n"
                "Freundliche Gruesse,\nNegotiateX – KI-gestuetzte Beschaffungsassistenz\n"
                "(Automatische Eingangsbestaetigung)")


async def _send_receipt(db: AsyncSession, action: RFQAction, cand: SupplierCandidate, reply_to: Optional[str]) -> bool:
    """Eingangsbestaetigung sofort versenden. Einzige dokumentierte Ausnahme von der
    Freigabepflicht: fester Standardtext ohne Preise, Inhalte oder Zusagen (vom
    Inhaber am 11.11.2026 so entschieden). Wird als Outreach-Nachricht im Thread
    gespeichert, damit weitere Antworten des Dienstleisters zugeordnet werden."""
    from routers.rfq_contracts import _compute_hash
    from services.email_sender import send_negotiation_email
    try:
        res = await asyncio.to_thread(send_negotiation_email, action.recipient_email, action.rendered_subject,
                                      action.rendered_body, in_reply_to=reply_to, references=reply_to)
    except Exception:
        logger.exception(f"Eingangsbestaetigung an {action.recipient_email} fehlgeschlagen -- bleibt als Entwurf")
        return False
    if not res.get("sent"):
        return False
    action.payload_hash = _compute_hash(action.recipient_email, action.rendered_subject, action.rendered_body)
    action.status = RFQActionStatus.sent
    action.created_by = "agent:auto-eingangsbestaetigung"
    db.add(OutreachMessage(
        tenant_id=cand.tenant_id, supplier_candidate_id=cand.id, direction=OutreachDirection.outbound,
        message_id=res["message_id"], in_reply_to=reply_to, references_header=reply_to,
        from_addr="info@negotiatex.ai", to_addr=action.recipient_email[:255],
        subject=action.rendered_subject, body_text=action.rendered_body,
    ))
    return True


NOT_CHECKED_TEXT = "Klauseln nicht (vollständig) geprüft – bitte manuell prüfen"


def review_incomplete(rv) -> bool:
    """Klauselpruefung nicht vollstaendig gelaufen -- auch wenn der Status wegen kritischer Regelbefunde
    'critical' lautet (NX-034)."""
    from services.offer_compliance import INCOMPLETE_CODES
    if rv is None:
        return False
    return rv.status == "not_checked" or any(isinstance(f, dict) and f.get("code") in INCOMPLETE_CODES
                                             for f in rv.findings_json or [])


async def offers_evaluation(db: AsyncSession, rfq: RFQ, project: Optional[Project]) -> str:
    """Deterministische Auswertung aller aktuellen Angebote einer Anfrage (Code rechnet,
    die KI liefert nur die extrahierten Felder). Geht an Kunde und Einkaufsteam --
    nie an Dienstleister."""
    offers = (await db.execute(select(RFQOffer).where(RFQOffer.rfq_id == rfq.id, RFQOffer.status == OfferStatus.submitted)
                               .order_by(RFQOffer.received_at))).scalars().all()
    if not offers:
        return ""
    names = {c.id: c.company_name for c in (await db.execute(select(SupplierCandidate).where(
        SupplierCandidate.id.in_([o.supplier_candidate_id for o in offers])))).scalars().all()}
    rows, comparable = [], []
    for o in offers:
        rv = (await db.execute(select(OfferReview).where(OfferReview.offer_id == o.id)
                               .order_by(desc(OfferReview.created_at)))).scalars().first()
        crit = sum(1 for f in (rv.findings_json if rv else []) or [] if f.get("severity") == "critical")
        warn = sum(1 for f in (rv.findings_json if rv else []) or [] if f.get("severity") == "warning")
        total = offer_total(o)
        flag = getattr(o.comparability_flag, "value", o.comparability_flag) or ""
        cmp_label = {"comparable": "vergleichbar",
                     "flagged_different_scope": "eingeschränkt vergleichbar (abweichender Umfang)"}.get(flag, "Vergleichbarkeit offen")
        price = f"{total:,.2f} {o.currency} netto".replace(",", "X").replace(".", ",").replace("X", ".") if total is not None \
            else "Preis nicht erkannt – bitte prüfen"
        raw = o.raw_extracted_json if isinstance(o.raw_extracted_json, dict) else {}
        lq = _dec(raw.get("lump_sum_quantity"))
        if flag == "comparable" and lq is not None and raw.get("lump_sum_quote"):
            cmp_label += f" (Gesamtpreis für {lq.normalize():f} Stück, belegt: „{str(raw['lump_sum_quote'])[:120]}“)"
        opts = [it for it in raw.get("optional_items_verified") or [] if isinstance(it, dict)]
        inc = [_dec(it.get("price")) for it in opts if it.get("included_in_total") and _dec(it.get("price")) is not None]
        extra = [it for it in opts if not it.get("included_in_total")]
        opt_txt = ""
        if inc and total is not None and sum(inc) < total:
            opt_txt += (f" · enthält abwählbare Position(en) für {_fmt_eur(sum(inc))} (belegt); "
                        f"ohne sie {_fmt_eur(total - sum(inc))} (berechnet)")
        if extra:
            opt_txt += f" · {len(extra)} weitere Option(en) zusätzlich angeboten, nicht im Preis"
        if any(it.get("price") is None for it in opts):
            opt_txt += " · optionale Position mit unklarem Preis – bitte prüfen"
        rows.append(f"- {names.get(o.supplier_candidate_id, 'Anbieter')}: {price} · {cmp_label} · "
                    f"{crit} kritische Punkte, {warn} Hinweise" + (" · " + NOT_CHECKED_TEXT if review_incomplete(rv) else "")
                    + opt_txt)
        if total is not None and flag == "comparable":
            comparable.append((total, names.get(o.supplier_candidate_id, "Anbieter")))
    text = f"Stand der Angebote ({len(offers)}):\n" + "\n".join(rows)
    if comparable:
        best_total, best_name = min(comparable)
        text += f"\n\nGünstigstes vergleichbares Angebot: {best_name}."
        ceiling = getattr(project, "budget_ceiling", None) if project else None
        if ceiling:
            diff = (Decimal(ceiling) - best_total) / Decimal(ceiling) * 100
            text += f" Es liegt {abs(diff):.1f} % {'unter' if diff >= 0 else 'ÜBER'} Ihrer Budget-Obergrenze."
    else:
        text += "\n\nNoch kein Angebot ist sicher vergleichbar – Details in der Angebotsansicht."
    return text


async def _intake_offer(db: AsyncSession, rfq: RFQ, cand: SupplierCandidate, offer_text: str, actor: str,
                        doc: Optional[MDCDocument], channel: str, draft_receipt: bool,
                        preexisting: bool, reply_to: Optional[str] = None,
                        attachments: Optional[list] = None) -> tuple[RFQOffer, OfferReview]:
    from services.rfq_classifier import extract_offer_fields, _comparability, verify_priced_quantity
    attachments = attachments or []
    extracted = await asyncio.to_thread(extract_offer_fields, offer_text) if offer_text else {}
    extracted = reconcile_prices(extracted, offer_text or "")
    # NX-001: Menge, fuer die der Gesamtpreis gilt -- nur mit woertlichem Beleg
    lump_sum = verify_priced_quantity(extracted, offer_text or "")
    if lump_sum:
        extracted["lump_sum_quantity"], extracted["lump_sum_quote"] = lump_sum["quantity"], lump_sum["quote"]

    previous = (await db.execute(select(RFQOffer).where(
        RFQOffer.rfq_id == rfq.id, RFQOffer.supplier_candidate_id == cand.id, RFQOffer.status == OfferStatus.submitted,
    ).order_by(desc(RFQOffer.version)))).scalars().first()

    offer = RFQOffer(
        tenant_id=rfq.tenant_id, rfq_id=rfq.id, supplier_candidate_id=cand.id,
        version=(previous.version + 1) if previous else 1,
        unit_price=_dec(extracted.get("unit_price")), quantity=_dec(extracted.get("quantity")),
        freight_cost=_dec(extracted.get("freight_cost")) or Decimal("0"), other_costs=_dec(extracted.get("other_costs")) or Decimal("0"),
        currency=(extracted.get("currency") or rfq.currency or "EUR")[:10],
        delivery_date=(str(extracted["delivery_date"])[:100] if extracted.get("delivery_date") else None),
        payment_terms=extracted.get("payment_terms"), offer_validity_until=_date(extracted.get("offer_validity_until")),
        scope_note=extracted.get("scope_note"), spec_confirmed=extracted.get("spec_confirmed"),
        raw_extracted_json={**{k: (v if isinstance(v, list) or v is None else str(v)) for k, v in extracted.items()}, "channel": channel,
                            **({"mdc_document_id": str(doc.id)} if doc is not None else {}),
                            **({"attachment_document_ids": [str(a["doc"].id) for a in attachments]} if attachments else {})},
        created_by=str(actor),
    )
    flag, note = _comparability(offer.quantity, rfq.expected_quantity, offer.scope_note, offer.spec_confirmed, lump_sum)
    offer.comparability_flag = ComparabilityFlag(flag)
    offer.comparability_note = note
    db.add(offer)
    await db.flush()
    if previous:
        previous.status = OfferStatus.superseded
        previous.superseded_by_id = offer.id
    if doc is not None and doc.rfq_offer_id is None:
        # Gleiche Datei schon Beleg eines anderen Angebots: dort bleiben (nicht umhaengen, NX-033);
        # dieses Angebot verweist ueber raw_extracted_json["mdc_document_id"] darauf.
        doc.rfq_offer_id = offer.id
    if rfq.status in (RFQStatus.draft, RFQStatus.sent):
        rfq.status = RFQStatus.collecting_offers

    receipt_sent = False
    if draft_receipt and cand.contact_email and not preexisting:
        action = RFQAction(
            tenant_id=rfq.tenant_id, rfq_id=rfq.id, supplier_candidate_id=cand.id, kind="receipt_confirmation",
            recipient_email=cand.contact_email,
            rendered_subject=operating_mode.mark_subject(f"Eingangsbestaetigung Ihres Angebots / {str(cand.id)[:8]}",
                                                         await operating_mode.is_live(db, rfq.tenant_id,
                                                                                      sourcing_request_id=rfq.sourcing_request_id)),
            rendered_body=RECEIPT_BODY.format(ref=str(rfq.id)[:8]),
            status=RFQActionStatus.draft, created_by=str(actor),
        )
        db.add(action)
        await db.flush()
        # Per E-Mail eingegangene Angebote bestaetigt der Agent sofort; bei Upload durch
        # Kunde/Experte (Post, Portal) bleibt es beim Entwurf.
        if channel == "E-Mail":
            receipt_sent = await _send_receipt(db, action, cand, reply_to)

    project = await project_for_rfq(db, rfq)
    review_text, notes = compose_review_text(offer_text, attachments)
    review = await run_review(db, offer, project, review_text, actor, extra_findings=notes)
    add_extraction_notes(review, extracted)

    if project:
        from services.projects import add_event
        crit = sum(1 for f in review.findings_json or [] if f.get("severity") == "critical")
        warn = sum(1 for f in review.findings_json or [] if f.get("severity") == "warning")
        what = "Bestehendes Angebot erfasst" if preexisting else f"Angebot von {cand.company_name} eingegangen"
        if offer.version > 1:
            what = f"Neue Angebotsversion {offer.version} von {cand.company_name}"
        detail = f"Pruefung: {crit} kritische Punkte, {warn} Hinweise." if (crit or warn) else "Pruefung ohne Auffaelligkeiten."
        if review_incomplete(review):
            detail += f" {NOT_CHECKED_TEXT}."
        if project.status in (ProjectStatus.sourcing, ProjectStatus.collecting_offers, ProjectStatus.briefing):
            project.status = ProjectStatus.evaluating
        await db.flush()
        evaluation = "" if preexisting else await offers_evaluation(db, rfq, project)
        full = detail + (f"\n\n{evaluation}" if evaluation else "")
        await add_event(db, project, "offer_received", what, full, milestone=True, link_tab="angebote")
        if receipt_sent:
            await add_event(db, project, "receipt_sent", f"Eingangsbestätigung an {cand.company_name} versendet",
                            "Automatische Bestätigung ohne Inhalte oder Zusagen.")
        if not preexisting:
            from services.projects import notify_team
            await notify_team(db, project, what, full + f"\n\nAngebote ansehen: https://negotiatex.ai/arbeitsbereich/vorhaben/"
                                                      f"{project.id}/angebote")
    return offer, review


async def _latest_sent_invitation(db: AsyncSession, cand: SupplierCandidate) -> Optional[RFQInvitation]:
    return (await db.execute(select(RFQInvitation).where(
        RFQInvitation.supplier_candidate_id == cand.id, RFQInvitation.sent_at.isnot(None),
    ).order_by(desc(RFQInvitation.sent_at)))).scalars().first()


async def _invitation_from_first_contact(db: AsyncSession, cand: SupplierCandidate) -> Optional[RFQInvitation]:
    """Dienstleister schicken ihr Angebot oft direkt als Antwort auf die Erstanfrage --
    ohne den Umweg ueber eine formelle Angebotsanfrage. Gehoert der Kandidat zu einem
    laufenden Vorhaben und wurde er nachweislich angeschrieben, gilt die Erstanfrage
    als Einladung: Anfrage (RFQ) anlegen bzw. wiederverwenden und die Einladung mit
    Zeitpunkt und Message-ID des Erstkontakts nachtragen."""
    from services.projects import project_for_request
    project = await project_for_request(db, cand.sourcing_request_id)
    if not project or getattr(project.status, "value", project.status) in ("briefing", "awarded", "cancelled"):
        return None
    first = (await db.execute(select(OutreachMessage).where(
        OutreachMessage.supplier_candidate_id == cand.id, OutreachMessage.direction == OutreachDirection.outbound,
    ).order_by(OutreachMessage.occurred_at))).scalars().first()
    if not first:
        return None
    from routers.projects import _ensure_rfq
    req = (await db.execute(select(SourcingRequest).where(SourcingRequest.id == cand.sourcing_request_id))).scalar_one()
    rfq = await _ensure_rfq(db, project, req, "agent")
    inv = (await db.execute(select(RFQInvitation).where(RFQInvitation.rfq_id == rfq.id,
                                                        RFQInvitation.supplier_candidate_id == cand.id))).scalars().first()
    if inv is None:
        inv = RFQInvitation(tenant_id=cand.tenant_id, rfq_id=rfq.id, supplier_candidate_id=cand.id)
        db.add(inv)
    inv.sent_at = inv.sent_at or first.occurred_at or datetime.utcnow()
    inv.message_id = inv.message_id or first.message_id
    await db.flush()
    logger.info(f"Angebot von {cand.company_name} direkt auf Erstanfrage -- als Einladung zu RFQ {rfq.id} erfasst")
    return inv


MAX_EXTRA_ATTACHMENTS = 5
_TERMS_WORDS = ("agb", "geschäftsbedingung", "geschaeftsbedingung", "bedingungen", "terms", "conditions", "vertragsbedingung",
                "lieferbedingung", "zahlungsbedingung", "datenschutz", "avv", "auftragsverarbeitung")
_OFFER_WORDS = ("angebot", "offer", "quote", "quotation", "kostenvoranschlag", "kva", "preis")


def _looks_like_terms(filename: str) -> bool:
    n = (filename or "").lower()
    return any(w in n for w in _TERMS_WORDS)


def _attachment_rank(att: dict) -> int:
    """0 = sieht nach Angebot aus, 1 = neutral, 2 = sieht nach Bedingungen aus."""
    n = (att.get("filename") or "").lower()
    if any(w in n for w in _OFFER_WORDS) and not _looks_like_terms(n):
        return 0
    return 2 if _looks_like_terms(n) else 1


async def intake_from_email(db: AsyncSession, m: dict, cand: SupplierCandidate) -> Optional[dict]:
    """Antwort eines eingeladenen Bieters mit Angebotsanhang. Rueckgabe None,
    wenn die Mail kein Angebot im Sinne dieses Pfades ist (dann greift die
    normale Outreach-Verarbeitung)."""
    attachments = [a for a in (m.get("attachments") or []) if Path(a["filename"]).suffix.lower() in OFFER_EXTENSIONS]
    if not attachments:
        return None
    inv = await _latest_sent_invitation(db, cand) or await _invitation_from_first_contact(db, cand)
    if not inv:
        return None
    rfq = (await db.execute(select(RFQ).where(RFQ.id == inv.rfq_id))).scalar_one()
    from services.agent_log import annotate
    proj = await project_for_rfq(db, rfq)
    annotate(tenant_id=cand.tenant_id, object_ref=cand.company_name, task="Angebotsmail entgegennehmen",
             project_id=proj.id if proj else None, outcome=f"Angebot von {cand.company_name} empfangen und geprüft")

    if m.get("message_id"):
        if (await db.execute(select(OutreachMessage).where(OutreachMessage.message_id == m["message_id"]))).scalar_one_or_none():
            return {"matched": True, "duplicate": True}
    db.add(OutreachMessage(
        tenant_id=cand.tenant_id, supplier_candidate_id=cand.id, direction=OutreachDirection.inbound,
        message_id=m.get("message_id") or f"<generated-{uuid.uuid4()}@negotiatex.ai>",
        in_reply_to=m.get("in_reply_to"), references_header=m.get("references_header"),
        from_addr=(m.get("from_addr") or "")[:255], to_addr=(m.get("to_addr") or "info@negotiatex.ai")[:255],
        subject=m.get("subject"), body_text=m.get("body_text") or "", raw_source=m.get("raw_source"),
    ))
    for t in (await db.execute(select(OutreachReminderTimer).where(
            OutreachReminderTimer.supplier_candidate_id == cand.id, OutreachReminderTimer.cancelled == False,  # noqa: E712
            OutreachReminderTimer.fired == False))).scalars().all():  # noqa: E712
        t.cancelled = True

    project = await project_for_rfq(db, rfq)
    results = []
    # Ein Angebot pro Mail. Welcher Anhang das Angebot ist, entscheidet der Dateiname; alle weiteren
    # (z. B. AGB) werden ebenfalls abgelegt und in die Klauselpruefung einbezogen (NX-034).
    ordered = sorted(attachments, key=_attachment_rank)
    # Alle weiteren Anhaenge werden abgelegt; in die Klauselpruefung gehen hoechstens MAX_EXTRA_ATTACHMENTS
    # (Bedingungen zuerst). Nicht gepruefte erscheinen als Hinweis -- nichts faellt stumm weg (QA NX-034).
    main, extras = ordered[0], sorted(ordered[1:], key=lambda a: not _looks_like_terms(a["filename"]))
    cat_id = project.category_id if project else None
    extra_docs = []
    for i, att in enumerate(extras):
        is_terms = _looks_like_terms(att["filename"])
        d, _v, t = await store_offer_file(db, cand.tenant_id, att["filename"], att["data"], cand.company_name, category_id=cat_id,
                                          source="email", document_type=MDCDocumentType.contract if is_terms else MDCDocumentType.other,
                                          usage_purpose="Anhang zum Angebot (Bedingungen)" if is_terms else "Anhang zum Angebot")
        extra_docs.append({"doc": d, "name": att["filename"], "text": t, "skip": i >= MAX_EXTRA_ATTACHMENTS})
    for att in (main,):
        doc, version, text = await store_offer_file(db, cand.tenant_id, att["filename"], att["data"], cand.company_name,
                                                    category_id=cat_id, source="email")
        full_text = f"{text}\n\n--- Begleittext der E-Mail ---\n{m.get('body_text') or ''}" if text else (m.get("body_text") or "")
        offer, review = await intake_offer(db, rfq, cand, full_text, actor="agent", doc=doc, channel="E-Mail",
                                           reply_to=m.get("message_id"), attachments=extra_docs)
        results.append({"offer_id": str(offer.id), "version": offer.version, "review": review.status, "document_id": str(doc.id),
                        "attachments": [str(a["doc"].id) for a in extra_docs]})
    await db.commit()
    return {"matched": True, "kind": "offer", "offers": results}
