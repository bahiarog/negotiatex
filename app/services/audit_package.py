"""
NX-032: Pruefpaket je Vorhaben fuer Wirtschaftspruefer und interne Revision.

Ein ZIP mit allem, was zum Vorhaben gehoert -- nur Daten des Mandanten, dem das Vorhaben gehoert:

  README.txt                 Inhalt, Erzeugung, Pruefanleitung, was NICHT enthalten ist
  manifest.json              jede Datei mit SHA-256 und Groesse, Paket-Metadaten
  vorhaben.json              Stammdaten, Mandat, Zuschlag, Abrechnung mit Nachweis, Dienstleister
  zeitstrahl.csv / .json     Ereignisse chronologisch
  freigaben.csv / .json      jede Freigabe (Anfrage, Angebotsanfrage, Verhandlung, Vertrag, NDA): wer, wann,
                             Hash bei Freigabe und Ergebnis der Nachrechnung mit derselben Formel wie beim Freigeben
  ablehnungen.json           verworfene/abgelehnte Entwuerfe mit Akteur, Grund und Inhalts-Hash
  nachrichten.json           Entwuerfe und versandte Nachrichten an Dienstleister
  mails/                     ein- und ausgehende Mails; Eingaenge im Original (.eml), sonst Kopf + Text (.txt)
  dokumente/                 alle Versionen aller Belege; dokumente.json mit Hash-Pruefung, Aufbewahrung, Widerruf
  angebote.json, pruefberichte.json, ndas.json, vertraege.json, verhandlung.json (Ausnahmen, Statuswechsel),
  ergebnis.json, betrieb.json

Erzeugt wird in eine temporaere Datei; Dateien lesen und komprimieren laeuft in einem Thread (der Server bleibt
ansprechbar). Pro Worker wird immer nur ein Paket gleichzeitig erzeugt. Der Abruf steht mit Manifest-Hash im
(unveraenderlichen) Zeitstrahl.
"""
import asyncio
import csv
import hashlib
import io
import json
import os
import re
import tempfile
import uuid
import zipfile
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

FORMAT_VERSION = "nx-audit-2"
MAX_FILE_BYTES_TOTAL = 300 * 1024 * 1024   # Dokumente im Paket insgesamt; darueber Verweis statt Datei
_LOCK = asyncio.Semaphore(1)
_NUMBER = re.compile(r"^-?\d+([.,]\d+)?$")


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


def _cell(v) -> str:
    s = "" if v is None else str(v)
    if _NUMBER.match(s):
        return s
    if s[:1] in ("=", "+", "-", "@", "\t", "\r", "\n") or s.lstrip()[:1] in ("=", "+", "-", "@"):
        return "'" + s
    return s


def _csv(rows: list[dict], columns: list[str]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    w.writerow(columns)
    for r in rows:
        w.writerow([_cell(r.get(c)) for c in columns])
    return ("﻿" + buf.getvalue()).encode("utf-8")


def _safe(name: str, limit: int = 80) -> str:
    name = re.sub(r"[^\w.\-]+", "_", name or "datei", flags=re.UNICODE).strip("._")
    return (name or "datei")[:limit]


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _file_sha(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class _Zip:
    """ZIP in einer temporaeren Datei. Kleine Eintraege (JSON/CSV) sofort, Dateien gesammelt im Thread."""

    def __init__(self):
        fd, self.path = tempfile.mkstemp(prefix="nx-pruefpaket-", suffix=".zip")
        os.close(fd)
        self.z = zipfile.ZipFile(self.path, "w", zipfile.ZIP_DEFLATED)
        self.files = []
        self.pending = []   # (zip_path, file_path, expected_sha)

    def add(self, path: str, data: bytes, note: str | None = None):
        self.z.writestr(path, data)
        entry = {"path": path, "sha256": _sha(data), "bytes": len(data)}
        if note:
            entry["note"] = note
        self.files.append(entry)

    def add_file_later(self, path: str, file_path: str, expected_sha: str):
        self.pending.append((path, file_path, expected_sha))

    def write_pending(self) -> list[dict]:
        """Im Thread: Dateien hashen und ins ZIP schreiben. Liefert die Hash-Pruefung je Datei."""
        checks = []
        for path, file_path, expected in self.pending:
            actual = _file_sha(file_path)
            self.z.write(file_path, path)
            note = "Hash bei Ablage geprueft: " + ("stimmt" if actual == expected else "ABWEICHUNG")
            self.files.append({"path": path, "sha256": actual, "bytes": os.path.getsize(file_path), "note": note})
            checks.append({"path": path, "hash_bei_ablage": expected, "hash_heute": actual, "stimmt": actual == expected})
        return checks

    def close(self):
        self.z.close()

    def discard(self):
        try:
            self.z.close()
        except Exception:
            pass
        try:
            os.remove(self.path)
        except OSError:
            pass


async def build_audit_package(db: AsyncSession, p, requested_by, tenant, full: bool = True) -> tuple[str, dict]:
    """Erzeugt das Pruefpaket als temporaere ZIP-Datei. Rueckgabe: (Pfad, Manifest); der Aufrufer loescht die Datei.
    full=False (Kundin ohne Arbeitsbereich/Admin): ohne interne Ereignisse, ohne unversandte Entwuerfe und ohne
    E-Mail-Adressen aus dem Betriebsprotokoll. Mails, NDA-/Vertragstexte und Ablehnungen bleiben enthalten
    (mandantenintern; Umfang siehe README im Paket)."""
    async with _LOCK:
        z = _Zip()
        try:
            manifest = await _build(db, p, requested_by, tenant, full, z)
            return z.path, manifest
        except BaseException:
            z.discard()
            raise


async def _build(db, p, requested_by, tenant, full, z: _Zip) -> dict:
    from models_contracts import Contract, ContractAction, ContractApproval, ContractEvent, RFQAction, RFQApproval, RFQOffer
    from models_mdc import MDCAuditEvent, MDCDocument, MDCDocumentVersion
    from models_negotiation import EmailMessage, NegotiationAction, NegotiationApproval, NegotiationException
    from models_projects import ActionRejection, OfferReview, ProjectEvent, TenantModeChange
    from models_sourcing import NDA, NDAEvent, OutreachAction, OutreachApproval, OutreachMessage
    from models_v2 import Case, CaseEvent
    from routers.auth import User
    from routers.negotiation import _compute_payload_hash
    from routers.projects import _documents, _project_candidates, _project_rfqs
    from routers.rfq_contracts import _compute_hash as rfq_hash
    from routers.sourcing import _compute_hash as outreach_hash
    from services.project_results import compute_result, offer_total
    from services.savings_evidence import offer_evidence, project_invoice_evidence

    tid = p.tenant_id
    cands = [c for c in await _project_candidates(db, p) if c.tenant_id == tid]
    cand_name = {c.id: c.company_name for c in cands}
    cand_ids = [c.id for c in cands]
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
    contracts = (await db.execute(select(Contract).where(Contract.tenant_id == tid,
                                                         Contract.sourcing_request_id == p.sourcing_request_id)
                                  .order_by(Contract.created_at))).scalars().all() if p.sourcing_request_id else []
    contract_by_id = {c.id: c for c in contracts}

    async def q(stmt):
        return (await db.execute(stmt)).scalars().all()

    events = await q(select(ProjectEvent).where(ProjectEvent.project_id == p.id, ProjectEvent.tenant_id == tid)
                     .order_by(ProjectEvent.created_at))
    if not full:
        events = [e for e in events if e.customer_visible]

    outreach = await q(select(OutreachAction).where(OutreachAction.supplier_candidate_id.in_(cand_ids), OutreachAction.tenant_id == tid)
                       .order_by(OutreachAction.created_at)) if cand_ids else []
    rfq_actions = await q(select(RFQAction).where(RFQAction.rfq_id.in_(rfq_ids), RFQAction.tenant_id == tid)
                          .order_by(RFQAction.created_at)) if rfq_ids else []
    neg_actions = await q(select(NegotiationAction).where(NegotiationAction.case_id.in_(case_ids), NegotiationAction.tenant_id == tid)
                          .order_by(NegotiationAction.created_at)) if case_ids else []
    con_actions = await q(select(ContractAction).where(ContractAction.contract_id.in_(list(contract_by_id)),
                                                       ContractAction.tenant_id == tid)
                          .order_by(ContractAction.created_at)) if contracts else []
    by_kind = {"outreach": {a.id: a for a in outreach}, "rfq": {a.id: a for a in rfq_actions},
               "negotiation": {a.id: a for a in neg_actions}, "contract": {a.id: a for a in con_actions}}
    approvals = []
    for kind, model in (("outreach", OutreachApproval), ("rfq", RFQApproval), ("negotiation", NegotiationApproval),
                        ("contract", ContractApproval)):
        if by_kind[kind]:
            approvals += [(kind, a) for a in await q(select(model).where(model.action_id.in_(list(by_kind[kind]))))]

    action_ids = [str(i) for k in by_kind.values() for i in k]
    rejections = await q(select(ActionRejection).where(
        ActionRejection.tenant_id == tid,
        (ActionRejection.project_id == p.id) | (ActionRejection.action_id.in_(action_ids or ["-"])))
        .order_by(ActionRejection.created_at))
    ndas = await q(select(NDA).where(NDA.supplier_candidate_id.in_(cand_ids), NDA.tenant_id == tid)) if cand_ids else []
    nda_events = await q(select(NDAEvent).where(NDAEvent.nda_id.in_([n.id for n in ndas]), NDAEvent.tenant_id == tid)
                         .order_by(NDAEvent.created_at)) if ndas else []
    con_events = await q(select(ContractEvent).where(ContractEvent.contract_id.in_(list(contract_by_id)),
                                                     ContractEvent.tenant_id == tid)
                         .order_by(ContractEvent.created_at)) if contracts else []
    exceptions = await q(select(NegotiationException).where(NegotiationException.case_id.in_(case_ids),
                                                            NegotiationException.tenant_id == tid)) if case_ids else []
    case_events = await q(select(CaseEvent).where(CaseEvent.case_id.in_(case_ids), CaseEvent.tenant_id == tid)
                          .order_by(CaseEvent.created_at)) if case_ids else []

    actor_ids = ([e.actor for e in events] + [a.approved_by for _, a in approvals] + [r.rejected_by for r in rejections]
                 + [e.actor for e in nda_events] + [e.actor for e in con_events] + [e.actor for e in case_events]
                 + [n.approved_by for n in ndas] + [n.verified_by for n in ndas] + [n.created_by for n in ndas]
                 + [x.resolved_by for x in exceptions] + [c.human_confirmed_signed_by for c in contracts]
                 + [p.created_by, p.awarded_by, p.invoiced_by, p.mandate_confirmed_by])
    uids = set()
    for i in actor_ids:
        try:
            uids.add(uuid.UUID(str(i)))
        except (ValueError, TypeError):
            pass
    names = {}
    if uids:
        for r in (await db.execute(select(User.id, User.name, User.email).where(User.id.in_(uids)))).all():
            names[str(r.id)] = f"{r.name or ''} <{r.email}>".strip()

    def who(x):
        return names.get(str(x), x)

    # ---------------- Zeitstrahl ----------------
    ev_rows = [{"zeitpunkt": _j(e.created_at), "art": e.kind, "titel": e.title, "detail": e.detail,
                "akteur": who(e.actor), "meilenstein": e.milestone, "fuer_kunden_sichtbar": e.customer_visible,
                "per_mail_gemeldet": _j(e.emailed_at)} for e in events]
    ev_cols = ["zeitpunkt", "art", "titel", "detail", "akteur", "meilenstein", "fuer_kunden_sichtbar", "per_mail_gemeldet"]
    z.add("zeitstrahl.json", _dump(ev_rows))
    z.add("zeitstrahl.csv", _csv(ev_rows, ev_cols))

    # ---------------- Freigaben (Nachrechnung mit den Original-Hashfunktionen) ----------------
    def recompute(kind, a, appr) -> str:
        if kind == "outreach":
            return "ja" if outreach_hash(a.recipient_email, a.rendered_subject, a.rendered_body) == appr.payload_hash else "nein"
        if kind == "rfq":
            return "ja" if rfq_hash(a.recipient_email, a.rendered_subject, a.rendered_body) == appr.payload_hash else "nein"
        if kind == "contract":
            c = contract_by_id.get(a.contract_id)
            body = c.body_text if (a.kind == "send_draft" and c is not None) else a.rendered_body
            if a.kind == "send_draft" and c is not None and c.version != a.contract_version_at_action:
                return "nicht nachrechenbar (Vertrag inzwischen neue Version)"
            return "ja" if rfq_hash(a.recipient_email, a.rendered_subject, body, a.proposed_clause_text) == appr.payload_hash else "nein"
        case = cases.get(a.case_id)
        for version in {a.case_version_at_draft, getattr(case, "case_version", None)} - {None}:
            if _compute_payload_hash(a.recipient_email, a.rendered_subject, a.rendered_body, a.proposed_price_net, version) == appr.payload_hash:
                return "ja"
        return "nicht nachrechenbar (Fallversion seit Freigabe geaendert)"

    appr_rows = []
    for kind, ap in approvals:
        a = by_kind[kind].get(ap.action_id)
        if a is None:
            continue
        cand_id = getattr(a, "supplier_candidate_id", None)
        if kind == "contract":
            cand_id = getattr(contract_by_id.get(a.contract_id), "supplier_candidate_id", None)
        appr_rows.append({
            "zeitpunkt": _j(ap.approved_at), "bereich": kind, "aktion_id": str(a.id),
            "art": getattr(a, "kind", None) or _j(getattr(a, "action_type", None)),
            "empfaenger": a.recipient_email, "dienstleister": cand_name.get(cand_id),
            "betreff": a.rendered_subject, "freigegeben_von": who(ap.approved_by),
            "hash_bei_freigabe": ap.payload_hash, "hash_stimmt_mit_inhalt": recompute(kind, a, ap),
            "status_heute": _j(a.status), "widerrufen": _j(getattr(ap, "revoked_at", None))})
    for n in ndas:   # NDA: Versand ist an den Hash des Entwurfs gebunden; Akteur aus dem NDA-Protokoll
        for e in nda_events:
            if e.nda_id == n.id and e.to_status in ("sent", "verified", "approved"):
                stimmt = None
                if e.to_status == "sent" and n.sent_payload_hash:
                    stimmt = "ja" if outreach_hash(n.draft_text) == n.sent_payload_hash else "nein"
                appr_rows.append({
                    "zeitpunkt": _j(e.created_at), "bereich": "nda", "aktion_id": str(n.id),
                    "art": {"sent": "Versand freigegeben", "verified": "Ruecklauf geprueft",
                            "approved": "NDA freigegeben"}[e.to_status],
                    "empfaenger": None, "dienstleister": cand_name.get(n.supplier_candidate_id) or n.party_b_name,
                    "betreff": None, "freigegeben_von": who(e.actor),
                    "hash_bei_freigabe": n.sent_payload_hash if e.to_status == "sent" else None,
                    "hash_stimmt_mit_inhalt": stimmt, "status_heute": _j(n.status), "widerrufen": None})
    appr_rows.sort(key=lambda r: r["zeitpunkt"] or "")
    z.add("freigaben.json", _dump(appr_rows))
    z.add("freigaben.csv", _csv(appr_rows, ["zeitpunkt", "bereich", "art", "dienstleister", "empfaenger", "betreff",
                                            "freigegeben_von", "hash_bei_freigabe", "hash_stimmt_mit_inhalt",
                                            "status_heute", "widerrufen", "aktion_id"]))
    z.add("ablehnungen.json", _dump([{**_row(r, ["created_at", "kind", "action_id", "recipient_email", "subject",
                                                 "reason", "payload_hash"]), "abgelehnt_von": who(r.rejected_by)}
                                     for r in rejections]))

    msgs = []
    for kind, items in (("outreach", outreach), ("rfq", rfq_actions), ("negotiation", neg_actions), ("contract", con_actions)):
        for a in items:
            if not full and _j(a.status) != "sent":
                continue
            cand_id = getattr(a, "supplier_candidate_id", None)
            if kind == "contract":
                cand_id = getattr(contract_by_id.get(a.contract_id), "supplier_candidate_id", None)
            msgs.append({"bereich": kind, "id": str(a.id), "erstellt": _j(a.created_at), "status": _j(a.status),
                         "art": getattr(a, "kind", None) or _j(getattr(a, "action_type", None)),
                         "dienstleister": cand_name.get(cand_id), "empfaenger": a.recipient_email,
                         "betreff": a.rendered_subject, "text": a.rendered_body,
                         "preisvorschlag_netto": _j(getattr(a, "proposed_price_net", None)),
                         "hash": a.payload_hash, "erstellt_von": who(getattr(a, "created_by", None))})
    z.add("nachrichten.json", _dump(msgs))

    # ---------------- Mails ----------------
    mails = []
    if cand_ids:
        mails += [("anfrage", m) for m in await q(select(OutreachMessage).where(
            OutreachMessage.supplier_candidate_id.in_(cand_ids), OutreachMessage.tenant_id == tid))]
    if case_ids:
        mails += [("verhandlung", m) for m in await q(select(EmailMessage).where(
            EmailMessage.case_id.in_(case_ids), EmailMessage.tenant_id == tid))]
    for i, (area, m) in enumerate(sorted(mails, key=lambda x: x[1].occurred_at or datetime.min), start=1):
        inbound = _j(m.direction) == "inbound"
        stamp = (m.occurred_at or datetime.min).strftime("%Y%m%d-%H%M%S")
        base = f"mails/{i:03d}_{stamp}_{'eingang' if inbound else 'ausgang'}_{area}_{_safe(m.subject or '', 40)}"
        if m.raw_source:
            z.add(base + ".eml", m.raw_source.encode("utf-8", "surrogatepass"), note="Original wie empfangen")
        else:
            text = (f"Message-ID: {m.message_id}\nIn-Reply-To: {m.in_reply_to or ''}\nVon: {m.from_addr}\nAn: {m.to_addr}\n"
                    f"Zeit (UTC): {_j(m.occurred_at)}\nBetreff: {m.subject or ''}\n\n{m.body_text or ''}")
            z.add(base + ".txt", text.encode("utf-8", "surrogatepass"),
                  note=("Eingang ohne gespeicherten Originalquelltext: Kopf und Text wie gespeichert" if inbound else
                        "Ausgang: Kopf und Text wie versendet (Originalquelltext wird fuer ausgehende Mails nicht gespeichert)"))

    # ---------------- Dokumente (alle Versionen) ----------------
    docs = await _documents(db, p)
    doc_index, total = [], 0
    for d in docs:
        doc = (await db.execute(select(MDCDocument).where(MDCDocument.id == uuid.UUID(d["id"]),
                                                          MDCDocument.tenant_id == tid))).scalar_one_or_none()
        if doc is None:
            continue
        versions = await q(select(MDCDocumentVersion).where(MDCDocumentVersion.document_id == doc.id,
                                                            MDCDocumentVersion.tenant_id == tid)
                           .order_by(MDCDocumentVersion.version_number))
        audit = await q(select(MDCAuditEvent).where(MDCAuditEvent.tenant_id == tid, MDCAuditEvent.object_id == str(doc.id))
                        .order_by(MDCAuditEvent.created_at))
        entry = {"bezeichnung": d["label"], "dokument_id": str(doc.id), "typ": _j(doc.document_type),
                 "aufbewahrungspflicht": bool(doc.legal_hold), "aufbewahrung_grund": doc.legal_hold_reason,
                 "recht_widerrufen": _j(doc.rights_revoked_at), "widerruf_durch": who(doc.rights_revoked_by),
                 "widerruf_grund": doc.rights_revoked_reason, "versionen": [],
                 "protokoll": [{**_row(a, ["created_at", "action", "details_json"]), "akteur": who(a.actor)} for a in audit]}
        for v in versions:
            path = f"dokumente/{_safe(d['label'], 50)}_{str(doc.id)[:8]}/v{v.version_number}_{_safe(v.file_name)}"
            ver = {"version": v.version_number, "datei": v.file_name, "sha256_bei_ablage": v.file_hash,
                   "abgelegt": _j(v.created_at), "quelle": v.source, "im_paket": None}
            if doc.rights_revoked_at:
                ver["im_paket"] = "nein: Nutzungsrecht widerrufen"
            elif not (v.file_path and os.path.isfile(v.file_path)):
                ver["im_paket"] = "nein: Datei nicht vorhanden"
            elif total + os.path.getsize(v.file_path) > MAX_FILE_BYTES_TOTAL:
                ver["im_paket"] = "nein: Paketgrenze erreicht, Datei im Data Center abrufbar"
            else:
                total += os.path.getsize(v.file_path)
                z.add_file_later(path, v.file_path, v.file_hash)
                ver["im_paket"] = path
            if not str(ver["im_paket"]).startswith("dokumente/"):
                z.add(path + ".fehlt.txt", f"{ver['im_paket']}\nDatei: {v.file_name}\nSHA-256 bei Ablage: {v.file_hash}\n".encode(),
                      note=ver["im_paket"])
            entry["versionen"].append(ver)
        doc_index.append(entry)
    # Dateien lesen, hashen, komprimieren -- nicht im Event-Loop. shield: bricht die Anfrage ab, laeuft der Thread
    # trotzdem zu Ende, bevor die Datei verworfen wird (kein Schreiben in eine geschlossene ZIP-Datei).
    job = asyncio.ensure_future(asyncio.to_thread(z.write_pending))
    try:
        checks = await asyncio.shield(job)
    except asyncio.CancelledError:
        await asyncio.wait([job])
        raise
    by_path = {c["path"]: c for c in checks}
    for e in doc_index:
        for v in e["versionen"]:
            c = by_path.get(v["im_paket"])
            if c:
                v["sha256_heute"], v["hash_stimmt"] = c["hash_heute"], c["stimmt"]
    z.add("dokumente/dokumente.json", _dump(doc_index))

    # ---------------- Angebote, Pruefberichte, NDAs, Vertraege, Verhandlung ----------------
    offers = await q(select(RFQOffer).where(RFQOffer.rfq_id.in_(rfq_ids), RFQOffer.tenant_id == tid)
                     .order_by(RFQOffer.received_at)) if rfq_ids else []
    z.add("angebote.json", _dump([{
        **_row(o, ["id", "version", "status", "received_at", "unit_price", "quantity", "freight_cost", "other_costs",
                   "currency", "delivery_date", "payment_terms", "offer_validity_until", "scope_note", "spec_confirmed",
                   "comparability_flag", "comparability_note", "superseded_by_id"]),
        "dienstleister": cand_name.get(o.supplier_candidate_id), "gesamt_netto": _j(offer_total(o, p.quantity)),
        "beauftragt": o.id == p.awarded_offer_id, "nachweis": offer_evidence(o),
        "erkannte_werte": o.raw_extracted_json} for o in offers]))
    offer_ids = [o.id for o in offers]
    reviews = await q(select(OfferReview).where(OfferReview.offer_id.in_(offer_ids), OfferReview.tenant_id == tid)
                      .order_by(OfferReview.created_at)) if offer_ids else []
    z.add("pruefberichte.json", _dump([_row(r, ["created_at", "offer_id", "status", "rules_version", "findings_json",
                                                "created_by"]) for r in reviews]))
    z.add("ndas.json", _dump([{
        **_row(n, ["id", "status", "party_a_name", "party_b_name", "signatory_name", "signatory_authorized_confirmed",
                   "draft_hash", "created_at", "sent_at", "sent_payload_hash", "returned_at", "returned_hash",
                   "redline_detected", "verified", "verified_at", "verification_checklist_json", "approved_at"]),
        "erstellt_von": who(n.created_by), "geprueft_von": who(n.verified_by), "freigegeben_von": who(n.approved_by),
        "entwurf": n.draft_text, "ruecklauf": n.returned_text,
        "protokoll": [{**_row(e, ["created_at", "from_status", "to_status", "reason"]), "akteur": who(e.actor)}
                      for e in nda_events if e.nda_id == n.id]} for n in ndas]))
    z.add("vertraege.json", _dump([{
        **_row(c, ["id", "lineage_id", "version", "superseded_by_version", "status", "payload_hash", "mandate_price_cap",
                   "mandate_payment_terms_days_max", "mandate_delivery_date_latest", "legal_review_required",
                   "commercial_review_required", "redline_detected", "redline_clause_categories", "open_points_json",
                   "human_confirmed_signed", "human_confirmed_signed_at", "created_at"]),
        "dienstleister": cand_name.get(c.supplier_candidate_id), "unterzeichnung_bestaetigt_von": who(c.human_confirmed_signed_by),
        "text": c.body_text, "ruecklauf": c.returned_text,
        "protokoll": [{**_row(e, ["created_at", "from_status", "to_status", "reason"]), "akteur": who(e.actor)}
                      for e in con_events if e.contract_id == c.id]} for c in contracts]))
    z.add("verhandlung.json", _dump({
        "ausnahmen": [{**_row(x, ["detected_at", "case_id", "exception_type", "detail_text", "resolved", "resolution_note"]),
                       "entschieden_von": who(x.resolved_by)} for x in exceptions],
        "statuswechsel": [{**_row(e, ["created_at", "case_id", "from_status", "to_status", "reason"]), "akteur": who(e.actor)}
                          for e in case_events]}))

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
    z.add("ergebnis.json", _dump(await compute_result(db, p, tenant)))
    from models_projects import SupplierMasterEvent
    from models_v2 import SupplierV2
    from services.supplier_master import supplier_dict
    master = []
    for c in cands:
        if c.existing_supplier_id and (c.id in {o.supplier_candidate_id for o in offers if o.id == p.awarded_offer_id}):
            s = (await db.execute(select(SupplierV2).where(SupplierV2.id == c.existing_supplier_id,
                                                           SupplierV2.tenant_id == tid))).scalar_one_or_none()
            if s is None:
                continue
            ev = await q(select(SupplierMasterEvent).where(
                SupplierMasterEvent.supplier_id == s.id, SupplierMasterEvent.tenant_id == tid,
                (SupplierMasterEvent.project_id == p.id) | (SupplierMasterEvent.project_id.is_(None)))
                .order_by(SupplierMasterEvent.created_at))
            extra = set()
            for x in [e.actor for e in ev] + [s.bank_data_entered_by, s.bank_data_verified_by]:
                if x and str(x) not in names:
                    try:
                        extra.add(uuid.UUID(str(x)))
                    except ValueError:
                        pass
            if extra:
                for r in (await db.execute(select(User.id, User.name, User.email).where(User.id.in_(extra)))).all():
                    names[str(r.id)] = f"{r.name or ''} <{r.email}>".strip()
            master.append({**supplier_dict(s), "bank_data_entered_by": who(s.bank_data_entered_by),
                           "bank_data_verified_by": who(s.bank_data_verified_by),
                           "protokoll": [{**_row(e, ["created_at", "action", "field", "old_value", "new_value", "note",
                                                     "project_id"]), "akteur": who(e.actor)} for e in ev]})
    z.add("lieferantenstamm.json", _dump(master))
    changes = await q(select(TenantModeChange).where(TenantModeChange.tenant_id == tid).order_by(desc(TenantModeChange.created_at)))
    z.add("betrieb.json", _dump({
        "mandant_produktiv": bool(getattr(tenant, "live_mode", False)), "vorhaben_auf_test": bool(p.force_test),
        "umschaltungen": [_row(c, ["created_at", "scope", "project_id", "live", "previous_live", "reason"]
                               + (["changed_by_email"] if full else []))
                          for c in changes if c.scope == "tenant" or c.project_id == p.id]}))

    created = datetime.utcnow()
    readme = (
        f"Pruefpaket NegotiateX ({FORMAT_VERSION})\n"
        f"Vorhaben: {p.title}\nVorhaben-ID: {p.id}\nUnternehmen: {getattr(tenant, 'company_name', '')}\n"
        f"Erzeugt (UTC): {created.isoformat(timespec='seconds')}\nErzeugt von: {who(requested_by)}\n"
        f"Umfang: {'vollstaendig (Arbeitsbereich/Administration)' if full else 'Kundensicht (ohne interne Ereignisse und unversandte Entwuerfe)'}\n\n"
        "Integritaet pruefen:\n"
        "  1. Fuer jede Datei den SHA-256 bilden und mit manifest.json vergleichen\n"
        "     (z. B. 'sha256sum datei' bzw. 'Get-FileHash datei -Algorithm SHA256').\n"
        "  2. Den SHA-256 von manifest.json mit dem Wert im Zeitstrahl des Vorhabens vergleichen\n"
        "     (Ereignis 'Pruefpaket erstellt'); der Zeitstrahl ist fuer die Anwendung nicht aenderbar.\n"
        "  3. freigaben.csv, Spalte hash_stimmt_mit_inhalt: 'ja' = der gespeicherte Inhalt ist genau der freigegebene\n"
        "     (gleiche Berechnung wie beim Freigeben). 'nicht nachrechenbar' nennt den Grund.\n"
        "  4. dokumente/dokumente.json: Hash jeder Datei bei Ablage und heute, Aufbewahrungspflicht, Widerruf.\n\n"
        "Hinweise:\n"
        "  - Mails an Dienstleister gehen nur nach Freigabe hinaus. Einzige Ausnahme: die automatische\n"
        "    Eingangsbestaetigung fuer per E-Mail eingegangene Angebote (fester Standardtext ohne Preise).\n"
        "  - Eingehende Mails liegen im Original (.eml) bei. Fuer ausgehende Mails wird der Originalquelltext nicht\n"
        "    gespeichert; beigefuegt sind Kopf und Text wie versendet (mails/*.txt) sowie der freigegebene Text\n"
        "    in nachrichten.json.\n"
        f"  - Dokumente insgesamt bis {MAX_FILE_BYTES_TOTAL // (1024 * 1024)} MB je Paket; darueber stehen Verweise\n"
        "    (.fehlt.txt) mit Hash, die Dateien sind im Data Center abrufbar.\n"
        "  - Nicht enthalten: Systemprotokolle des Servers, Daten anderer Vorhaben und anderer Unternehmen.\n"
    )
    z.add("README.txt", readme.encode("utf-8"))
    manifest = {"format": FORMAT_VERSION, "project_id": str(p.id), "tenant_id": str(tid),
                "created_utc": created.isoformat(), "created_by": who(requested_by), "scope": "full" if full else "customer",
                "files": z.files,
                "counts": {"ereignisse": len(events), "freigaben": len(appr_rows), "ablehnungen": len(rejections),
                           "mails": len(mails), "dokumente": len(docs), "angebote": len(offers),
                           "pruefberichte": len(reviews), "ndas": len(ndas), "vertraege": len(contracts)}}
    mbytes = _dump(manifest)
    z.z.writestr("manifest.json", mbytes)
    z.close()
    return {**manifest, "manifest_sha256": _sha(mbytes)}
