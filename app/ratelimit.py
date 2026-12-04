"""
NX-100: Begrenzung von Anmeldeversuchen.

* Je Absender-IP (slowapi, Zaehler in Redis, damit beide uvicorn-Worker dieselben Zaehler sehen).
  Die IP kommt aus X-Real-IP, den nginx setzt; das Backend ist von aussen nicht direkt erreichbar
  (kein veroeffentlichter Port), der Header ist also nicht faelschbar.
* Je E-Mail-Adresse: Fehlversuche beim Login werden 15 Minuten lang gezaehlt; ab MAX_FAILED wird
  gesperrt, bis das Fenster ablaeuft oder ein Login gelingt.
Faellt Redis aus, laufen Anmeldungen weiter (Fehler wird protokolliert) -- lieber ohne Zaehler als gar
kein Login.
"""
import logging
import os

from fastapi import HTTPException, Request
from slowapi import Limiter
from slowapi.util import get_remote_address

logger = logging.getLogger(__name__)

REDIS_URL = os.getenv("REDIS_URL", "").strip()
FAILED_WINDOW_SECONDS = 15 * 60
MAX_FAILED = 10


def client_ip(request: Request) -> str:
    return (request.headers.get("x-real-ip") or "").strip() or get_remote_address(request)


limiter = Limiter(key_func=client_ip, storage_uri=REDIS_URL or "memory://", swallow_errors=True,
                  in_memory_fallback_enabled=True, key_prefix="nx-rl")

_redis = None


def _client():
    global _redis
    if _redis is None and REDIS_URL:
        import redis.asyncio as aioredis
        _redis = aioredis.from_url(REDIS_URL, socket_timeout=2, socket_connect_timeout=2)
    return _redis


def _key(email: str) -> str:
    return "nx:loginfail:" + (email or "").strip().lower()


async def check_login_allowed(email: str) -> None:
    r = _client()
    if r is None:
        return
    try:
        n = int(await r.get(_key(email)) or 0)
    except Exception:
        logger.exception("Login-Zaehler nicht lesbar (Redis)")
        return
    if n >= MAX_FAILED:
        raise HTTPException(429, "Zu viele Fehlversuche für dieses Konto. Bitte in 15 Minuten erneut versuchen "
                                 "oder das Passwort zurücksetzen.")


async def record_login_failure(email: str) -> None:
    r = _client()
    if r is None:
        return
    try:
        k = _key(email)
        n = await r.incr(k)
        if n == 1:
            await r.expire(k, FAILED_WINDOW_SECONDS)
        if n == MAX_FAILED:
            logger.warning("NX-100: Login fuer %s nach %s Fehlversuchen gesperrt", email, n)
    except Exception:
        logger.exception("Login-Zaehler nicht schreibbar (Redis)")


async def clear_login_failures(email: str) -> None:
    r = _client()
    if r is None:
        return
    try:
        await r.delete(_key(email))
    except Exception:
        logger.exception("Login-Zaehler nicht loeschbar (Redis)")
