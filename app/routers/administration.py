"""
Zugang des angemeldeten Nutzers (Grundlage der Navigation) und
Mandanten-Administration: Nutzer, Rollen, Entscheidungsbefugnis, Einstellungen.

Rollen werden ausschliesslich hier vergeben und in access.py fuer jede Route
serverseitig geprueft. Admins koennen sich selbst nicht die letzte
Admin-Rolle entziehen (Aussperrschutz).
"""
import hashlib
import logging
import secrets
import uuid
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from access import (ROLE_LABELS, ROLES, Access, get_access, require_admin, require_platform_admin,
                    require_workspace, roles_of)
from database import get_db
from models_projects import Project, TenantModeChange
from models_v2 import Membership, MembershipRole, Tenant
from routers.auth import PasswordResetToken, User, hash_password_async

logger = logging.getLogger(__name__)
router = APIRouter()


def _field(field, message, status=422):
    return HTTPException(status, {"field": field, "message": message})


@router.get("/me/access")
async def my_access(access: Access = Depends(get_access), db: AsyncSession = Depends(get_db)):
    tenant = (await db.execute(select(Tenant).where(Tenant.id == access.tenant_id))).scalar_one_or_none()
    return {
        "user": {"id": str(access.user.id), "name": access.user.name, "email": access.user.email},
        "tenant": {"id": str(access.tenant_id), "company_name": tenant.company_name if tenant else None,
                   "live_mode": bool(tenant.live_mode) if tenant else False},
        "roles": sorted(access.roles), "role_labels": [ROLE_LABELS[r] for r in ROLES if r in access.roles],
        "can_decide": access.can_decide, "can_approve_messages": access.can_approve_messages,
        "areas": {"customer": True, "workspace": access.workspace, "procurement": access.procurement, "admin": access.admin},
        "platform_admin": bool(getattr(access.user, "is_admin", False)),
    }


def _member_dict(m: Membership, u: User, me_id) -> dict:
    roles = roles_of(m)
    return {"user_id": str(u.id), "name": u.name, "email": u.email, "active": u.is_active,
            "roles": sorted(roles), "role_labels": [ROLE_LABELS[r] for r in ROLES if r in roles],
            "can_decide": bool(m.can_decide), "is_me": u.id == me_id,
            "since": m.created_at.isoformat() if m.created_at else None}


async def _members(db: AsyncSession, tenant_id):
    return (await db.execute(select(Membership, User).join(User, User.id == Membership.user_id)
                             .where(Membership.tenant_id == tenant_id).order_by(User.name))).all()


@router.get("/admin/members")
async def list_members(access: Access = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    return [_member_dict(m, u, access.user.id) for m, u in await _members(db, access.tenant_id)]


@router.get("/members/procurement")
async def procurement_members(access: Access = Depends(require_workspace), db: AsyncSession = Depends(get_db)):
    """Auswahl fuer 'Verantwortlicher' im Arbeitsbereich."""
    return [{"user_id": str(u.id), "name": u.name or u.email} for m, u in await _members(db, access.tenant_id)
            if "procurement" in roles_of(m)]


class MemberPayload(BaseModel):
    email: Optional[str] = None
    name: Optional[str] = None
    roles: list[str] = ["customer"]
    can_decide: bool = False


def _clean_roles(roles: list[str]) -> list[str]:
    out = sorted({r for r in roles if r in ROLES})
    if not out:
        raise _field("roles", "Bitte mindestens eine Rolle wählen.")
    return out


async def _admins_left(db, tenant_id, excluding_user_id) -> int:
    return sum(1 for m, u in await _members(db, tenant_id) if u.id != excluding_user_id and "admin" in roles_of(m))


@router.post("/admin/members")
async def invite_member(payload: MemberPayload, access: Access = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    """Nutzer einladen: legt das Konto an (falls noch nicht vorhanden) und
    schickt einen Link zum Setzen des Passworts (72 Stunden gueltig)."""
    email = (payload.email or "").strip().lower()
    if "@" not in email or "." not in email.split("@")[-1]:
        raise _field("email", "Bitte eine gültige E-Mail-Adresse angeben.")
    roles = _clean_roles(payload.roles)
    user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if user:
        other = (await db.execute(select(Membership).where(Membership.user_id == user.id))).scalar_one_or_none()
        if other:
            raise _field("email", "Diese Person ist bereits einem Mandanten zugeordnet.", 409)
    else:
        user = User(name=(payload.name or "").strip() or email.split("@")[0], email=email, company_name=None,
                    password_hash=await hash_password_async(secrets.token_urlsafe(24)), is_admin=False, plan="free")
        db.add(user)
        await db.flush()
    db.add(Membership(tenant_id=access.tenant_id, user_id=user.id, role=MembershipRole.member,
                      roles_json=roles, can_decide=payload.can_decide))
    raw = secrets.token_urlsafe(32)
    db.add(PasswordResetToken(user_id=user.id, token_hash=hashlib.sha256(raw.encode()).hexdigest(),
                              expires_at=datetime.utcnow() + timedelta(hours=72)))
    tenant = (await db.execute(select(Tenant).where(Tenant.id == access.tenant_id))).scalar_one_or_none()
    await db.commit()
    sent = False
    try:
        from services.email_sender import send_negotiation_email
        body = (f"Guten Tag {user.name or ''},\n\n{access.user.name or access.user.email} hat Sie zu NegotiateX.ai eingeladen"
                f"{' (' + tenant.company_name + ')' if tenant and tenant.company_name else ''}.\n\n"
                f"Ihre Rolle(n): {', '.join(ROLE_LABELS[r] for r in roles)}"
                f"{' · mit Entscheidungsbefugnis' if payload.can_decide else ''}\n\n"
                f"Bitte legen Sie hier Ihr Passwort fest (Link 72 Stunden gültig):\n"
                f"https://negotiatex.ai/reset-password?token={raw}\n\n"
                "Anschließend melden Sie sich unter https://negotiatex.ai/login an.\n\nIhr NegotiateX-Team")
        sent = bool(send_negotiation_email(email, "Einladung zu NegotiateX.ai", body).get("sent"))
    except Exception:
        logger.exception("Einladungs-Mail fehlgeschlagen")
    return {"user_id": str(user.id), "email": email, "invitation_sent": sent}


@router.put("/admin/members/{user_id}")
async def update_member(user_id: str, payload: MemberPayload, access: Access = Depends(require_admin),
                        db: AsyncSession = Depends(get_db)):
    try:
        uid = uuid.UUID(user_id)
    except ValueError:
        raise HTTPException(404, "Nutzer nicht gefunden.")
    m = (await db.execute(select(Membership).where(Membership.user_id == uid, Membership.tenant_id == access.tenant_id))).scalar_one_or_none()
    if not m:
        raise HTTPException(404, "Nutzer nicht gefunden.")
    roles = _clean_roles(payload.roles)
    if "admin" not in roles and "admin" in roles_of(m) and await _admins_left(db, access.tenant_id, uid) == 0:
        raise _field("roles", "Mindestens eine Person muss Admin bleiben.")
    m.roles_json, m.can_decide = roles, payload.can_decide
    await db.commit()
    u = (await db.execute(select(User).where(User.id == uid))).scalar_one()
    return _member_dict(m, u, access.user.id)


@router.delete("/admin/members/{user_id}")
async def remove_member(user_id: str, access: Access = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    try:
        uid = uuid.UUID(user_id)
    except ValueError:
        raise HTTPException(404, "Nutzer nicht gefunden.")
    if uid == access.user.id:
        raise HTTPException(400, "Sie können sich nicht selbst entfernen.")
    m = (await db.execute(select(Membership).where(Membership.user_id == uid, Membership.tenant_id == access.tenant_id))).scalar_one_or_none()
    if not m:
        raise HTTPException(404, "Nutzer nicht gefunden.")
    await db.delete(m)
    await db.commit()
    return {"removed": True}


class SettingsPayload(BaseModel):
    company_name: Optional[str] = None
    success_fee_pct: Optional[str] = None


@router.get("/admin/settings")
async def get_settings(access: Access = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    t = (await db.execute(select(Tenant).where(Tenant.id == access.tenant_id))).scalar_one()
    return {"company_name": t.company_name, "success_fee_pct": str(t.success_fee_pct) if t.success_fee_pct is not None else None}


@router.put("/admin/settings")
async def put_settings(payload: SettingsPayload, access: Access = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    t = (await db.execute(select(Tenant).where(Tenant.id == access.tenant_id))).scalar_one()
    if payload.company_name is not None:
        if not payload.company_name.strip():
            raise _field("company_name", "Bitte einen Firmennamen angeben.")
        t.company_name = payload.company_name.strip()[:255]
    if payload.success_fee_pct is not None:
        raw = payload.success_fee_pct.strip().replace(",", ".")
        if raw == "":
            t.success_fee_pct = None
        else:
            try:
                v = Decimal(raw)
            except InvalidOperation:
                raise _field("success_fee_pct", "Bitte eine Zahl zwischen 0 und 100 angeben.")
            if not (Decimal("0") <= v <= Decimal("100")):
                raise _field("success_fee_pct", "Bitte eine Zahl zwischen 0 und 100 angeben.")
            t.success_fee_pct = v
    await db.commit()
    return await get_settings(access, db)


# ---------------------------------------------------------------------------
# NX-030: Test- und Produktivbetrieb
# ---------------------------------------------------------------------------

MIN_REASON = 10


class ModePayload(BaseModel):
    live: bool
    reason: str


class ProjectModePayload(BaseModel):
    force_test: bool
    reason: str


def _reason(raw: str) -> str:
    r = (raw or "").strip()
    if len(r) < MIN_REASON:
        raise _field("reason", f"Bitte eine Begründung angeben (mindestens {MIN_REASON} Zeichen).")
    return r[:2000]


def _change_dict(c: TenantModeChange) -> dict:
    return {"scope": c.scope, "project_id": str(c.project_id) if c.project_id else None, "live": c.live,
            "previous_live": c.previous_live, "reason": c.reason, "changed_by": c.changed_by,
            "changed_by_email": c.changed_by_email, "at": c.created_at.isoformat() if c.created_at else None}


async def _history(db: AsyncSession, tenant_id) -> list:
    rows = (await db.execute(select(TenantModeChange).where(TenantModeChange.tenant_id == tenant_id)
                             .order_by(TenantModeChange.created_at.desc()).limit(100))).scalars().all()
    return [_change_dict(c) for c in rows]


@router.get("/admin/operating-mode")
async def get_operating_mode(access: Access = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    """Betrieb des eigenen Mandanten und Protokoll. Umschalten kann nur der Plattform-Administrator."""
    t = (await db.execute(select(Tenant).where(Tenant.id == access.tenant_id))).scalar_one()
    return {"live_mode": bool(t.live_mode), "history": await _history(db, t.id)}


@router.get("/platform/tenants")
async def platform_tenants(user=Depends(require_platform_admin), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(Tenant).order_by(Tenant.company_name))).scalars().all()
    return [{"id": str(t.id), "company_name": t.company_name, "live_mode": bool(t.live_mode)} for t in rows]


@router.post("/platform/tenants/{tenant_id}/operating-mode")
async def set_operating_mode(tenant_id: str, payload: ModePayload, user=Depends(require_platform_admin),
                             db: AsyncSession = Depends(get_db)):
    """Mandanten zwischen Test- und Produktivbetrieb umschalten. Nur Plattform-Administrator, mit Begruendung,
    unveraenderlich protokolliert. Bereits erzeugte Entwuerfe behalten ihren Text; im Testbetrieb verweigert
    der Versand Entwuerfe ohne Testkennzeichen (services/operating_mode.assert_send_allowed)."""
    reason = _reason(payload.reason)
    try:
        tid = uuid.UUID(tenant_id)
    except ValueError:
        raise HTTPException(404, "Mandant nicht gefunden.")
    t = (await db.execute(select(Tenant).where(Tenant.id == tid).with_for_update())).scalar_one_or_none()
    if t is None:
        raise HTTPException(404, "Mandant nicht gefunden.")
    previous = bool(t.live_mode)
    if previous == payload.live:
        raise HTTPException(409, "Der Mandant steht bereits im " + ("Produktivbetrieb." if previous else "Testbetrieb."))
    t.live_mode = payload.live
    db.add(TenantModeChange(tenant_id=t.id, scope="tenant", live=payload.live, previous_live=previous,
                            reason=reason, changed_by=str(user.id), changed_by_email=user.email))
    await db.commit()
    logger.warning("NX-030: Mandant %s (%s) auf %s umgeschaltet durch %s", t.id, t.company_name,
                   "Produktivbetrieb" if payload.live else "Testbetrieb", user.id)
    return {"id": str(t.id), "company_name": t.company_name, "live_mode": bool(t.live_mode),
            "history": await _history(db, t.id)}


@router.post("/projects/{project_id}/operating-mode")
async def set_project_mode(project_id: str, payload: ProjectModePayload, access: Access = Depends(get_access),
                           db: AsyncSession = Depends(get_db)):
    """Einzelnes Vorhaben auf Test festsetzen oder die Festsetzung aufheben (dann gilt der Betrieb des
    Mandanten). Mandanten-Admin oder Entscheider; protokolliert."""
    if not (access.admin or access.can_decide):
        raise HTTPException(403, "Nur Administratoren oder entscheidungsbefugte Nutzer können den Betrieb eines Vorhabens ändern.")
    reason = _reason(payload.reason)
    try:
        pid = uuid.UUID(project_id)
    except ValueError:
        raise HTTPException(404, "Vorhaben nicht gefunden.")
    p = (await db.execute(select(Project).where(Project.id == pid, Project.tenant_id == access.tenant_id)
                          .with_for_update())).scalar_one_or_none()
    if p is None:
        raise HTTPException(404, "Vorhaben nicht gefunden.")
    previous = bool(p.force_test)
    if previous == payload.force_test:
        raise HTTPException(409, "Das Vorhaben ist bereits so eingestellt.")
    p.force_test = payload.force_test
    db.add(TenantModeChange(tenant_id=access.tenant_id, project_id=p.id, scope="project", live=not payload.force_test,
                            previous_live=not previous, reason=reason, changed_by=str(access.user.id),
                            changed_by_email=access.user.email))
    await db.commit()
    t = (await db.execute(select(Tenant).where(Tenant.id == access.tenant_id))).scalar_one()
    return {"project_id": str(p.id), "force_test": bool(p.force_test),
            "effective_live": bool(t.live_mode) and not p.force_test}
