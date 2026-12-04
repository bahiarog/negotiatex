"""
NX-032: Pruefpaket je Vorhaben fuer Wirtschaftspruefer und interne Revision.

Ein ZIP mit allem, was zum Vorhaben gehoert -- nur Daten des Mandanten, dem das Vorhaben gehoert:

  README.txt                 Inhalt, Erzeugung, Pruefanleitung fuer die Hashes
  manifest.json              jede Datei mit SHA-256 und Groesse, Paket-Metadaten
  vorhaben.json              Stammdaten des Vorhabens, Mandat, Zuschlag, Abrechnung mit Nachweis, Betrieb
  zeitstrahl.csv / .json     alle Ereignisse (auch interne), chronologisch
  freigaben.csv / .json      jede Freigabe: Wer, wann, Hash bei Freigabe, Hash aus dem gespeicherten Inhalt neu berechnet
  ablehnungen.json           verworfene/abgelehnte Entwuerfe mit Akteur, Grund und Inhalts-Hash
  nachrichten.json           alle Entwuerfe und versandten Nachrichten an Dienstleister (Text, Status)
  mails/                     ein- und ausgehende Mails; Eingaenge im Original (.eml), sonst Kopf + Text (.txt)
  dokumente/                 alle Versionen aller Belege (Briefing, Angebote, Anhaenge, Belege), Hash geprueft
  angebote.json              alle Angebotsversionen mit erkannten Werten, Vergleichbarkeit und Nachweis
  pruefberichte.json         AGB-/Konditionspruefungen mit Feststellungen und Zitaten
  ndas.json                  Vertraulichkeitsvereinbarungen (Entwurfstext, Status)
  ergebnis.json              Einsparungsberechnung (Ausgangsbasis, vereinbart, realisiert, Nachweise)
  betrieb.json               Test-/Produktivbetrieb und Protokoll der Umschaltungen

Das Paket wird bei jedem Abruf neu erzeugt; der Abruf selbst steht mit Manifest-Hash im (unveraenderlichen)
Zeitstrahl. So laesst sich spaeter nachweisen, welcher Stand an wen ging.
"""
import csv
import hashlib
import io
import json
import os
import re
import uuid
import zipfile
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

FORMAT_VERSION = "nx-audit-1"


def _j(v):
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, uuid.UUID):
        return str(v)
    if hasattr(v, "value"):
        return v.value
    return v


def _row(obj, fields) -> dict:
    return {f: _j(getattr(obj, f, None)) for f in fields}


def _dump(data) -> bytes:
    return json.dumps(data, ensure_ascii=False, indent=2, default=_j).encode("utf-8")


def _csv(rows: list[dict], columns: list[str]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    w.writerow(columns)
    for r in rows:
        cells = []
        for c in columns:
            s = "" if r.get(c) is None else str(r.get(c))
            if s[:1] in ("=", "+", "-", "@", "\t", "\r", "\n") or s.lstrip()[:1] in ("=", "+", "-", "@"):
                s = "'" + s
            cells.append(s)
        w.writerow(cells)
    return ("﻿" + buf.getvalue()).encode("utf-8")


def _safe(name: str, limit: int = 80) -> str:
    name = re.sub(r"[^\w.\-]+", "_", name or "datei", flags=re.UNICODE).strip("._")
    return (name or "datei")[:limit]


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _hash_parts(*parts) -> str:
    return _sha("|".join("" if p is None else str(p) for p in parts).encode("utf-8"))


class _Zip:
    def __init__(self):
        self.buf = io.BytesIO()
        self.z = zipfile.ZipFile(self.buf, "w", zipfile.ZIP_DEFLATED)
        self.files = []

    def add(self, path: str, data: bytes, note: str | None = None):
        self.z.writestr(path, data)
        entry = {"path": path, "sha256": _sha(data), "bytes": len(data)}
        if note:
            entry["note"] = note
        self.files.append(entry)

    def close(self) -> bytes:
        self.z.close()
        return self.buf.getvalue()


async def build_audit_package(db: AsyncSession, p, requested_by, tenant) -> tuple[bytes, dict]:
    """Erzeugt das Pruefpaket. Rueckgabe: (ZIP-Bytes, Manifest). Alle Abfragen sind auf p.tenant_id begrenzt
    (zusaetzlich zur Mandantentrennung per RLS)."""
    from models_contracts import RFQAction, RFQApproval, RFQOffer
    from models_mdc import MDCDocument, MDCDocumentVersion
    from models_negotiation import EmailMessage, NegotiationAction, NegotiationApproval
    from models_projects import ActionRejection, OfferReview, ProjectEvent, TenantModeChange
    from models_sourcing import NDA, OutreachAction, OutreachApproval, OutreachMessage
    from models_v2 import Case
    from routers.auth import User
    from routers.projects import _documents, _project_candidates, _project_rfqs
    from services.project_results import compute_result, offer_total
    from services.savings_evidence import offer_evidence, project_invoice_evidence

    tid = p.tenant_id
    z = _Zip()
    cands = await _project_candidates(db, p)
    cand_name = {c.id: c.company_name for c in cands}
    cand_ids = [c.id for c in cands if c.tenant_id == tid]
    rfqs = [r for r in await _project_rfqs(db, p) if r.tenant_id == tid]
    rfq_ids = [r.id for r in rfqs]
    case_ids = []
    for cid in (p.negotiations_json or {}).values():
        try:
            case_ids.append(uuid.UUID(str(cid)))
        except ValueError:
            pass
    cases = {c.id: c for c in (await db.execute(select(Case).where(Case.id.in_(case_ids), Case.tenant_id == tid))).scalars().all()} if case_ids else {}
    case_ids = list(cases)

    # Nutzer-IDs -> Name/E-Mail (fuer Akteure)
    async def people(ids) -> dict:
        uids = set()
        for i in ids:
            try:
                uids.add(uuid.UUID(str(i)))
            except (ValueError, TypeError):
                pass
        if not uids:
            return {}
        rows = (await db.execute(select(User.id, User.name, User.email).where(User.id.in_(uids)))).all()
        return {str(r.id): f"{r.name or ''} <{r.email}>".strip() for r in rows}

    # ---------------- Zeitstrahl ----------------
    events = (await db.execute(select(ProjectEvent).where(ProjectEvent.project_id == p.id, ProjectEvent.tenant_id == tid)
                               .order_by(ProjectEvent.created_at))).scalars().all()

    # ---------------- Nachrichten und Freigaben ----------------
    outreach = (await db.execute(select(OutreachAction).where(OutreachAction.supplier_candidate_id.in_(cand_ids),
                                                              OutreachAction.tenant_id == tid)
                                 .order_by(OutreachAction.created_at))).scalars().all() if cand_ids else []
    rfq_actions = (await db.execute(select(RFQAction).where(RFQAction.rfq_id.in_(rfq_ids), RFQAction.tenant_id == tid)
                                    .order_by(RFQAction.created_at))).scalars().all() if rfq_ids else []
    neg_actions = (await db.execute(select(NegotiationAction).where(NegotiationAction.case_id.in_(case_ids),
                                                                    NegotiationAction.tenant_id == tid)
                                    .order_by(NegotiationAction.created_at))).scalars().all() if case_ids else []
    by_kind = {"outreach": {a.id: a for a in outreach}, "rfq": {a.id: a for a in rfq_actions},
               "negotiation": {a.id: a for a in neg_actions}}
    approvals = []
    if outreach:
        approvals += [("outreach", a) for a in (await db.execute(select(OutreachApproval).where(
            OutreachApproval.action_id.in_(list(by_kind["outreach"]))))).scalars().all()]
    if rfq_actions:
        approvals += [("rfq", a) for a in (await db.execute(select(RFQApproval).where(
            RFQApproval.action_id.in_(list(by_kind["rfq"]))))).scalars().all()]
    if neg_actions:
        approvals += [("negotiation", a) for a in (await db.execute(select(NegotiationApproval).where(
            NegotiationApproval.action_id.in_(list(by_kind["negotiation"]))))).scalars().all()]

    action_ids = [str(i) for k in by_kind.values() for i in k]
    rejections = (await db.execute(select(ActionRejection).where(
        ActionRejection.tenant_id == tid,
        (ActionRejection.project_id == p.id) | (ActionRejection.action_id.in_(action_ids or ["-"])))
        .order_by(ActionRejection.created_at))).scalars().all()

    names = await people([e.actor for e in events] + [a.approved_by for _, a in approvals]
                         + [r.rejected_by for r in rejections] + [p.created_by, p.awarded_by, p.invoiced_by,
                                                                   p.mandate_confirmed_by])

    def who(x):
        return names.get(str(x), x)

    ev_rows = [{"zeitpunkt": _j(e.created_at), "art": e.kind, "titel": e.title, "detail": e.detail,
                "akteur": who(e.actor), "meilenstein": e.milestone, "fuer_kunden_sichtbar": e.customer_visible,
                "per_mail_gemeldet": _j(e.emailed_at)} for e in events]
    z.add("zeitstrahl.json", _dump(ev_rows))
    z.add("zeitstrahl.csv", _csv(ev_rows, list(ev_rows[0].keys()) if ev_rows else
                                 ["zeitpunkt", "art", "titel", "detail", "akteur", "meilenstein"]))

    def recompute(kind, a, appr) -> str:
        if kind in ("outreach", "rfq"):
            calc = _hash_parts(a.recipient_email, a.rendered_subject, a.rendered_body)
            return "ja" if calc == appr.payload_hash else "nein"
        case = cases.get(a.case_id)
        for version in {a.case_version_at_draft, getattr(case, "case_version", None)} - {None}:
            if _hash_parts(a.recipient_email, a.rendered_subject, a.rendered_body, a.proposed_price_net, version) == appr.payload_hash:
                return "ja"
        return "nicht nachrechenbar (Fallversion geaendert)"

    appr_rows = []
    for kind, ap in sorted(approvals, key=lambda x: x[1].approved_at or datetime.min):
        a = by_kind[kind].get(ap.action_id)
        if a is None:
            continue
        appr_rows.append({
            "zeitpunkt": _j(ap.approved_at), "bereich": kind, "aktion_id": str(a.id),
            "art": getattr(a, "kind", None) or _j(getattr(a, "action_type", None)),
            "empfaenger": a.recipient_email,
            "dienstleister": cand_name.get(getattr(a, "supplier_candidate_id", None)) if kind != "negotiation" else None,
            "betreff": a.rendered_subject, "freigegeben_von": who(ap.approved_by),
            "hash_bei_freigabe": ap.payload_hash, "hash_stimmt_mit_inhalt": recompute(kind, a, ap),
            "status_heute": _j(a.status), "widerrufen": _j(getattr(ap, "revoked_at", None))})
    z.add("freigaben.json", _dump(appr_rows))
    z.add("freigaben.csv", _csv(appr_rows, ["zeitpunkt", "bereich", "art", "dienstleister", "empfaenger", "betreff",
                                            "freigegeben_von", "hash_bei_freigabe", "hash_stimmt_mit_inhalt",
                                            "status_heute", "widerrufen", "aktion_id"]))
    z.add("ablehnungen.json", _dump([{**_row(r, ["created_at", "kind", "action_id", "recipient_email", "subject",
                                                 "reason", "payload_hash"]), "abgelehnt_von": who(r.rejected_by)}
                                     for r in rejections]))

    msgs = []
    for kind, items in (("outreach", outreach), ("rfq", rfq_actions), ("negotiation", neg_actions)):
        for a in items:
            msgs.append({"bereich": kind, "id": str(a.id), "erstellt": _j(a.created_at), "status": _j(a.status),
                         "art": getattr(a, "kind", None) or _j(getattr(a, "action_type", None)),
                         "dienstleister": cand_name.get(getattr(a, "supplier_candidate_id", None)),
                         "empfaenger": a.recipient_email, "betreff": a.rendered_subject, "text": a.rendered_body,
                         "preisvorschlag_netto": _j(getattr(a, "proposed_price_net", None)),
                         "hash": a.payload_hash, "erstellt_von": who(getattr(a, "created_by", None))})
    z.add("nachrichten.json", _dump(msgs))

    # ---------------- Mails ----------------
    mails = []
    if cand_ids:
        mails += [("anfrage", m) for m in (await db.execute(select(OutreachMessage).where(
            OutreachMessage.supplier_candidate_id.in_(cand_ids), OutreachMessage.tenant_id == tid)
            .order_by(OutreachMessage.occurred_at))).scalars().all()]
    if case_ids:
        mails += [("verhandlung", m) for m in (await db.execute(select(EmailMessage).where(
            EmailMessage.case_id.in_(case_ids), EmailMessage.tenant_id == tid)
            .order_by(EmailMessage.occurred_at))).scalars().all()]
    for i, (area, m) in enumerate(sorted(mails, key=lambda x: x[1].occurred_at or datetime.min), start=1):
        direction = "eingang" if _j(m.direction) == "inbound" else "ausgang"
        stamp = (m.occurred_at or datetime.min).strftime("%Y%m%d-%H%M%S")
        base = f"mails/{i:03d}_{stamp}_{direction}_{area}_{_safe(m.subject or '', 40)}"
        if m.raw_source:
            z.add(base + ".eml", m.raw_source.encode("utf-8", "surrogatepass"), note="Original wie empfangen")
        else:
            text = (f"Message-ID: {m.message_id}\nIn-Reply-To: {m.in_reply_to or ''}\nVon: {m.from_addr}\nAn: {m.to_addr}\n"
                    f"Zeit (UTC): {_j(m.occurred_at)}\nBetreff: {m.subject or ''}\n\n{m.body_text or ''}")
            z.add(base + ".txt", text.encode("utf-8", "surrogatepass"),
                  note="Kopf und Text wie gespeichert (ausgehend: Originalquelltext wird nicht gespeichert)")

    # ---------------- Dokumente (alle Versionen) ----------------
    docs = await _documents(db, p)
    for d in docs:
        doc = (await db.execute(select(MDCDocument).where(MDCDocument.id == uuid.UUID(d["id"]),
                                                          MDCDocument.tenant_id == tid))).scalar_one_or_none()
        if doc is None:
            continue
        versions = (await db.execute(select(MDCDocumentVersion).where(MDCDocumentVersion.document_id == doc.id,
                                                                      MDCDocumentVersion.tenant_id == tid)
                                     .order_by(MDCDocumentVersion.version_number))).scalars().all()
        for v in versions:
            path = f"dokumente/{_safe(d['label'], 50)}_{str(doc.id)[:8]}/v{v.version_number}_{_safe(v.file_name)}"
            data = None
            if doc.rights_revoked_at:
                note = "nicht beigefuegt: Nutzungsrecht widerrufen"
            elif v.file_path and os.path.isfile(v.file_path):
                with open(v.file_path, "rb") as f:
                    data = f.read()
                ok = _sha(data) == v.file_hash
                note = "Hash bei Ablage geprueft: " + ("stimmt" if ok else "ABWEICHUNG")
            else:
                note = "nicht beigefuegt: Datei nicht vorhanden"
            if data is not None:
                z.add(path, data, note=note)
            else:
                z.add(path + ".fehlt.txt", f"{note}\nDatei: {v.file_name}\nSHA-256 bei Ablage: {v.file_hash}\n".encode(),
                      note=note)

    # ---------------- Angebote, Pruefberichte, NDAs ----------------
    offers = (await db.execute(select(RFQOffer).where(RFQOffer.rfq_id.in_(rfq_ids), RFQOffer.tenant_id == tid)
                               .order_by(RFQOffer.received_at))).scalars().all() if rfq_ids else []
    z.add("angebote.json", _dump([{
        **_row(o, ["id", "version", "status", "received_at", "unit_price", "quantity", "freight_cost", "other_costs",
                   "currency", "delivery_date", "payment_terms", "offer_validity_until", "scope_note", "spec_confirmed",
                   "comparability_flag", "comparability_note", "superseded_by_id"]),
        "dienstleister": cand_name.get(o.supplier_candidate_id), "gesamt_netto": _j(offer_total(o, p.quantity)),
        "beauftragt": o.id == p.awarded_offer_id, "nachweis": offer_evidence(o),
        "erkannte_werte": o.raw_extracted_json} for o in offers]))
    offer_ids = [o.id for o in offers]
    reviews = (await db.execute(select(OfferReview).where(OfferReview.offer_id.in_(offer_ids), OfferReview.tenant_id == tid)
                                .order_by(OfferReview.created_at))).scalars().all() if offer_ids else []
    z.add("pruefberichte.json", _dump([_row(r, ["created_at", "offer_id", "status", "rules_version", "findings_json",
                                                "created_by"]) for r in reviews]))
    ndas = (await db.execute(select(NDA).where(NDA.supplier_candidate_id.in_(cand_ids), NDA.tenant_id == tid))).scalars().all() if cand_ids else []
    z.add("ndas.json", _dump([{**_row(n, ["id", "status", "party_a_name", "party_b_name", "signatory_name", "draft_hash", "sent_at", "sent_payload_hash", "returned_at", "returned_hash", "redline_detected"]),
                               "text": n.draft_text} for n in ndas]))

    # ---------------- Vorhaben, Ergebnis, Betrieb ----------------
    z.add("vorhaben.json", _dump({
        **_row(p, ["id", "title", "entry_path", "status", "service_type", "description", "must_criteria_json",
                   "conditions_text", "budget_target", "budget_ceiling", "currency", "needed_by", "quantity", "unit",
                   "created_at", "mandate_confirmed_at", "awarded_at", "decision_note", "invoiced_amount",
                   "invoiced_at", "force_test"]),
        "angelegt_von": who(p.created_by), "mandat_bestaetigt_von": who(p.mandate_confirmed_by),
        "beauftragt_von": who(p.awarded_by), "abgerechnet_von": who(p.invoiced_by),
        "nachweis_abrechnung": project_invoice_evidence(p),
        "dienstleister": [{"name": c.company_name, "status": _j(c.status), "quelle": c.source_url} for c in cands]}))
    result = await compute_result(db, p, tenant)
    z.add("ergebnis.json", _dump(result))
    changes = (await db.execute(select(TenantModeChange).where(TenantModeChange.tenant_id == tid)
                                .order_by(desc(TenantModeChange.created_at)))).scalars().all()
    z.add("betrieb.json", _dump({
        "mandant_produktiv": bool(getattr(tenant, "live_mode", False)), "vorhaben_auf_test": bool(p.force_test),
        "umschaltungen": [_row(c, ["created_at", "scope", "project_id", "live", "previous_live", "reason",
                                   "changed_by_email"]) for c in changes
                          if c.scope == "tenant" or c.project_id == p.id]}))

    created = datetime.utcnow()
    readme = (
        f"Pruefpaket NegotiateX ({FORMAT_VERSION})\n"
        f"Vorhaben: {p.title}\nVorhaben-ID: {p.id}\nUnternehmen: {getattr(tenant, 'company_name', '')}\n"
        f"Erzeugt (UTC): {created.isoformat(timespec='seconds')}\nErzeugt von: {who(requested_by)}\n\n"
        "Inhalt: siehe Kopf von manifest.json. Alle Zeitangaben in UTC.\n\n"
        "Integritaet pruefen:\n"
        "  1. Fuer jede Datei den SHA-256 bilden und mit manifest.json vergleichen\n"
        "     (z. B. 'sha256sum datei' bzw. 'Get-FileHash datei -Algorithm SHA256').\n"
        "  2. Den SHA-256 von manifest.json mit dem Wert im Zeitstrahl des Vorhabens vergleichen\n"
        "     (Ereignis 'Pruefpaket erstellt'); der Zeitstrahl ist fuer die Anwendung nicht aenderbar.\n"
        "  3. freigaben.csv: 'hash_stimmt_mit_inhalt = ja' heisst, der gespeicherte Text ist genau der freigegebene.\n"
        "     Mails an Dienstleister gehen nur nach Freigabe hinaus; einzige Ausnahme ist die automatische\n"
        "     Eingangsbestaetigung fuer per E-Mail eingegangene Angebote (fester Standardtext).\n"
    )
    z.add("README.txt", readme.encode("utf-8"))
    manifest = {"format": FORMAT_VERSION, "project_id": str(p.id), "tenant_id": str(tid), "created_utc": created.isoformat(),
                "created_by": who(requested_by), "files": z.files,
                "counts": {"ereignisse": len(events), "freigaben": len(appr_rows), "ablehnungen": len(rejections),
                           "mails": len(mails), "dokumente": len(docs), "angebote": len(offers),
                           "pruefberichte": len(reviews)}}
    mbytes = _dump(manifest)
    z.z.writestr("manifest.json", mbytes)
    return z.close(), {**manifest, "manifest_sha256": _sha(mbytes)}
