"""Akzeptanztest NX-036: Nachweis fuer Einsparungen und CSV-Export.

Ohne Datenbank. Im Backend-Container aufrufen:
    docker exec -w /app -e PYTHONPATH=/app negotiatex-backend python app/tests/savings_evidence_acceptance.py
(den Ablauf mit Datenbank prueft ops/e2e_promise.py, Abschnitt "Savings")
"""
import asyncio
import os
import sys
import types
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from fastapi import HTTPException  # noqa: E402

from services import savings_evidence as se  # noqa: E402

FAILS = 0


def check(name, got, want):
    global FAILS
    ok = got == want
    FAILS += not ok
    print(("ok   " if ok else "FEHL ") + name + " -> " + repr(got)[:140] + ("" if ok else f"  (erwartet {want!r})"))


class FakeDB:
    def __init__(self, doc):
        self.doc = doc

    async def execute(self, _q):
        return types.SimpleNamespace(scalar_one_or_none=lambda: self.doc)


async def evidence():
    pid = uuid.uuid4()
    doc = types.SimpleNamespace(id=uuid.uuid4(), rights_revoked_at=None, usage_scope=se.project_scope(pid))
    ev = await se.build_evidence(FakeDB(doc), "t", "u1", str(doc.id), "egal", pid)
    check("Beleg hat Vorrang", (ev["kind"], ev["document_id"]), ("document", str(doc.id)))
    other = types.SimpleNamespace(id=uuid.uuid4(), rights_revoked_at=None, usage_scope=None)
    try:
        await se.build_evidence(FakeDB(other), "t", "u1", str(other.id), None, pid)
        check("Dokument eines anderen Vorgangs abgelehnt", "angenommen", 422)
    except HTTPException as e:
        check("Dokument eines anderen Vorgangs abgelehnt", e.status_code, 422)
    ev = await se.build_evidence(FakeDB(other), "t", "u1", str(other.id), None, pid, {other.id})
    check("Dokument aus der Dokumentliste des Vorhabens angenommen", ev["kind"], "document")
    ev = await se.build_evidence(FakeDB(None), "t", "u1", None, "  telefonisch am 3.12. vereinbart  ")
    check("Begruendung -> manuell", (ev["kind"], ev["reason"]), ("manual", "telefonisch am 3.12. vereinbart"))
    for name, args in (("weder Beleg noch Begruendung", (None, None)), ("Begruendung zu kurz", (None, "kurz")),
                       ("Beleg fremd/unbekannt", (str(uuid.uuid4()), None)), ("Beleg-ID ungueltig", ("abc", None))):
        try:
            await se.build_evidence(FakeDB(None), "t", "u1", *args)
            check(name, "angenommen", 422)
        except HTTPException as e:
            check(name, (e.status_code, e.detail["field"]), (422, "evidence"))
    revoked = types.SimpleNamespace(id=uuid.uuid4(), rights_revoked_at="2026-12-01")
    try:
        await se.build_evidence(FakeDB(revoked), "t", "u1", str(revoked.id), None)
        check("gesperrter Beleg", "angenommen", 422)
    except HTTPException as e:
        check("gesperrter Beleg", e.status_code, 422)


def offers():
    O = lambda raw, src=None: types.SimpleNamespace(raw_extracted_json=raw, source_document_id=src)  # noqa: E731
    check("Angebot aus Dokument -> Beleg", se.offer_evidence(O({"mdc_document_id": "d1"}))["kind"], "document")
    check("Altes Verhandlungsergebnis -> ohne Nachweis", se.offer_evidence(O({"source": "verhandlungsergebnis"}))["kind"], "none")
    check("Neues Ergebnis manuell", se.offer_evidence(O({"source": "verhandlungsergebnis",
                                                         "evidence": {"kind": "manual", "reason": "x"}}))["kind"], "manual")
    check("Ohne alles -> ohne Nachweis", se.offer_evidence(O(None))["kind"], "none")
    P = lambda amt, ev: types.SimpleNamespace(invoiced_amount=amt, invoice_evidence_json=ev)  # noqa: E731
    check("Keine Abrechnung -> kein Nachweis", se.project_invoice_evidence(P(None, None)), None)
    check("Alte Abrechnung -> ohne Nachweis", se.project_invoice_evidence(P(9500, None))["kind"], "none")
    did = str(uuid.uuid4())
    o = O({"evidence": {"kind": "document", "document_id": did}})
    check("Beleg-IDs fuer Aufbewahrung", se.evidence_document_ids([o], P(1, {"kind": "manual"})), {uuid.UUID(did)})
    check("Label manuell", se.label({"kind": "manual", "reason": "Papierrechnung"}), "manuell: Papierrechnung")
    # Kaputte oder untergeschobene Werte: kein Absturz, kein falscher "Beleg"
    bad = [O({"evidence": {"kind": "document", "document_id": "kaputt"}}), O({"evidence": "Beleg"}), O("text"),
           O({"evidence": {"kind": "document"}})]
    check("Kaputte Nachweise -> keine IDs", se.evidence_document_ids(bad, P(1, {"kind": "document", "document_id": "x"})), set())
    check("Beleg ohne Dokument -> nicht 'Beleg'", [se.offer_evidence(o)["kind"] for o in bad[:2] + bad[3:]], ["none", "none", "none"])
    check("Abrechnung mit kaputtem Beleg -> ohne Nachweis",
          se.project_invoice_evidence(P(1, {"kind": "document", "document_id": "x"}))["kind"], "none")


def csv_export():
    rows = [{"title": "=HYPERLINK(\"x\")", "phase_label": "Beauftragt", "supplier": "Müller & Söhne", "currency": "EUR",
             "baseline": "10000.00", "agreed": "1500.00", "agreed_at": "2026-12-02T10:00:00",
             "agreed_evidence_label": "Beleg", "realized": None, "realized_evidence_label": None, "project_id": "p1"}]
    out = se.savings_csv(rows)
    check("UTF-8 mit BOM", out[:3], b"\xef\xbb\xbf")
    text = out.decode("utf-8-sig")
    lines = text.split("\r\n")
    check("Kopfzeile", lines[0].split(";")[:3], ["Vorhaben", "Status", "Beauftragter Anbieter"])
    cells = lines[1].split(";")
    check("Formel entschaerft", cells[0].startswith("\"'=") or cells[0].startswith("'="), True)
    check("Umlaute erhalten", cells[2], "Müller & Söhne")
    check("Dezimalkomma", cells[4], "10000,00")
    check("Datum gekuerzt", cells[8], "2026-12-02")
    check("Leer statt 0 bei fehlendem Wert", cells[11], "")
    check("Spaltenzahl", len(cells), len(se.CSV_COLUMNS))
    check("Formel nach Leerzeichen entschaerft", se._cell("title", " =1+1"), "' =1+1")
    check("Formel nach Zeilenumbruch entschaerft", se._cell("title", "\n=cmd"), "'\n=cmd")


def main():
    asyncio.run(evidence())
    offers()
    csv_export()
    print(f"\n{'ALLE OK' if not FAILS else f'{FAILS} FEHLER'}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
