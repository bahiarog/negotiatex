"""Akzeptanztest NX-100: Passwort-Hash, Versuchslimit, CORS.

Im Backend-Container aufrufen (nutzt die echte App ohne Lifespan, liest nur; Login-Versuche mit einer
nicht existierenden Adresse unter example.invalid und einer Test-IP aus 203.0.113.0/24; die Zaehler in
Redis laufen nach 15 Minuten bzw. 1 Stunde ab und werden am Ende geloescht):
    docker exec -w /app -e PYTHONPATH=/app negotiatex-backend python tests/auth_security_acceptance.py
"""
import asyncio
import hashlib
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import httpx  # noqa: E402

from routers import auth  # noqa: E402

FAILS = 0


def check(name, got, want):
    global FAILS
    ok = got == want
    FAILS += not ok
    print(("ok   " if ok else "FEHL ") + name + " -> " + repr(got)[:120] + ("" if ok else f"  (erwartet {want!r})"))


def hashing():
    h1, h2 = auth.hash_password("Geheim123!"), auth.hash_password("Geheim123!")
    check("Neues Format mit Praefix", h1.startswith("pbkdf2_sha256$600000$"), True)
    check("Eigenes Salt je Hash", h1 != h2, True)
    check("Richtiges Passwort", auth.verify_password("Geheim123!", h1), True)
    check("Falsches Passwort", auth.verify_password("geheim123!", h1), False)
    legacy = hashlib.pbkdf2_hmac('sha256', b"Alt-Passwort1", auth.SECRET.encode(), 100000).hex()
    check("Altbestand wird erkannt", auth.verify_password("Alt-Passwort1", legacy), True)
    check("Altbestand falsches Passwort", auth.verify_password("x", legacy), False)
    check("Altbestand braucht Umstellung", auth.needs_rehash(legacy), True)
    check("Neues Format braucht keine", auth.needs_rehash(h1), False)
    check("Kaputter Hash", auth.verify_password("x", "pbkdf2_sha256$abc$zz$yy"), False)
    check("Kein Hash", auth.verify_password("x", None), False)
    bad = "a" + chr(0xD800)  # einzelnes Surrogat, wie es per JSON ankommen kann
    check("Ungueltiges Unicode im Passwort -> kein Absturz", auth.verify_password(bad, h1), False)
    check("Ungueltiges Unicode, Altbestand -> kein Absturz", auth.verify_password(bad, legacy), False)
    t0 = time.time(); auth.verify_password("x", legacy); t_legacy = time.time() - t0  # noqa: E702
    t0 = time.time(); auth.verify_password("x", h1); t_new = time.time() - t0  # noqa: E702
    check("Altbestand und neues Format etwa gleich schnell", 0.6 < t_legacy / t_new < 1.6, True)
    import jwt
    tok = jwt.decode(auth.make_token("u", "a@b.c", False), auth.SECRET, algorithms=["HS256"])
    check("Token-Laufzeit 7 Tage", round((tok["exp"] - tok["iat"]) / 86400), 7)


async def limits():
    from main import app
    import ratelimit
    email = f"nx100-test-{int(time.time())}@example.invalid"
    ip = "203.0.113.77"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as cl:
        codes = []
        for _ in range(11):
            r = await cl.post("/api/auth/login", json={"email": email, "password": "falsch"}, headers={"X-Real-IP": ip})
            codes.append(r.status_code)
        check("10 Versuche je Minute und IP, dann 429", (codes[:10].count(401), codes[10]), (10, 429))
        check("429 mit verstaendlicher Meldung und Retry-After",
              ("Zu viele Versuche" in (r.json().get("detail") or ""), bool(r.headers.get("retry-after"))), (True, True))
        r = await cl.post("/api/auth/login", json={"email": email, "password": "falsch"}, headers={"X-Real-IP": "203.0.113.78"})
        check("Angreifer-IP sperrt das Konto nicht fuer andere IPs", r.status_code, 401)
        rc = ratelimit._client()
        ttl = await rc.ttl(ratelimit._key(email, "203.0.113.78"))
        check("Zaehler haben Ablaufzeit", 0 < ttl <= ratelimit.FAILED_WINDOW_SECONDS, True)
        await rc.set(ratelimit._key(email), ratelimit.MAX_FAILED_PER_ACCOUNT, ex=60)
        r = await cl.post("/api/auth/login", json={"email": email, "password": "falsch"}, headers={"X-Real-IP": "203.0.113.76"})
        check("Konto nach 50 Fehlversuchen ueber alle IPs gesperrt", (r.status_code, "Fehlversuche" in r.text), (429, True))
        r = await cl.post("/api/auth/login", json={"email": "anderer-" + email, "password": "falsch"},
                          headers={"X-Real-IP": "203.0.113.79"})
        check("Andere Adresse und IP nicht betroffen", r.status_code, 401)
        r = await cl.options("/api/auth/login", headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"})
        check("CORS: fremde Seite nicht erlaubt", r.headers.get("access-control-allow-origin"), None)
        r = await cl.options("/api/auth/login", headers={"Origin": "https://negotiatex.ai", "Access-Control-Request-Method": "POST"})
        check("CORS: eigene Domain erlaubt", r.headers.get("access-control-allow-origin"), "https://negotiatex.ai")
    # Aufraeumen
    rc = ratelimit._client()
    if rc is not None:
        for k in ([ratelimit._key(email), ratelimit._key("anderer-" + email), ratelimit._key("anderer-" + email, "203.0.113.79")]
                  + [ratelimit._key(email, f"203.0.113.{i}") for i in (76, 77, 78)]):
            await rc.delete(k)
        async for k in rc.scan_iter(match="nx-rl*203.0.113.7*"):
            await rc.delete(k)
        await rc.aclose()


def main():
    hashing()
    asyncio.run(limits())
    print(f"\n{'ALLE OK' if not FAILS else f'{FAILS} FEHLER'}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
