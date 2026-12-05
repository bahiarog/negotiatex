"""Akzeptanztest NX-030: Test- und Produktivbetrieb.

Ohne Datenbank, ohne Mailversand, ohne KI. Im Backend-Container aufrufen:
    docker exec -w /app -e PYTHONPATH=/app -e ANTHROPIC_API_KEY= negotiatex-backend python app/tests/operating_mode_acceptance.py
(den Gesamtablauf mit Datenbank prueft ops/e2e_promise.py, Abschnitt "Betrieb")
"""
import asyncio
import os
import sys
import types
from decimal import Decimal

os.environ["ANTHROPIC_API_KEY"] = ""  # Vorlagentexte statt KI
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from fastapi import HTTPException  # noqa: E402

from services import operating_mode as om  # noqa: E402

FAILS = 0


def check(name, got, want):
    global FAILS
    ok = got == want
    FAILS += not ok
    print(("ok   " if ok else "FEHL ") + name + " -> " + repr(got)[:120] + ("" if ok else f"  (erwartet {want!r})"))


class FakeResult:
    def __init__(self, v):
        self.v = v

    def scalar_one_or_none(self):
        return self.v

    def scalars(self):
        return types.SimpleNamespace(first=lambda: self.v)


class FakeDB:
    """Erste Abfrage: tenants.live_mode, zweite: Vorhaben (falls gefragt)."""
    def __init__(self, live, project=None):
        self.answers = [live, project]
        self.calls = 0

    async def execute(self, _q):
        v = self.answers[min(self.calls, 1)]
        self.calls += 1
        return FakeResult(v)


async def scenarios():
    check("Mandant ohne Eintrag -> Test", await om.is_live(FakeDB(None), "t"), False)
    check("Mandant Test -> Test", await om.is_live(FakeDB(False), "t"), False)
    check("Mandant produktiv -> produktiv", await om.is_live(FakeDB(True), "t"), True)
    forced = types.SimpleNamespace(force_test=True)
    check("Mandant produktiv, Vorhaben auf Test -> Test", await om.is_live(FakeDB(True), "t", project=forced), False)
    check("Mandant produktiv, Vorhaben per Suchauftrag auf Test -> Test",
          await om.is_live(FakeDB(True, forced), "t", sourcing_request_id="s"), False)
    check("Mandant Test, Vorhaben nicht festgesetzt -> Test",
          await om.is_live(FakeDB(False, types.SimpleNamespace(force_test=False)), "t", sourcing_request_id="s"), False)
    check("kein Mandant -> Test", await om.is_live(FakeDB(True), None), False)

    # Versandsperre
    try:
        await om.assert_send_allowed(FakeDB(False), "t", "Anfrage: Film / 1234", "Guten Tag ...")
        check("Test: Entwurf ohne Kennzeichen gesperrt", "durchgelassen", 409)
    except HTTPException as e:
        check("Test: Entwurf ohne Kennzeichen gesperrt", e.status_code, 409)
    await om.assert_send_allowed(FakeDB(False), "t", "[TEST – ]Anfrage", "x")
    check("Test: Entwurf mit Betreffkennzeichen erlaubt", True, True)
    await om.assert_send_allowed(FakeDB(False), "t", "Anfrage", "...\nTestlauf, keine Beauftragung.")
    check("Test: Entwurf mit Testhinweis im Text erlaubt", True, True)
    await om.assert_send_allowed(FakeDB(True), "t", "[TEST – ]Anfrage", "Testlauf")
    check("Produktiv: alter Testentwurf erlaubt (unschaedlich)", True, True)


def texts():
    check("Praefix Test", om.prefix(False), "[TEST – ]")
    check("Praefix produktiv", om.prefix(True), "")
    check("Hinweis produktiv leer", om.note(True), "")
    check("mark_subject Test", om.mark_subject("Vertragsentwurf (Version 2)", False), "[TEST – ]Vertragsentwurf (Version 2)")
    check("mark_subject doppelt vermieden", om.mark_subject("[TEST – ]Zusage", False), "[TEST – ]Zusage")
    check("mark_subject produktiv", om.mark_subject("Zusage", True), "Zusage")
    check("mark_subject leer", om.mark_subject(None, False), "[TEST – ]")
    check("with_note ergaenzt", om.with_note("Gruesse", False), "Gruesse\nTestlauf, keine Beauftragung.")
    check("with_note nicht doppelt", om.with_note("x\nTestlauf, keine Beauftragung.", False), "x\nTestlauf, keine Beauftragung.")
    check("kein Kennzeichen: 'TESTAT' im Betreff", om.has_test_marker("TESTAT Pruefung", ""), False)
    check("kein Kennzeichen: 'Testlauf' frei im Text", om.has_test_marker("Anfrage", "Ihr Testlauf war gut"), False)
    check("strip_marker", (om.strip_marker("TEST – Rueckfrage"), om.strip_marker("[TEST – ]Zusage"), om.strip_marker("Zusage")),
          ("Rueckfrage", "Zusage", "Zusage"))
    check("with_note produktiv", om.with_note("Gruesse", True), "Gruesse")
    check("Kennzeichen NDA-Betreff", om.has_test_marker("[TEST] NDA-Entwurf", "Vertragstext"), True)
    check("Kennzeichen Verhandlung", om.has_test_marker("TEST – Rueckfrage", ""), True)
    check("kein Kennzeichen", om.has_test_marker("Zusage: Film", "Gruesse"), False)

    # Erstanfrage aus dem Vorhaben
    from routers.projects import _first_contact
    p = types.SimpleNamespace(description="Imagefilm", title="Film", needed_by=None, service_type="Video")
    cand = types.SimpleNamespace(id="12345678-aaaa", contact_name=None)
    s, b = _first_contact(p, cand, False)
    check("Erstanfrage Test: Betreff", s.startswith("[TEST – ]Anfrage"), True)
    check("Erstanfrage Test: Hinweis", b.endswith("Beschaffungskoordination.\nTestlauf, keine Beauftragung."), True)
    s, b = _first_contact(p, cand, True)
    check("Erstanfrage produktiv: Betreff", s.startswith("Anfrage: Film"), True)
    check("Erstanfrage produktiv: kein Testlauf", "Testlauf" in b or "TEST" in s, False)
    check("Erstanfrage produktiv: Signatur", b.endswith("Beschaffungskoordination."), True)

    # Verhandlung (Vorlage ohne KI)
    from routers.negotiation import _render_email_text, _system_prompt
    case = types.SimpleNamespace(title="Imagefilm")
    st = types.SimpleNamespace(starting_price_net=Decimal("10000"), scope_text="Film", usage_rights_text="2 Jahre",
                               delivery_date="31.12.", max_rounds=2, currency="EUR")
    s, b = _render_email_text(case, st, 1, Decimal("8500"), None, False)
    check("Verhandlung Test: Kennzeichen", (s.startswith("TEST"), b.endswith("Testlauf, keine Beauftragung.")), (True, True))
    s, b = _render_email_text(case, st, 2, Decimal("9000"), Decimal("9500"), True)
    check("Verhandlung produktiv: ohne Testlauf", ("TEST" in s, "Testlauf" in b), (False, False))
    check("Verhandlung produktiv: Preis drin", "9.000" in b, True)
    # NX-038: deutsches Betragsformat; Datumsangaben loesen keine Formatwarnung aus
    from routers.negotiation import _post_render_check
    st2 = types.SimpleNamespace(starting_price_net=Decimal("10000.0000"), scope_text="Film", usage_rights_text="bis 31.12.2027",
                                delivery_date="15.01.2027", max_rounds=2, currency="EUR", round1_price_net=Decimal("8500.0000"),
                                round2_price_net=Decimal("9000.0000"), price_cap_net=Decimal("9500.0000"))
    s, b = _render_email_text(case, st2, 1, Decimal("8500.0000"), None, True)
    check("Betrag als 8.500,00 und 10.000,00", ("8.500,00" in b, "10.000,00" in b), (True, True))
    check("Vorlage mit Datum 15.01.2027 ohne Formatwarnung", _post_render_check(b, Decimal("8500.0000"), st2), [])
    check("Rohformat wird erkannt", any("technischen Format" in x for x in
                                         _post_render_check("Preis 8500.0000 EUR, Termin 15.01.2027", Decimal("8500.0000"), st2)), True)
    check("KI-Anweisung Test", "Testlauf, keine Beauftragung." in _system_prompt(False), True)
    check("KI-Anweisung produktiv", ("Testlauf" in _system_prompt(True), "{" in _system_prompt(True)), (False, False))


def main():
    texts()
    asyncio.run(scenarios())
    print(f"\n{'ALLE OK' if not FAILS else f'{FAILS} FEHLER'}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
