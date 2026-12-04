"""
NX-100: Begrenzung von Anmeldeversuchen.

* Je Absender-IP (slowapi, Zaehler in Redis, damit beide uvicorn-Worker dieselben Zaehler sehen).
  Die IP kommt aus X-Real-IP, den nginx fuer /api/ auf $remote_addr setzt; das Backend hat keinen
  veroeffentlichten Port. Redis-Zugriffe haben kurze Timeouts: haengt Redis, faellt slowapi auf einen
  Zaehler im Speicher zurueck, statt den Worker zu blockieren.
* Fehlversuche beim Login (15-Minuten-Fenster):
    - je Konto UND IP: ab MAX_FAILED_PER_IP gesperrt -- ein einzelner Angreifer sperrt nur sich selbst;
    - je Konto ueber alle IPs: ab MAX_FAILED_PER_ACCOUNT gesperrt (gegen verteilte Angriffe).
  Gezaehlt wird auch fuer unbekannte Adressen, damit die Sperre nicht verraet, ob ein Konto existiert.
Faellt Redis aus, laufen Anmeldungen weiter (Fehler wird protokolliert) -- lieber ohne Zaehler als gar
kein Login.
"""
import hashlib
import logging
import math
import os

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

logger = logging.getLogger(__name__)

REDIS_URL = os.getenv("REDIS_URL", "").strip()
FAILED_WINDOW_SECONDS = 15 * 60
MAX_FAILED_PER_IP = 10
MAX_FAILED_PER_ACCOUNT = 50
REDIS_TIMEOUT = 0.5


def client_ip(request: Request) -> str:
    return (request.headers.get("x-real-ip") or "").strip() or get_remote_address(request)


limiter = Limiter(key_func=client_ip, storage_uri=REDIS_URL or "memory://",
                  storage_options={"socket_timeout": REDIS_TIMEOUT, "socket_connect_timeout": REDIS_TIMEOUT} if REDIS_URL else {},
                  swallow_errors=True, in_memory_fallback_enabled=True, key_prefix="nx-rl")


def rate_limit_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    """Verstaendliche Meldung im Feld detail (so zeigen es die Anmeldeseiten an) plus Retry-After."""
    seconds = 60
    try:
        seconds = max(1, int(exc.limit.limit.get_expiry()))
    except Exception:
        pass
    minutes = max(1, math.ceil(seconds / 60))
    return JSONResponse(status_code=429, headers={"Retry-After": str(seconds)},
                        content={"detail": f"Zu viele Versuche von diesem Anschluss. Bitte in {minutes} "
                                           f"Minute{'n' if minutes != 1 else ''} erneut versuchen."})


_redis = None


def _client():
    global _redis
    if _redis is None and REDIS_URL:
        import redis.asyncio as aioredis
        _redis = aioredis.from_url(REDIS_URL, socket_timeout=REDIS_TIMEOUT, socket_connect_timeout=REDIS_TIMEOUT)
    return _redis


def _norm(email: str) -> str:
    return (email or "").strip().lower()


def _key(email: str, ip: str | None = None) -> str:
    base = "nx:loginfail:" + _norm(email)
    return base + "|" + ip if ip else base


def _ref(email: str) -> str:
    """Kurzer Verweis fuer das Protokoll statt der Adresse im Klartext."""
    return hashlib.sha256(_norm(email).encode()).hexdigest()[:12]


LOCKED_TEXT = ("Zu viele Fehlversuche für dieses Konto. Bitte in 15 Minuten erneut versuchen "
               "oder das Passwort zurücksetzen.")


async def check_login_allowed(email: str, ip: str) -> None:
    r = _client()
    if r is None:
        return
    try:
        per_ip, per_account = await r.mget(_key(email, ip), _key(email))
    except Exception:
        logger.exception("Login-Zaehler nicht lesbar (Redis)")
        return
    if int(per_ip or 0) >= MAX_FAILED_PER_IP or int(per_account or 0) >= MAX_FAILED_PER_ACCOUNT:
        raise HTTPException(429, LOCKED_TEXT)


async def _bump(r, key: str) -> int:
    # Ablaufzeit zuerst setzen (SET NX EX), dann zaehlen: ein Zaehler ohne Ablaufzeit kann nicht entstehen.
    async with r.pipeline(transaction=True) as p:
        p.set(key, 0, ex=FAILED_WINDOW_SECONDS, nx=True)
        p.incr(key)
        res = await p.execute()
    return int(res[-1])


async def record_login_failure(email: str, ip: str) -> None:
    r = _client()
    if r is None:
        return
    try:
        n_ip = await _bump(r, _key(email, ip))
        n_acc = await _bump(r, _key(email))
        if n_ip == MAX_FAILED_PER_IP or n_acc == MAX_FAILED_PER_ACCOUNT:
            logger.warning("NX-100: Login fuer Konto-Ref %s gesperrt (%s Fehlversuche dieser IP, %s insgesamt)",
                           _ref(email), n_ip, n_acc)
    except Exception:
        logger.exception("Login-Zaehler nicht schreibbar (Redis)")


async def clear_login_failures(email: str, ip: str | None = None) -> None:
    r = _client()
    if r is None:
        return
    try:
        keys = [_key(email)] + ([_key(email, ip)] if ip else [])
        await r.delete(*keys)
    except Exception:
        logger.exception("Login-Zaehler nicht loeschbar (Redis)")
