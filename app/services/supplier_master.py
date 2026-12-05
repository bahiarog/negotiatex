"""
NX-035: Stammdaten nach Zuschlag in den Lieferantenstamm uebernehmen; Bankdaten im Vier-Augen-Prinzip.

* Beim Zuschlag werden die Stammblatt-Angaben des beauftragten Dienstleisters in den Lieferantenstamm
  (suppliers_v2) uebernommen. Leere Felder werden gefuellt; weicht ein vorhandener Wert ab, wird er NICHT
  ueberschrieben, sondern als Abweichung zur Pruefung gemeldet.
* Bankdaten: Wer IBAN/BIC eintraegt oder aendert, kann sie nicht selbst bestaetigen. Jede Aenderung setzt die
  Bestaetigung zurueck. Die IBAN wird auf Pruefziffer (ISO 13616, Modulo 97) geprueft.
* Jeder Schritt steht in supplier_master_events (fuer die Anwendung nur anlegbar, nicht aenderbar);
  die IBAN dort nur maskiert.
"""
import re
from datetime import datetime
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models_projects import SupplierMasterEvent
from models_v2 import SupplierV2

# Stammblatt-Feld -> Spalte im Lieferantenstamm
FIELD_MAP = {
    "firmenname": "name",
    "rechtsform": "legal_form",
    "anschrift": "address",
    "ust_id": "vat_id",
    "steuernummer": "tax_id",
    "handelsregisternummer": "commercial_register_number",
    "mitarbeiterzahl": "employee_count",
    "ansprechpartner_angebot": "contact_name",
}
LABELS = {"name": "Firmenname", "legal_form": "Rechtsform", "address": "Anschrift", "vat_id": "USt-IdNr.",
          "tax_id": "Steuernummer", "commercial_register_number": "Handelsregisternummer",
          "employee_count": "Mitarbeiterzahl", "contact_name": "Ansprechpartner", "email": "E-Mail"}


def _field(field, message, status=422):
    return HTTPException(status, {"field": field, "message": message})


def mask_iban(iban: Optional[str]) -> Optional[str]:
    if not iban:
        return None
    return iban[:4] + " **** " + iban[-4:] if len(iban) > 8 else "****"


def normalize_iban(raw: str) -> str:
    iban = re.sub(r"\s+", "", raw or "").upper()
    if not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}", iban):
        raise _field("iban", "Bitte eine gültige IBAN angeben.")
    num = "".join(str(int(c, 36)) for c in iban[4:] + iban[:4])
    if int(num) % 97 != 1:
        raise _field("iban", "Die IBAN ist ungültig (Prüfziffer stimmt nicht).")
    return iban


def normalize_bic(raw: Optional[str]) -> Optional[str]:
    bic = re.sub(r"\s+", "", raw or "").upper()
    if not bic:
        return None
    if not re.fullmatch(r"[A-Z]{6}[A-Z0-9]{2}([A-Z0-9]{3})?", bic):
        raise _field("bic", "Bitte eine gültige BIC angeben (8 oder 11 Zeichen).")
    return bic


def _log(db, tenant_id, supplier_id, action, actor, project_id=None, field=None, old=None, new=None, note=None):
    db.add(SupplierMasterEvent(tenant_id=tenant_id, supplier_id=supplier_id, project_id=project_id, action=action,
                               field=field, old_value=None if old is None else str(old)[:500],
                               new_value=None if new is None else str(new)[:500], note=note, actor=str(actor)))


def _value(sb: dict, key: str):
    v = (sb.get(key) or {}).get("value") if isinstance(sb.get(key), dict) else None
    return (str(v).strip() or None) if v is not None else None


async def transfer_on_award(db: AsyncSession, p, cand, actor: str) -> dict:
    """Stammdaten des beauftragten Dienstleisters uebernehmen. Rueckgabe: supplier_id, gefuellte Felder,
    Abweichungen."""
    tid = p.tenant_id
    supplier = None
    if cand.existing_supplier_id:
        supplier = (await db.execute(select(SupplierV2).where(SupplierV2.id == cand.existing_supplier_id,
                                                              SupplierV2.tenant_id == tid))).scalar_one_or_none()
    if supplier is None and cand.contact_email:
        supplier = (await db.execute(select(SupplierV2).where(
            SupplierV2.tenant_id == tid, func.lower(SupplierV2.email) == cand.contact_email.lower()))).scalars().first()
    created = supplier is None
    if created:
        supplier = SupplierV2(tenant_id=tid, name=cand.company_name, email=cand.contact_email,
                              contact_name=cand.contact_name, category=(cand.service_match_note or "")[:100] or None,
                              address=getattr(cand, "public_address", None))
        db.add(supplier)
        await db.flush()
        _log(db, tid, supplier.id, "created", actor, p.id, note=f"Aus Zuschlag im Vorhaben „{p.title}“")
    cand.existing_supplier_id = supplier.id

    sb = cand.stammblatt_json or {}
    filled, conflicts = [], []
    for key, col in FIELD_MAP.items():
        new = _value(sb, key)
        if new is None:
            continue
        if col == "employee_count":
            digits = re.sub(r"[^\d]", "", new)
            if not digits:
                continue
            new = int(digits)
        old = getattr(supplier, col)
        if old in (None, ""):
            setattr(supplier, col, new)
            filled.append(LABELS[col])
            _log(db, tid, supplier.id, "field_filled", actor, p.id, col, None, new,
                 note=f"Quelle: Stammblatt ({(sb.get(key) or {}).get('source') or 'unbekannt'}, "
                      f"Status {(sb.get(key) or {}).get('status') or 'unbekannt'})")
        elif str(old).strip() != str(new).strip():
            conflicts.append({"feld": LABELS[col], "im_stamm": str(old), "im_stammblatt": str(new)})
            _log(db, tid, supplier.id, "field_conflict", actor, p.id, col, old, new,
                 note="Nicht überschrieben – bitte prüfen")
    return {"supplier_id": str(supplier.id), "created": created, "filled": filled, "conflicts": conflicts}


async def set_bank_data(db: AsyncSession, supplier: SupplierV2, iban: str, bic: Optional[str], bank_name: Optional[str],
                        actor: str, project_id=None) -> bool:
    """Bankdaten eintragen/aendern. Jede Aenderung setzt die Bestaetigung zurueck. Rueckgabe: geaendert?"""
    iban_n, bic_n = normalize_iban(iban), normalize_bic(bic)
    bank_name = (bank_name or "").strip()[:255] or None
    changed = iban_n != supplier.iban or (bic_n or None) != (supplier.bic or None)
    if not changed and bank_name == supplier.bank_name:
        return False
    old_mask = mask_iban(supplier.iban)
    supplier.iban, supplier.bic, supplier.bank_name = iban_n, bic_n, bank_name
    if changed:
        supplier.bank_data_verified = False
        supplier.bank_data_verified_at = None
        supplier.bank_data_verified_by = None
        supplier.bank_data_entered_by = str(actor)
        supplier.bank_data_entered_at = datetime.utcnow()
    _log(db, supplier.tenant_id, supplier.id, "bank_changed" if changed else "bank_name_changed", actor, project_id,
         "iban", old_mask, mask_iban(iban_n),
         note="Bestätigung zurückgesetzt – zweite Person muss prüfen" if changed else None)
    return changed


async def verify_bank_data(db: AsyncSession, supplier: SupplierV2, actor: str, note: Optional[str] = None,
                           project_id=None) -> None:
    """Vier-Augen-Pruefung: nicht durch die Person, die die Bankdaten eingetragen hat."""
    if not supplier.iban:
        raise HTTPException(400, "Keine Bankdaten hinterlegt – nichts zu bestätigen.")
    if supplier.bank_data_verified:
        raise HTTPException(409, "Die Bankdaten sind bereits bestätigt.")
    if not supplier.bank_data_entered_by:
        # Altbestand ohne Eintrager: muss neu eingetragen werden, sonst ist das Vier-Augen-Prinzip nicht belegbar
        raise HTTPException(409, "Für diese Bankdaten ist nicht dokumentiert, wer sie eingetragen hat. "
                                 "Bitte die Bankdaten neu eintragen; danach bestätigt eine zweite Person.")
    if str(supplier.bank_data_entered_by) == str(actor):
        raise HTTPException(409, "Vier-Augen-Prinzip: Bankdaten muss eine andere Person bestätigen als die, "
                                 "die sie eingetragen hat.")
    supplier.bank_data_verified = True
    supplier.bank_data_verified_at = datetime.utcnow()
    supplier.bank_data_verified_by = str(actor)
    _log(db, supplier.tenant_id, supplier.id, "bank_verified", actor, project_id, "iban", None, mask_iban(supplier.iban),
         note=(note or "").strip()[:500] or None)


def supplier_dict(s: SupplierV2) -> dict:
    return {"id": str(s.id), "name": s.name, "legal_form": s.legal_form, "address": s.address, "vat_id": s.vat_id,
            "tax_id": s.tax_id, "commercial_register_number": s.commercial_register_number,
            "employee_count": s.employee_count, "contact_name": s.contact_name, "email": s.email,
            "iban_masked": mask_iban(s.iban), "bic": s.bic, "bank_name": s.bank_name,
            "bank_data_verified": bool(s.bank_data_verified),
            "bank_data_verified_at": s.bank_data_verified_at.isoformat() if s.bank_data_verified_at else None,
            "bank_data_entered_by": s.bank_data_entered_by, "bank_data_verified_by": s.bank_data_verified_by}
