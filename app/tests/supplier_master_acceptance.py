"""Akzeptanztest NX-035: IBAN/BIC-Pruefung, Maskierung, Vier-Augen-Prinzip, Uebernahme aus dem Stammblatt.

Ohne Datenbank (Attrappe). Im Backend-Container aufrufen:
    docker exec -w /app -e PYTHONPATH=/app negotiatex-backend python tests/supplier_master_acceptance.py
(den Ablauf mit Datenbank prueft ops/e2e_promise.py, Abschnitt "Stammdaten")
"""
import asyncio
import os
import sys
import types
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from fastapi import HTTPException  # noqa: E402

from services import supplier_master as sm  # noqa: E402

FAILS = 0


def check(name, got, want):
    global FAILS
    ok = got == want
    FAILS += not ok
    print(("ok   " if ok else "FEHL ") + name + " -> " + repr(got)[:120] + ("" if ok else f"  (erwartet {want!r})"))


def err(fn, *a):
    try:
        fn(*a)
        return None
    except HTTPException as e:
        return e.status_code


class FakeDB:
    def __init__(self, existing=None):
        self.added, self.existing = [], existing

    def add(self, x):
        self.added.append(x)

    async def flush(self):
        for x in self.added:
            if getattr(x, "id", None) is None:
                x.id = uuid.uuid4()

    async def execute(self, _q):
        e = self.existing
        return types.SimpleNamespace(scalar_one_or_none=lambda: e, scalars=lambda: types.SimpleNamespace(first=lambda: e))


def supplier(**kw):
    base = dict(id=uuid.uuid4(), tenant_id="t", name="Filmstudio", legal_form=None, address=None, vat_id=None, tax_id=None,
                commercial_register_number=None, employee_count=None, contact_name=None, email="a@b.de", iban=None,
                bic=None, bank_name=None, bank_data_verified=False, bank_data_verified_at=None, bank_data_verified_by=None,
                bank_data_entered_by=None, bank_data_entered_at=None)
    base.update(kw)
    return types.SimpleNamespace(**base)


async def main_async():
    check("IBAN normalisiert", sm.normalize_iban("de89 3704 0044 0532 0130 00"), "DE89370400440532013000")
    check("IBAN Pruefziffer falsch", err(sm.normalize_iban, "DE89370400440532013001"), 422)
    check("IBAN Unsinn", err(sm.normalize_iban, "12345"), 422)
    check("BIC gueltig", sm.normalize_bic("cobadeffxxx"), "COBADEFFXXX")
    check("BIC ungueltig", err(sm.normalize_bic, "COBA"), 422)
    check("BIC leer erlaubt", sm.normalize_bic(""), None)
    check("Maskierung", sm.mask_iban("DE89370400440532013000"), "DE89 **** 3000")

    s, db = supplier(), FakeDB()
    changed = await sm.set_bank_data(db, s, "DE89370400440532013000", "COBADEFFXXX", "Commerzbank", "u1")
    check("Eintragen setzt Eintrager, unbestaetigt", (changed, s.bank_data_entered_by, s.bank_data_verified), (True, "u1", False))
    check("Protokoll ohne volle IBAN", "0532013000" not in " ".join(str(vars(x)) for x in db.added), True)
    try:
        await sm.verify_bank_data(db, s, "u1")
        check("Eintrager kann nicht bestaetigen", "bestaetigt", 409)
    except HTTPException as e:
        check("Eintrager kann nicht bestaetigen", e.status_code, 409)
    await sm.verify_bank_data(db, s, "u2", "telefonisch")
    check("Zweite Person bestaetigt", (s.bank_data_verified, s.bank_data_verified_by), (True, "u2"))
    changed = await sm.set_bank_data(db, s, "DE02120300000000202051", None, "Commerzbank", "u2")
    check("Aenderung setzt Bestaetigung zurueck", (changed, s.bank_data_verified, s.bank_data_entered_by), (True, False, "u2"))
    legacy = supplier(iban="DE89370400440532013000")
    try:
        await sm.verify_bank_data(FakeDB(), legacy, "u9")
        check("Altbestand ohne Eintrager nicht bestaetigbar", "bestaetigt", 409)
    except HTTPException as e:
        check("Altbestand ohne Eintrager nicht bestaetigbar", e.status_code, 409)

    # Uebernahme aus dem Stammblatt
    existing = supplier(name="Filmstudio", vat_id=None, legal_form="AG")
    cand = types.SimpleNamespace(existing_supplier_id=existing.id, contact_email="a@b.de", company_name="Filmstudio",
                                 contact_name=None, service_match_note=None, public_address=None,
                                 stammblatt_json={"ust_id": {"value": "DE123456789", "status": "eingegangen", "source": "self_service_portal"},
                                                  "rechtsform": {"value": "GmbH", "status": "eingegangen"},
                                                  "mitarbeiterzahl": {"value": "ca. 25", "status": "eingegangen"},
                                                  "anschrift": {"value": None}})
    proj = types.SimpleNamespace(tenant_id="t", id=uuid.uuid4(), title="Imagefilm")
    res = await sm.transfer_on_award(FakeDB(existing), proj, cand, "u1")
    check("Leere Felder gefuellt", (existing.vat_id, existing.employee_count), ("DE123456789", 25))
    check("Abweichung nicht ueberschrieben", (existing.legal_form, [c["feld"] for c in res["conflicts"]]), ("AG", ["Rechtsform"]))
    check("Kein neuer Stammsatz", res["created"], False)


def main():
    asyncio.run(main_async())
    print(f"\n{'ALLE OK' if not FAILS else f'{FAILS} FEHLER'}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
