"""
NX-030: Testbetrieb oder Produktivbetrieb.

Jeder Mandant steht standardmaessig im Testbetrieb (tenants.live_mode = false). Dann tragen alle
Mails an Dienstleister den Betreffzusatz "[TEST – ]" und den Hinweis "Testlauf, keine Beauftragung."
Den Produktivbetrieb schaltet nur ein Plattform-Administrator frei, mit Begruendung; jede Aenderung
steht unveraenderlich in tenant_mode_changes (siehe migrations/operating_mode.sql).

Ein einzelnes Vorhaben kann zusaetzlich auf Test festgesetzt werden (projects.force_test). Die
umgekehrte Richtung gibt es nicht: ein Vorhaben ist nie produktiv, wenn der Mandant es nicht ist.

Massgeblich ist der Betrieb beim ENTWURF (der Text wird so erzeugt). Beim VERSAND prueft
assert_send_allowed() zusaetzlich: Steht der Vorgang inzwischen im Testbetrieb, geht ein Entwurf
ohne Testkennzeichen nicht hinaus. Die umgekehrte Richtung (Testentwurf im Produktivbetrieb) ist
unschaedlich und bleibt erlaubt.
"""
from fastapi import HTTPException
from sqlalchemy import String, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from models_projects import Project
from models_v2 import Tenant

TEST_PREFIX = "[TEST – ]"
TEST_NOTE = "Testlauf, keine Beauftragung."


async def tenant_live(db: AsyncSession, tenant_id) -> bool:
    if tenant_id is None:
        return False
    live = (await db.execute(select(Tenant.live_mode).where(Tenant.id == tenant_id))).scalar_one_or_none()
    return bool(live)


async def _project_for(db: AsyncSession, tenant_id, *, sourcing_request_id=None, case_id=None):
    q = select(Project).where(Project.tenant_id == tenant_id)
    if sourcing_request_id is not None:
        q = q.where(Project.sourcing_request_id == sourcing_request_id)
    elif case_id is not None:
        q = q.where(cast(Project.negotiations_json, String).like(f"%{case_id}%"))
    else:
        return None
    return (await db.execute(q)).scalars().first()


async def is_live(db: AsyncSession, tenant_id, *, project=None, sourcing_request_id=None, case_id=None) -> bool:
    """Produktivbetrieb nur, wenn der Mandant produktiv ist und das zugehoerige Vorhaben (falls
    ermittelbar) nicht auf Test festgesetzt ist. Im Zweifel Testbetrieb."""
    if not await tenant_live(db, tenant_id):
        return False
    if project is None and (sourcing_request_id is not None or case_id is not None):
        project = await _project_for(db, tenant_id, sourcing_request_id=sourcing_request_id, case_id=case_id)
    return not (project is not None and bool(getattr(project, "force_test", False)))


def prefix(live: bool) -> str:
    return "" if live else TEST_PREFIX


def note(live: bool) -> str:
    return "" if live else TEST_NOTE


def with_note(body: str, live: bool) -> str:
    """Testhinweis ans Ende setzen, falls er fehlt (z. B. wenn die KI ihn weggelassen hat)."""
    if live or TEST_NOTE in (body or ""):
        return body
    return (body or "").rstrip() + "\n" + TEST_NOTE


def mark_subject(subject: str | None, live: bool) -> str:
    """Betreff eines frei formulierten oder systemseitigen Entwurfs im Testbetrieb kennzeichnen."""
    s = subject or ""
    if live or has_test_marker(s, None):
        return s
    return TEST_PREFIX + s


_MARKER_PREFIXES = ("[TEST – ]", "[TEST] ", "TEST – ")


def has_test_marker(subject: str | None, body: str | None) -> bool:
    """Testkennzeichen: fester Betreffpraefix oder der feste Hinweissatz im Text (nicht jedes Vorkommen
    von "Test"/"Testlauf", damit frei formulierte Texte die Sperre nicht zufaellig aushebeln)."""
    s = subject or ""
    return s.startswith(_MARKER_PREFIXES) or TEST_NOTE in (body or "")


def strip_marker(subject: str | None) -> str:
    s = subject or ""
    for p in _MARKER_PREFIXES:
        if s.startswith(p):
            return s[len(p):]
    return s


async def assert_send_allowed(db: AsyncSession, tenant_id, subject, body, **scope) -> None:
    """Letzte Pruefung vor dem Versand an einen Dienstleister (scope: project, sourcing_request_id
    oder case_id). Im Testbetrieb muss die Mail als Test erkennbar sein."""
    if await is_live(db, tenant_id, **scope):
        return
    if not has_test_marker(subject, body):
        raise HTTPException(409, "Dieser Vorgang steht im Testbetrieb, der Entwurf traegt aber kein Testkennzeichen. "
                                 "Versand verweigert. Bitte den Entwurf verwerfen und neu erzeugen.")
