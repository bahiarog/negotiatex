"""
NX-037: Taeglicher Durchgangstest des Produktversprechens gegen die echte Anwendung und Datenbank.

Ablauf: eigener Test-Mandant "E2E-Test <Zeit>" mit Kundin (entscheidungsbefugt) und Einkaufsexperte ->
Vorhaben anlegen und beauftragen -> Dienstleister hinzufuegen -> Erstanfrage freigeben -> Antwort mit
Angebot und AGB-Anhang geht ein -> Pruefung -> Verhandlung vorbereiten und ablehnen -> Zuschlag ->
Abrechnung -> Pruefpfad. Am Ende wird der Test-Mandant mit allen Daten geloescht (auch bei Fehlern).

Sicherheit:
- Es wird KEINE E-Mail versendet: send_negotiation_email ist in allen Modulen durch eine Attrappe ersetzt,
  smtplib.SMTP wirft zusaetzlich sofort.
- Kein echter KI-Aufruf: anthropic.Anthropic ist eine Attrappe mit festen Antworten (Kosten 0, reproduzierbar).
- Dateien landen in /tmp. Der Scheduler laeuft nicht (kein Lifespan).

Aufruf auf dem Server (Cron: ops/negotiatex-e2e.cron):
  docker cp ops/e2e_promise.py negotiatex-backend:/tmp/e2e_promise.py
  docker exec -w /app -e PYTHONPATH=/app negotiatex-backend python /tmp/e2e_promise.py
Letzte Zeile der Ausgabe: "E2E-ERGEBNIS OK (n/n)" oder "E2E-ERGEBNIS FEHLER (k von n)".
"""
import asyncio
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import types
from datetime import datetime, timezone
from decimal import Decimal

TMP = tempfile.mkdtemp(prefix="nx-e2e-")
os.environ["MDC_UPLOAD_DIR"] = os.path.join(TMP, "uploads")

# ---------------------------------------------------------------------------------------------------------
# Attrappen VOR dem Import der Anwendung
# ---------------------------------------------------------------------------------------------------------
import smtplib  # noqa: E402


SMTP_ATTEMPTS = []


class _NoSMTP:
    def __init__(self, *a, **k):
        SMTP_ATTEMPTS.append(a[:1])
        raise RuntimeError("E2E: SMTP gesperrt")


smtplib.SMTP = _NoSMTP
smtplib.SMTP_SSL = _NoSMTP

import anthropic  # noqa: E402

OFFER_TOTAL = "10000.00"
AGB_CLAUSE = "Die Haftung des Auftragnehmers ist ausgeschlossen."
AI_CALLS = []


class _FakeMessages:
    def create(self, **kw):
        system = str(kw.get("system") or "")
        AI_CALLS.append(system[:60])
        if "Vertragsklauseln" in system:
            text = json.dumps({"findings": [{"topic": "Haftung", "severity": "critical",
                                             "message": "Haftung vollstaendig ausgeschlossen.", "quote": AGB_CLAUSE}]})
        elif "Verhandlungs-E-Mail" in system:
            import re
            user = str(kw["messages"][0]["content"])
            price = (re.search(r"Unser Preisvorschlag in dieser Runde: (\S+)", user) or [None, "?"])[1]
            text = json.dumps({"subject": "Ihr Angebot – unser Vorschlag",
                               "body": f"Guten Tag,\n\nwir schlagen einen Gesamtpreis von {price} EUR netto vor.\n\nFreundliche Gruesse"})
        elif "Angebotsdaten" in system:
            text = json.dumps({"unit_price": float(OFFER_TOTAL), "quantity": 1, "total_price": float(OFFER_TOTAL),
                               "currency": "EUR", "freight_cost": None, "other_costs": None, "delivery_date": None,
                               "payment_terms": "30 Tage netto", "offer_validity_until": None, "scope_note": None,
                               "spec_confirmed": True, "priced_quantity": None, "priced_quantity_quote": None,
                               "optional_items": []})
        else:
            raise RuntimeError(f"E2E: unerwarteter KI-Aufruf ({system[:60]!r})")
        return types.SimpleNamespace(content=[types.SimpleNamespace(type="text", text=text)],
                                     usage=types.SimpleNamespace(input_tokens=0, output_tokens=0))


class _FakeAnthropic:
    def __init__(self, *a, **k):
        self.messages = _FakeMessages()


anthropic.Anthropic = _FakeAnthropic

import services.email_sender as email_sender  # noqa: E402

SENT = []
_REAL_SEND = email_sender.send_negotiation_email


def _fake_send(to_email, subject, body, from_name="NegotiateX.ai", message_id=None, in_reply_to=None,
               references=None, attachments=None):
    mid = message_id or email_sender.new_message_id()
    SENT.append({"to": (to_email or "").lower(), "subject": subject, "body": body, "message_id": mid})
    return {"sent": True, "message": "E2E-Attrappe", "message_id": mid}


from main import app  # noqa: E402  (registriert alle Router; Lifespan/Scheduler startet NICHT)

for _mod in list(sys.modules.values()):
    if getattr(_mod, "send_negotiation_email", None) is _REAL_SEND:
        _mod.send_negotiation_email = _fake_send

import httpx  # noqa: E402
from sqlalchemy import text  # noqa: E402

from database import AdminSessionLocal, admin_engine  # noqa: E402
from routers.auth import User, make_token  # noqa: E402
from models_v2 import Membership, MembershipRole, Tenant  # noqa: E402

STAMP = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
SUPPLIER = f"e2e-dienstleister-{STAMP}@example.invalid"
RESULTS = []


def check(part, name, ok, detail=""):
    RESULTS.append((part, name, bool(ok)))
    print(("OK     " if ok else "FEHLER ") + f"[{part}] {name}" + (f" ({detail})" if detail else ""))


def dec(v):
    try:
        return Decimal(str(v))
    except Exception:
        return None


def mails_to(addr):
    return [m for m in SENT if m["to"] == addr.lower()]


def docx_bytes(lines):
    try:
        import docx
        d = docx.Document()
        for ln in lines:
            d.add_paragraph(ln)
        buf = io.BytesIO()
        d.save(buf)
        return buf.getvalue(), ".docx"
    except Exception:
        return "\n".join(lines).encode("utf-8"), ".csv"


async def setup():
    """Mandant A (Kundin + Experte) fuer den Fall, Mandant B (ein Nutzer mit allen Rollen) als Gegenprobe.
    Eine Transaktion: entweder alles oder nichts."""
    async with AdminSessionLocal() as db:
        ta, tb = Tenant(company_name=f"E2E-Test {STAMP} A"), Tenant(company_name=f"E2E-Test {STAMP} B")
        db.add_all([ta, tb])
        await db.flush()
        kunde = User(name="E2E Kundin", email=f"e2e-kunde-{STAMP}@example.invalid", company_name=ta.company_name)
        experte = User(name="E2E Experte", email=f"e2e-experte-{STAMP}@example.invalid", company_name=ta.company_name)
        fremd = User(name="E2E Fremd", email=f"e2e-fremd-{STAMP}@example.invalid", company_name=tb.company_name)
        pruefer = User(name="E2E Pruefer", email=f"e2e-pruefer-{STAMP}@example.invalid", company_name=ta.company_name)
        db.add_all([kunde, experte, fremd, pruefer])
        await db.flush()
        db.add_all([
            Membership(tenant_id=ta.id, user_id=kunde.id, role=MembershipRole.member, roles_json=["customer"], can_decide=True),
            # Experte ist Inhaber: Loeschen im Data Center verlangt Einkaufsrolle UND Inhaber (Pruefung der Sperre)
            Membership(tenant_id=ta.id, user_id=experte.id, role=MembershipRole.owner, roles_json=["procurement"],
                       can_decide=False),
            # zweite Person im Einkauf fuer das Vier-Augen-Prinzip (NX-035)
            Membership(tenant_id=ta.id, user_id=pruefer.id, role=MembershipRole.member, roles_json=["procurement"],
                       can_decide=False),
            Membership(tenant_id=tb.id, user_id=fremd.id, role=MembershipRole.owner, roles_json=["customer", "procurement"],
                       can_decide=True),
        ])
        await db.commit()
        return {"a": ta.id, "b": tb.id, "kunde": kunde, "experte": experte, "fremd": fremd, "pruefer": pruefer}


async def cleanup(tenant_ids, user_ids):
    """Alles mit tenant_id der Test-Mandanten loeschen (als Eigentuemer; Reihenfolge per Wiederholung)."""
    remaining = []
    async with admin_engine.connect() as c:
        tables = [r[0] for r in (await c.execute(text(
            "SELECT table_name FROM information_schema.columns WHERE table_schema='public' AND column_name='tenant_id'"))).all()]
        await c.commit()
        for tid in tenant_ids:
            remaining = list(tables)
            for _round in range(8):
                failed = []
                for t in remaining:
                    try:
                        await c.execute(text(f'DELETE FROM "{t}" WHERE tenant_id = :t'), {"t": tid})
                        await c.commit()
                    except Exception:
                        await c.rollback()
                        failed.append(t)
                remaining = failed
                if not remaining:
                    break
            await c.execute(text("DELETE FROM tenants WHERE id = :t"), {"t": tid})
            await c.commit()
        for uid in user_ids:
            await c.execute(text("DELETE FROM users WHERE id = :u"), {"u": uid})
        await c.commit()
        left = (await c.execute(text("SELECT count(*) FROM tenants WHERE id = ANY(:t)"), {"t": list(tenant_ids)})).scalar()
        users_left = (await c.execute(text("SELECT count(*) FROM users WHERE id = ANY(:u)"), {"u": list(user_ids)})).scalar()
    return left == 0 and users_left == 0 and not remaining, remaining


async def run(ctx):
    tenant_id, kunde, experte, fremd = ctx["a"], ctx["kunde"], ctx["experte"], ctx["fremd"]
    hk = {"Authorization": "Bearer " + make_token(str(kunde.id), kunde.email, False)}
    he = {"Authorization": "Bearer " + make_token(str(experte.id), experte.email, False)}
    hb = {"Authorization": "Bearer " + make_token(str(fremd.id), fremd.email, False)}
    hp = {"Authorization": "Bearer " + make_token(str(ctx["pruefer"].id), ctx["pruefer"].email, False)}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://e2e") as cl:
        async def call(method, path, headers, **kw):
            r = await cl.request(method, "/api/v1" + path, headers=headers, **kw)
            if r.status_code >= 400:
                raise RuntimeError(f"{method} {path} -> {r.status_code}: {r.text[:300]}")
            return r.json()

        # ---- 1. Einkaufen: Vorhaben, Auftrag, Dienstleister, Freigabe ------------------------------------
        p = await call("POST", "/projects", hk, json={
            "title": f"E2E Imagefilm {STAMP}", "service_type": "Videoproduktion",
            "description": "Imagefilm 90 Sekunden, ein Drehtag, Schnitt, Online-Nutzungsrechte 2 Jahre.",
            "budget_ceiling": "9000", "budget_target": "8000", "currency": "EUR", "notify_milestones": True})
        pid = p["id"]  # POST/PUT liefern das Vorhaben direkt (_fresh), GET die Detailansicht
        p = await call("POST", f"/projects/{pid}/start", hk, json={"confirm_mandate": True})
        check("Einkaufen", "Auftrag erteilt", p["status"] in ("sourcing", "collecting_offers"), p["status"])
        d = await call("GET", f"/projects/{pid}", hk)
        check("Einkaufen", "Leerer Bestand -> Hinweis statt erfundener Anbieter",
              any(e["kind"] == "no_suppliers" for e in d["events"]))
        await call("POST", f"/projects/{pid}/candidates", he, json={"items": [{
            "source": "manual", "company_name": "E2E Filmstudio", "contact_email": SUPPLIER, "contact_name": "Test"}]})
        d = await call("GET", f"/projects/{pid}", he)
        drafts = [x for x in (d.get("workspace") or {}).get("drafts") or [] if x["kind"] == "outreach"]
        check("Einkaufen", "Erstanfrage als Entwurf angelegt", len(drafts) == 1, f"{len(drafts)} Entwurf/Entwuerfe")
        check("Freigaben", "Vor der Freigabe keine Mail an den Dienstleister", len(mails_to(SUPPLIER)) == 0)
        await call("POST", f"/projects/{pid}/drafts/outreach/{drafts[0]['id']}/approve", he)
        sent = mails_to(SUPPLIER)
        check("Freigaben", "Nach der Freigabe genau eine Mail", len(sent) == 1, f"{len(sent)}")
        async with admin_engine.connect() as c:
            appr = (await c.execute(text(
                "SELECT a.approved_by, a.payload_hash, o.recipient_email, o.rendered_subject, o.rendered_body "
                "FROM outreach_approvals a JOIN outreach_actions o ON o.id = a.action_id WHERE o.id = :i"),
                {"i": drafts[0]["id"]})).first()
        check("Freigaben", "Freigabe mit Person und Inhalts-Hash dokumentiert",
              appr is not None and appr[0] == str(experte.id) and appr[1] == hashlib.sha256(
                  "|".join(str(x) for x in appr[2:5]).encode()).hexdigest())
        check("Freigaben", "Versendeter Text = freigegebener Text", bool(sent) and appr is not None and sent[0]["body"] == appr[4])

        # ---- 2. Angebot mit AGB-Anhang geht ein --------------------------------------------------------
        offer_bytes, ext = docx_bytes([f"Angebot E2E {STAMP}", "Imagefilm 90 Sekunden inkl. Drehtag und Schnitt.",
                                       "Gesamtpreis netto: 10.000,00 EUR", "Zahlungsziel 30 Tage netto."])
        agb_bytes, ext2 = docx_bytes(["Allgemeine Geschaeftsbedingungen", AGB_CLAUSE, "Gerichtsstand ist Hamburg."])
        from services.email_poller import _dispatch_inbound_message
        mail = {"message_id": f"<e2e-{STAMP}@example.invalid>", "in_reply_to": sent[0]["message_id"] if sent else None,
                "references_header": sent[0]["message_id"] if sent else None, "from_addr": SUPPLIER,
                "to_addr": "info@negotiatex.ai", "subject": "AW: " + (sent[0]["subject"] if sent else ""),
                "body_text": "Anbei unser Angebot und unsere AGB.", "raw_source": "e2e",
                "attachments": [{"filename": "AGB_E2E" + ext2, "data": agb_bytes},
                                {"filename": "Angebot_E2E" + ext, "data": offer_bytes}]}
        async with AdminSessionLocal() as db:
            res = await _dispatch_inbound_message(db, mail)
        check("Einkaufen", "Antwort mit Anhang als Angebot erkannt", res.get("kind") == "offer", str(res)[:120])
        check("Einkaufen", "Eingangsbestaetigung automatisch (einzige erlaubte Mail ohne Freigabe)",
              len(mails_to(SUPPLIER)) == 2 and "Eingangsbestaetigung" in mails_to(SUPPLIER)[-1]["subject"])
        d = await call("GET", f"/projects/{pid}", he)
        offers = d["offers"]
        check("Einkaufen", "Angebot im Vorhaben sichtbar", len(offers) == 1)
        o = offers[0] if offers else {}
        check("Konditionen", "Preis aus dem Dokument uebernommen", dec(o.get("total")) == Decimal("10000"), o.get("total"))
        check("Konditionen", "Ueber Budget erkannt", o.get("within_budget") is False)
        rv = o.get("review") or {}
        check("AGB", "Klausel aus dem AGB-Anhang gefunden (mit Zitat)",
              any(f.get("quote") == AGB_CLAUSE for f in rv.get("findings") or []))
        check("AGB", "Pruefstatus kritisch, nicht 'ok'", rv.get("status") == "critical", rv.get("status"))
        labels = [x["label"] for x in d.get("documents") or []]
        check("Belege", "Angebot und AGB unter Dokumente", any(x.startswith("Angebot") for x in labels)
              and any(x.startswith("Anhang") for x in labels), ", ".join(labels))

        # ---- 3. Verhandlung vorbereiten und ablehnen -----------------------------------------------------
        await call("POST", f"/projects/{pid}/offers/{o['id']}/negotiate", he, json={})
        d = await call("GET", f"/projects/{pid}", he)
        neg = [x for x in (d.get("workspace") or {}).get("drafts") or [] if x["kind"] == "negotiation"]
        check("Verhandlung", "Preisvorschlag als Entwurf", len(neg) == 1)
        async with admin_engine.connect() as c:
            nb = (await c.execute(text("SELECT a.rendered_body FROM negotiation_actions a WHERE a.tenant_id = :t "
                                       "ORDER BY a.created_at DESC LIMIT 1"), {"t": tenant_id})).scalar() or ""
        # Preis aus der bestaetigten Strategie (Ziel 8.000, hoechstens 15 % unter Angebot -> 8.500), nie ueber dem Angebot
        import re
        prices = [dec(x.replace(".", "").replace(",", ".")) if "," in x else dec(x) for x in re.findall(r"\d[\d.,]*\d", nb)]
        check("Verhandlung", "Preis aus der Strategie im deutschen Format (8.500,00)", Decimal("8500") in prices
              and "8.500,00" in nb and "8500.0000" not in nb and "8500.00" not in nb, nb[:120].replace("\n", " "))
        before = len(mails_to(SUPPLIER))
        if neg:
            await call("POST", f"/projects/{pid}/drafts/negotiation/{neg[0]['id']}/reject", he, json={"reason": "E2E-Ablehnung"})
        check("Verhandlung", "Abgelehnter Vorschlag wird nicht versendet", len(mails_to(SUPPLIER)) == before)
        async with admin_engine.connect() as c:
            rej = (await c.execute(text("SELECT rejected_by, reason, payload_hash FROM action_rejections WHERE tenant_id = :t "
                                        "AND kind = 'negotiation'"), {"t": tenant_id})).first()
        check("Freigaben", "Ablehnung mit Person, Grund und Inhalts-Hash", rej is not None and rej[0] == str(experte.id)
              and rej[1] == "E2E-Ablehnung" and rej[2] is not None)

        # ---- 4. Zuschlag, Belege gesperrt, Abrechnung -----------------------------------------------------
        # Stammblatt des Dienstleisters (wie aus dem Selbstauskunfts-Link) vor dem Zuschlag
        for fld, val in (("ust_id", "DE123456789"), ("rechtsform", "GmbH"), ("firmenname", "E2E Filmstudio GmbH")):
            await call("PUT", f"/sourcing/candidates/{o['candidate_id']}/stammblatt", he,
                       json={"field_name": fld, "value": val, "status": "eingegangen", "source": "e2e"})
        a = await call("POST", f"/projects/{pid}/award", hk, json={"offer_id": o["id"]})
        check("Zuschlag", "Vorhaben beauftragt", a["status"] == "awarded", a["status"])
        d = await call("GET", f"/projects/{pid}", he)
        async with admin_engine.connect() as c:
            award_drafts = (await c.execute(text("SELECT count(*) FROM rfq_actions WHERE tenant_id = :t AND kind = 'award_notice' "
                                                 "AND status = 'draft'"), {"t": tenant_id})).scalar()
        # ---- Lieferantenstamm (NX-035) ----
        sm = await call("GET", f"/projects/{pid}/supplier-master", he)
        check("Stammdaten", "Nach Zuschlag in den Lieferantenstamm uebernommen (Firmenname, Rechtsform, USt-IdNr.)",
              sm.get("vat_id") == "DE123456789" and sm.get("legal_form") == "GmbH" and sm.get("name") == "E2E Filmstudio GmbH"
              and any(e["action"] == "created" for e in sm.get("events") or []),
              f"{sm.get('vat_id')}/{sm.get('legal_form')}/{sm.get('name')}")
        r1 = await cl.put(f"/api/v1/projects/{pid}/supplier-master/bank", headers=he, json={"iban": "DE89370400440532013001"})
        r2 = await cl.put(f"/api/v1/projects/{pid}/supplier-master/bank", headers=hk, json={"iban": "DE89370400440532013000"})
        check("Stammdaten", "Ungueltige IBAN abgelehnt, Kundin ohne Einkauf darf keine Bankdaten pflegen",
              r1.status_code == 422 and r2.status_code == 403, f"{r1.status_code}/{r2.status_code}")
        await call("PUT", f"/projects/{pid}/supplier-master/bank", he, json={"iban": "DE89 3704 0044 0532 0130 00", "bic": "COBADEFFXXX"})
        r3 = await cl.post(f"/api/v1/projects/{pid}/supplier-master/bank/verify", headers=he, json={})
        check("Stammdaten", "Vier-Augen-Prinzip: wer eintraegt, kann nicht bestaetigen", r3.status_code == 409, str(r3.status_code))
        cur = await call("GET", f"/projects/{pid}/supplier-master", hp)
        r4 = await cl.post(f"/api/v1/projects/{pid}/supplier-master/bank/verify", headers=hp,
                           json={"expected_iban_masked": "DE02 **** 2051"})
        sm = await call("POST", f"/projects/{pid}/supplier-master/bank/verify", hp,
                        json={"note": "E2E rueckbestaetigt", "expected_iban_masked": cur.get("iban_masked"),
                              "expected_entered_at": cur.get("bank_data_entered_at")})
        check("Stammdaten", "Zweite Person bestaetigt den angezeigten Stand; veralteter Stand abgelehnt; IBAN nur maskiert",
              r4.status_code == 409 and sm.get("bank_data_verified") is True and any(e["action"] == "bank_verified" for e in sm.get("events") or [])
              and "0532013000" not in json.dumps(sm), f"{sm.get('bank_data_verified')} {sm.get('iban_masked')}")
        check("Zuschlag", "Zusage nur als Entwurf (keine Mail ohne Freigabe)",
              len(mails_to(SUPPLIER)) == before and award_drafts == 1, f"{award_drafts} Entwurf")
        async with admin_engine.connect() as c:
            holds = (await c.execute(text("SELECT count(*), count(*) FILTER (WHERE legal_hold) FROM mdc_documents "
                                          "WHERE tenant_id = :t"), {"t": tenant_id})).first()
        check("Belege", "Alle Belege unter Aufbewahrungspflicht", holds[0] >= 2 and holds[0] == holds[1], f"{holds[1]}/{holds[0]}")
        doc_id = (d.get("documents") or [{}])[0].get("id")
        # Inhaber mit Einkaufsrolle (darf grundsaetzlich loeschen) versucht es mit Grund -> Aufbewahrungspflicht verweigert
        r = await cl.request("DELETE", f"/api/v1/mdc/documents/{doc_id}", headers=he, json={"reason": "E2E-Loeschversuch"})
        check("Belege", "Loeschen eines Belegs nach Zuschlag verweigert", r.status_code == 409, f"{r.status_code} {r.text[:80]}")
        r = await cl.post(f"/api/v1/projects/{pid}/invoice", headers=hk, json={"amount": "9500"})
        check("Savings", "Abrechnung ohne Beleg und ohne Begruendung abgelehnt", r.status_code == 422, str(r.status_code))
        await call("POST", f"/projects/{pid}/invoice", hk, json={"amount": "9500", "manual_reason": "E2E: Rechnung liegt nur in Papierform vor"})
        d = await call("GET", f"/projects/{pid}", he)
        res_ = d.get("result") or {}
        check("Savings", "Ausgangsbasis = Erstangebot (10.000)", dec(res_.get("baseline")) == Decimal("10000"), res_.get("baseline"))
        check("Savings", "Realisierte Einsparung berechnet (500)", dec(res_.get("realized")) == Decimal("500"), res_.get("realized"))
        check("Savings", "Ohne Beleg erfasster Betrag als 'manuell' gekennzeichnet, Angebotspreis als 'Beleg'",
              res_.get("realized_evidence") == "manual" and res_.get("agreed_evidence") == "document",
              f"{res_.get('agreed_evidence')}/{res_.get('realized_evidence')}")
        r = await cl.get("/api/v1/projects/savings.csv", headers=hk)
        csv_text = r.content.decode("utf-8-sig", errors="replace") if r.status_code == 200 else ""
        row = next((ln for ln in csv_text.splitlines() if f"E2E Imagefilm {STAMP}" in ln), "")
        check("Savings", "CSV-Export mit Betraegen und Nachweis", ";500,00;" in row and "manuell: E2E" in row
              and "Beleg" in row, row[:160])
        # Rechnung als Beleg: Upload ins Vorhaben, unbekannte Beleg-ID abgelehnt, danach "Beleg" + Aufbewahrungssperre
        inv_bytes, inv_ext = docx_bytes([f"Rechnung E2E {STAMP}", "Imagefilm laut Auftrag", "Rechnungsbetrag netto: 9.500,00 EUR"])
        up = await cl.post(f"/api/v1/projects/{pid}/evidence", headers=hk, data={"kind": "invoice"},
                           files={"file": ("Rechnung_E2E" + inv_ext, inv_bytes)})
        ev_id = up.json().get("document_id") if up.status_code == 200 else None
        r = await cl.post(f"/api/v1/projects/{pid}/invoice", headers=hk,
                          json={"amount": "9500", "document_id": "00000000-0000-4000-8000-000000000000"})
        check("Savings", "Unbekannter oder fremder Beleg abgelehnt", r.status_code == 422, str(r.status_code))
        if ev_id:
            await call("POST", f"/projects/{pid}/invoice", hk, json={"amount": "9500", "document_id": ev_id})
        d = await call("GET", f"/projects/{pid}", he)
        async with admin_engine.connect() as c:
            held = (await c.execute(text("SELECT legal_hold FROM mdc_documents WHERE id = :i"), {"i": ev_id})).scalar() if ev_id else None
        check("Savings", "Rechnung als Beleg: Nachweis 'Beleg', in den Dokumenten, unter Aufbewahrungspflicht",
              ev_id is not None and (d.get("result") or {}).get("realized_evidence") == "document" and held is True
              and any(x["id"] == ev_id and x["label"] == "Beleg Abrechnung" for x in d.get("documents") or []),
              f"Upload {up.status_code}, Nachweis {(d.get('result') or {}).get('realized_evidence')}, Sperre {held}")

        # ---- 5. Pruefpfad und Mandantentrennung ------------------------------------------------------------
        kinds = [e["kind"] for e in d.get("events") or []]
        check("Pruefpfad", "Zeitstrahl vollstaendig", all(k in kinds for k in ("created", "started", "offer_received", "awarded", "invoiced")),
              ", ".join(sorted(set(kinds)))[:150])
        # Gegenprobe mit zweitem Test-Mandanten B: sieht nichts von A
        # Gegenproben jeweils mit Positivkontrolle (NX-038): A erreicht dieselbe Ressource, B nicht
        ra = await cl.get(f"/api/v1/projects/{pid}", headers=he)
        r = await cl.get(f"/api/v1/projects/{pid}", headers=hb)
        check("Mandanten", "Mandant B sieht das Vorhaben von A nicht", ra.status_code == 200 and r.status_code in (403, 404),
              f"A {ra.status_code}, B {r.status_code}")
        r = await cl.get("/api/v1/projects", headers=hb)
        check("Mandanten", "Mandant B: Vorhabenliste ohne A", r.status_code == 200 and all(x.get("id") != pid for x in r.json()),
              str(r.status_code))
        ra = await cl.get(f"/api/v1/projects/{pid}/documents/{doc_id}", headers=he)
        r = await cl.get(f"/api/v1/projects/{pid}/documents/{doc_id}", headers=hb)
        check("Mandanten", "Mandant B kann Beleg von A nicht laden", ra.status_code == 200 and r.status_code in (403, 404),
              f"A {ra.status_code}, B {r.status_code}")
        ra = await cl.get(f"/api/v1/mdc/documents/{doc_id}", headers=he)
        r = await cl.get(f"/api/v1/mdc/documents/{doc_id}", headers=hb)
        check("Mandanten", "Mandant B: Data-Center-Dokument von A unsichtbar", ra.status_code == 200 and r.status_code in (403, 404),
              f"A {ra.status_code}, B {r.status_code}")
        r = await cl.post(f"/api/v1/projects/{pid}/offers/{o['id']}/review", headers=hb)
        # Positivkontrolle: 429 = Zugriff ok, nur gedrosselt. Achtung: Bei 200 laeuft eine erneute Pruefung (hier mit
        # KI-Attrappe, kostenlos); im Echtbetrieb wuerde das eine KI-Pruefung ausloesen.
        ra = await cl.post(f"/api/v1/projects/{pid}/offers/{o['id']}/review", headers=he)
        check("Mandanten", "Mandant B kann Angebot von A nicht pruefen lassen", ra.status_code in (200, 429) and r.status_code in (403, 404),
              f"A {ra.status_code}, B {r.status_code}")
        # zusaetzlich: echtes fremdes Vorhaben fuer A unsichtbar (nur wenn es eins gibt; zaehlt nicht mit)
        async with admin_engine.connect() as c:
            other = (await c.execute(text("SELECT id FROM projects WHERE tenant_id <> ALL(:t) LIMIT 1"),
                                     {"t": [tenant_id, ctx["b"]]})).scalar()
        if other:
            r = await cl.get(f"/api/v1/projects/{other}", headers=hk)
            print(("HINWEIS" if r.status_code in (403, 404) else "FEHLER ") + f" [Mandanten] echtes Vorhaben fuer A unsichtbar ({r.status_code})")
            if r.status_code not in (403, 404):
                check("Mandanten", "Echtes fremdes Vorhaben fuer A unsichtbar", False, str(r.status_code))

        # ---- 6. Test- und Produktivbetrieb (NX-030), mit Mandant B ------------------------------------------
        first = sent[0] if sent else {}
        check("Betrieb", "Standard Testbetrieb: Erstanfrage mit Testkennzeichen",
              first.get("subject", "").startswith("[TEST") and "Testlauf, keine Beauftragung." in first.get("body", ""),
              first.get("subject", "")[:60])
        r = await cl.post(f"/api/v1/platform/tenants/{ctx['b']}/operating-mode", headers=hb,
                          json={"live": True, "reason": "E2E: Kunde will sich selbst freischalten"})
        check("Betrieb", "Kunde kann den Produktivbetrieb nicht selbst einschalten", r.status_code == 403, str(r.status_code))
        # Umschalten wie durch den Plattform-Admin: Endpunkt-Funktion direkt, ohne einen echten Admin-Nutzer anzulegen
        import types as _t
        from fastapi import HTTPException as _HE
        from database import AsyncSessionLocal, engine as app_engine
        from routers.administration import ModePayload, set_operating_mode
        admin_stub = _t.SimpleNamespace(id="e2e-plattform-admin", email="e2e-admin@example.invalid")
        async with AsyncSessionLocal() as db:
            try:
                await set_operating_mode(str(ctx["b"]), ModePayload(live=True, reason="kurz"), user=admin_stub, db=db)
                short_ok = False
            except _HE as e:
                short_ok = e.status_code == 422
            await set_operating_mode(str(ctx["b"]), ModePayload(live=True, reason="E2E: Pilot freigeschaltet"),
                                     user=admin_stub, db=db)
        check("Betrieb", "Umschalten nur mit Begruendung", short_ok)
        supplier_b = f"e2e-dienstleister-b-{STAMP}@example.invalid"
        pb = await call("POST", "/projects", hb, json={
            "title": f"E2E Produktiv {STAMP}", "service_type": "Fotografie", "description": "Produktfotos, 20 Motive.",
            "budget_ceiling": "3000", "currency": "EUR"})
        await call("POST", f"/projects/{pb['id']}/start", hb, json={"confirm_mandate": True})
        await call("POST", f"/projects/{pb['id']}/candidates", hb, json={"items": [{
            "source": "manual", "company_name": "E2E Fotostudio", "contact_email": supplier_b}]})
        db_ = await call("GET", f"/projects/{pb['id']}", hb)
        dr = [x for x in (db_.get("workspace") or {}).get("drafts") or [] if x["kind"] == "outreach"]
        async with admin_engine.connect() as c:
            live_draft = (await c.execute(text("SELECT rendered_subject, rendered_body FROM outreach_actions WHERE tenant_id = :t "
                                               "ORDER BY created_at DESC LIMIT 1"), {"t": ctx["b"]})).first()
        check("Betrieb", "Produktivbetrieb: Entwurf ohne Testkennzeichen", live_draft is not None and len(dr) == 1
              and not live_draft[0].startswith("[TEST") and "Testlauf" not in live_draft[1], (live_draft or [""])[0][:60])
        async with AsyncSessionLocal() as db:
            await set_operating_mode(str(ctx["b"]), ModePayload(live=False, reason="E2E: zurueck in den Testbetrieb"),
                                     user=admin_stub, db=db)
        r = await cl.post(f"/api/v1/projects/{pb['id']}/drafts/outreach/{dr[0]['id'] if dr else 'x'}/approve", headers=hb)
        check("Betrieb", "Zurueck im Testbetrieb: Entwurf ohne Kennzeichen wird nicht versendet",
              r.status_code == 409 and not mails_to(supplier_b), f"{r.status_code}, {len(mails_to(supplier_b))} Mail(s)")
        async with admin_engine.connect() as c:
            log = (await c.execute(text("SELECT count(*) FROM tenant_mode_changes WHERE tenant_id = :t AND changed_by = :u"),
                                   {"t": ctx["b"], "u": "e2e-plattform-admin"})).scalar()
        try:
            async with app_engine.begin() as c:
                await c.execute(text("UPDATE tenant_mode_changes SET reason = 'manipuliert' WHERE tenant_id = :t"), {"t": ctx["b"]})
            locked = False
        except Exception:
            locked = True
        check("Betrieb", "Umschaltungen protokolliert und nicht aenderbar", log == 2 and locked, f"{log} Eintraege, gesperrt={locked}")

        # ---- 7. Pruefpaket (NX-032) ------------------------------------------------------------------------
        import zipfile as _zf
        r = await cl.get(f"/api/v1/projects/{pid}/audit-package", headers=hk)
        names_, bad_hash, zf, man = [], ["kein ZIP"], None, {}
        if r.status_code == 200:
            zf = _zf.ZipFile(io.BytesIO(r.content))
            names_ = zf.namelist()
            man = json.loads(zf.read("manifest.json"))
            bad_hash = [f["path"] for f in man["files"] if hashlib.sha256(zf.read(f["path"])).hexdigest() != f["sha256"]]
        need = ["README.txt", "lieferantenstamm.json", "zeitstrahl.csv", "freigaben.csv", "ablehnungen.json", "nachrichten.json", "angebote.json",
                "pruefberichte.json", "ergebnis.json", "vorhaben.json", "betrieb.json"]
        has_docs = sum(1 for n in names_ if n.startswith("dokumente/") and not n.endswith(".fehlt.txt"))
        check("Pruefpaket", "Vollstaendig, jede Datei mit stimmendem SHA-256",
              r.status_code == 200 and all(n in names_ for n in need) and not bad_hash and has_docs >= 3
              and man.get("scope") == "customer" and "dokumente/dokumente.json" in names_
              and not any(b"0532013000" in zf.read(n) for n in names_)
              and any(n.startswith("mails/") and n.endswith(".eml") for n in names_),
              f"{r.status_code}, {len(names_)} Dateien, {has_docs} Dokumente, Abweichungen {bad_hash[:3]}")
        fr = json.loads(zf.read("freigaben.json")) if zf else []
        check("Pruefpaket", "Freigabe mit Person und nachgerechnetem Hash",
              any(x["hash_stimmt_mit_inhalt"] == "ja" and "E2E Experte" in (x["freigegeben_von"] or "") for x in fr),
              f"{len(fr)} Freigabe(n)")
        ev = await call("GET", f"/projects/{pid}", he)
        man_sha = hashlib.sha256(zf.read("manifest.json")).hexdigest() if zf else "-"
        check("Pruefpaket", "Abruf im Zeitstrahl mit Manifest-Hash",
              any(e["kind"] == "audit_package" and man_sha in (e.get("detail") or "") for e in ev.get("events") or [])
              and r.headers.get("x-manifest-sha256") == man_sha)
        r_b = await cl.get(f"/api/v1/projects/{pid}/audit-package", headers=hb)
        check("Pruefpaket", "Mandant B kann das Pruefpaket von A nicht abrufen", r_b.status_code in (403, 404), str(r_b.status_code))
        leak = []
        if zf:
            for n in names_:
                blob = zf.read(n)
                if str(ctx["b"]).encode() in blob or f"E2E Produktiv {STAMP}".encode() in blob or supplier_b.encode() in blob:
                    leak.append(n)
        check("Pruefpaket", "Keine Daten von Mandant B im Paket", zf is not None and not leak, ", ".join(leak)[:120])

        foreign = [m["to"] for m in SENT if not m["to"].endswith("@example.invalid")]
        check("Sicherheit", "Alle abgefangenen Mails nur an Test-Adressen", not foreign, ", ".join(foreign)[:120])
        check("Sicherheit", "Kein SMTP-Versuch, KI nur als Attrappe", not SMTP_ATTEMPTS and len(AI_CALLS) > 0,
              f"{len(SENT)} Mails abgefangen, {len(AI_CALLS)} KI-Attrappen, {len(SMTP_ATTEMPTS)} SMTP-Versuche")


EXPECTED_CHECKS = 54 # bei neuen Pruefungen anpassen; eine stillschweigend ausgelassene Pruefung faellt so auf


async def main():
    t0 = time.time()
    ctx = None
    try:
        ctx = await setup()
        print(f"E2E-Test-Mandanten {str(ctx['a'])[:8]}… (A) und {str(ctx['b'])[:8]}… (B) angelegt")
        await run(ctx)
    except Exception as e:
        check("Ablauf", "Durchlauf ohne Abbruch", False, f"{type(e).__name__}: {str(e)[:300]}")
    finally:
        try:
            if ctx:
                ok, remaining = await cleanup([ctx["a"], ctx["b"]], [ctx["kunde"].id, ctx["experte"].id, ctx["fremd"].id, ctx["pruefer"].id])
                check("Aufraeumen", "Test-Mandanten vollstaendig geloescht", ok, ", ".join(remaining))
        except Exception as e:
            check("Aufraeumen", "Test-Mandanten vollstaendig geloescht", False, f"{type(e).__name__}: {str(e)[:200]}")
        shutil.rmtree(TMP, ignore_errors=True)
    if len(RESULTS) != EXPECTED_CHECKS and all(r[2] for r in RESULTS):
        check("Ablauf", f"Alle {EXPECTED_CHECKS} Pruefungen gelaufen", False, f"{len(RESULTS)} gelaufen")
    bad = [r for r in RESULTS if not r[2]]
    print(f"Dauer {int(time.time() - t0)} s")
    print(f"E2E-ERGEBNIS FEHLER ({len(bad)} von {len(RESULTS)} fehlgeschlagen)" if bad
          else f"E2E-ERGEBNIS OK ({len(RESULTS)}/{len(RESULTS)})")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
