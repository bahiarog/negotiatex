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


# Spaltenlaengen im Lieferantenstamm (Werte aus dem oeffentlichen Formular werden darauf begrenzt)
MAX_LEN = {"name": 255, "legal_form": 50, "vat_id": 50, "tax_id": 100, "commercial_register_number": 100,
           "contact_name": 255}
MAX_EMPLOYEES = 10_000_000


def _employees(text: str) -> Optional[int]:
    """Erste Zahl im Text ('ca. 25', '10-20' -> 10, '1.200' -> 1200); unplausible Werte -> None."""
    m = re.search(r"\d[\d.\s]*", text or "")
    if not m:
        return None
    n = int(re.sub(r"[.\s]", "", m.group(0)) or 0)
    return n if 0 < n <= MAX_EMPLOYEES else None


def _fit(col: str, value):
    if isinstance(value, str) and col in MAX_LEN:
        return value[:MAX_LEN[col]]
    return value


async def transfer_on_award(db: AsyncSession, p, cand, actor: str) -> dict:
    """Stammdaten des beauftragten Dienstleisters uebernehmen. Rueckgabe: supplier_id, gefuellte Felder,
    Abweichungen. Werte aus dem Stammblatt werden auf die Spaltenlaengen begrenzt."""
    tid = p.tenant_id
    sb = cand.stammblatt_json or {}
    supplier = None
    if cand.existing_supplier_id:
        supplier = (await db.execute(select(SupplierV2).where(SupplierV2.id == cand.existing_supplier_id,
                                                              SupplierV2.tenant_id == tid))).scalar_one_or_none()
    if supplier is None and cand.contact_email:
        supplier = (await db.execute(select(SupplierV2).where(
            SupplierV2.tenant_id == tid, func.lower(SupplierV2.email) == cand.contact_email.lower())
            .order_by(SupplierV2.created_at))).scalars().first()
    created = supplier is None
    if created:
        # Neuer Stammsatz: Firmenname aus dem Stammblatt, falls angegeben (sonst wie im Vorhaben)
        supplier = SupplierV2(tenant_id=tid, name=_fit("name", _value(sb, "firmenname") or cand.company_name),
                              email=cand.contact_email, contact_name=_fit("contact_name", cand.contact_name),
                              category=(cand.service_match_note or "")[:100] or None,
                              address=getattr(cand, "public_address", None))
        db.add(supplier)
        await db.flush()
        _log(db, tid, supplier.id, "created", actor, p.id, note=f"Aus Zuschlag im Vorhaben „{p.title}“")
    cand.existing_supplier_id = supplier.id

    filled, conflicts = [], []
    for key, col in FIELD_MAP.items():
        new = _value(sb, key)
        if new is None:
            continue
        if col == "employee_count":
            new = _employees(new)
            if new is None:
                continue
        new = _fit(col, new)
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


def _editors(s) -> list:
    return [str(x) for x in (getattr(s, "bank_data_editors", None) or [])]


async def set_bank_data(db: AsyncSession, supplier: SupplierV2, iban: str, bic: Optional[str], bank_name: Optional[str],
                        actor: str, project_id=None) -> bool:
    """Bankdaten eintragen/aendern. Jede Aenderung an IBAN oder BIC setzt die Bestaetigung zurueck; alle, die seit
    der letzten Bestaetigung geaendert haben, sind von der Bestaetigung ausgeschlossen. Rueckgabe: geaendert?"""
    iban_n, bic_n = normalize_iban(iban), normalize_bic(bic)
    bank_name = (bank_name or "").strip()[:255] or None
    changed = iban_n != supplier.iban or (bic_n or None) != (supplier.bic or None)
    # Altbestand ohne dokumentierte Eintragung: erneutes Eintragen derselben Daten zaehlt als Eintragung
    reentry = not changed and not supplier.bank_data_entered_by and not supplier.bank_data_verified
    if not changed and not reentry and bank_name == supplier.bank_name:
        return False
    old_mask = mask_iban(supplier.iban)
    supplier.iban, supplier.bic, supplier.bank_name = iban_n, bic_n, bank_name
    if changed or reentry:
        editors = [] if supplier.bank_data_verified else _editors(supplier)
        supplier.bank_data_editors = sorted(set(editors + [str(actor)]))
        supplier.bank_data_verified = False
        supplier.bank_data_verified_at = None
        supplier.bank_data_verified_by = None
        supplier.bank_data_entered_by = str(actor)
        supplier.bank_data_entered_at = datetime.utcnow()
    action = "bank_changed" if changed else ("bank_reentered" if reentry else "bank_name_changed")
    _log(db, supplier.tenant_id, supplier.id, action, actor, project_id, "iban", old_mask, mask_iban(iban_n),
         note="Bestätigung zurückgesetzt – eine andere Person muss prüfen" if (changed or reentry) else None)
    return changed or reentry


async def verify_bank_data(db: AsyncSession, supplier: SupplierV2, actor: str, note: Optional[str] = None,
                           project_id=None, expected_iban_masked: Optional[str] = None,
                           expected_entered_at: Optional[str] = None) -> None:
    """Vier-Augen-Pruefung: nicht durch eine Person, die seit der letzten Bestaetigung IBAN/BIC eingetragen oder
    geaendert hat. Die Bestaetigung ist an den angezeigten Stand gebunden (expected_*); der Datensatz wird dafuer
    gesperrt (SELECT ... FOR UPDATE), damit eine gleichzeitige Aenderung nicht mitbestaetigt wird."""
    await db.refresh(supplier, with_for_update=True)
    if not supplier.iban:
        raise HTTPException(400, "Keine Bankdaten hinterlegt – nichts zu bestätigen.")
    if supplier.bank_data_verified:
        raise HTTPException(409, "Die Bankdaten sind bereits bestätigt.")
    current_at = supplier.bank_data_entered_at.isoformat() if supplier.bank_data_entered_at else None
    if (expected_iban_masked is not None and expected_iban_masked != mask_iban(supplier.iban)) or \
            (expected_entered_at is not None and expected_entered_at != current_at):
        raise HTTPException(409, "Die Bankdaten wurden inzwischen geändert. Bitte die Ansicht neu laden und erneut prüfen.")
    if not supplier.bank_data_entered_by:
        raise HTTPException(409, "Für diese Bankdaten ist nicht dokumentiert, wer sie eingetragen hat. "
                                 "Bitte die Bankdaten neu eintragen; danach bestätigt eine andere Person.")
    if str(actor) in _editors(supplier) or str(supplier.bank_data_entered_by) == str(actor):
        raise HTTPException(409, "Vier-Augen-Prinzip: Bankdaten muss eine andere Person bestätigen als die, "
                                 "die sie eingetragen oder geändert hat.")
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
            "bank_data_entered_at": s.bank_data_entered_at.isoformat() if s.bank_data_entered_at else None,
            "bank_data_entered_by": s.bank_data_entered_by, "bank_data_verified_by": s.bank_data_verified_by}
