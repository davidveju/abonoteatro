"""Cliente HTTP con ritmo humano para api.abonoteatro.com.

Por qué funciona sin navegador:
- La web es Next.js cuya API real es https://api.abonoteatro.com/api/web/*.
- Autenticación idéntica a la app (ver interceptor en
  _next/static/chunks/pages/_app-*.js): Bearer accessToken de
  /api/auth/session + X-MARKET (userMarketId) + X-USER-TYPE + X-LOCALE.
- curl_cffi con impersonate="chrome131" clona el handshake TLS de Chrome.
  requests/urllib/httpx tienen JA3 de Python -> delator a nivel red.

Ritmo: 1 request de calendario = mes entero (~1500 sesiones). Un pase
típico son ~3-4 requests estables: refresh (solo si hace falta) + catálogo +
calendarios actual y siguiente (hasta ~17 API con muchas novedades y búsquedas,
más carteles
públicos cacheados con pacing). Muy por debajo de umbrales.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import random
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

from app_config import CFG, ROOT, default_ua, resolve
from curl_cffi import requests as crequests

BASE = "https://www.abonoteatro.com"
API = "https://api.abonoteatro.com/api"
MIN_DELAY = float(CFG.get("min_delay_s", 4.0))
MAX_DELAY = float(CFG.get("max_delay_s", 11.0))
# La API declara EXACTAMENTE la misma UA que el navegador del login
# (app_config.default_ua): si difieren, el sitio ve dos dispositivos
# distintos con la misma sesion.
UA_DEFAULT = default_ua()
LOG_PATH = ROOT / "var" / "data" / "run_log.jsonl"
# Caché del accessToken entre pases: si el token JWT no ha caducado, se
# reutiliza sin llamar a /api/auth/session (un refresh menos por pase). Se
# asume persistencia de la sesión (no se valida cada pase).
ACCESS_TOKEN_CACHE_FILE = ROOT / "var" / "data" / "access_token.json"
# Alias por compatibilidad con posibles nombres esperados.
ACCESS_TOKEN_CACHE = ACCESS_TOKEN_CACHE_FILE
TOKEN_CACHE_FILE = ACCESS_TOKEN_CACHE_FILE
# Fetch XHR (como el frontend): la sesión base declara navegación
# `document`; la API habla como XHR. www→api es cross-origin mismo-sitio
# (`same-site`); refresh/verificación www→www es `same-origin`. Las
# cabeceras de navegación se sobrescriben por petición (no hay
# `Upgrade-Insecure-Requests` en XHR).
XHR_FETCH = {
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-site",
}
# Session refresh/verificación: mismo host (www -> www), no "same-site".
XHR_SESSION = {**XHR_FETCH, "Sec-Fetch-Site": "same-origin"}


def _log(event: str, **kw) -> None:
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        rec = {"ts": time.time(), "event": event, **kw}
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        # Rotación best-effort: el log es diagnóstico, no memoria. Si pasa
        # de ~5000 líneas, conserva las últimas 3000 (un pase escribe ~3).
        try:
            if LOG_PATH.stat().st_size > 512 * 1024:
                lines = LOG_PATH.read_text(encoding="utf-8").splitlines()
                if len(lines) > 5000:
                    LOG_PATH.write_text(
                        "\n".join(lines[-3000:]) + "\n", encoding="utf-8"
                    )
        except OSError:
            pass
    except OSError:
        # Disco lleno/permisos: el log no puede enmascarar el error real.
        pass


def _need_items(data, what: str) -> list:
    """La API a veces devuelve formas rotas (dict sin items, items:null,
    lista en vez de dict). Ante forma inválida: RuntimeError (STOP con
    watchdog), nunca silencio ni TypeError crudo aguas abajo."""
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return data["items"]
    raise RuntimeError(
        f"{what}: forma inesperada de la API (sin items/lista). "
        "STOP: no se evalúa ni persiste."
    )


def _blocked_or(r, url: str, what: str) -> BlockedError | None:
    """Si el cuerpo trae señal de bloqueo → BlockedError; si no, None
    (el llamador decide: 401 = sesión muerta, 403/resto = STOP).

    Solo se olfatea en respuestas NO-2xx: un 200 con JSON válido no es un
    challenge, y el cuerpo puede contener títulos/emails con palabras como
    "challenge" o "too many" (falso positivo que paraba el pase entero).
    """
    if 200 <= getattr(r, "status_code", 0) < 300:
        return None
    try:
        body = (r.text or "")[:2000]
    except Exception:
        # Respuesta no legible como texto: sin cuerpo no podemos detectar bloqueo.
        body = ""
    low = body.lower()
    if any(k in low for k in BLOCK_WORDS):
        hit = next(k for k in BLOCK_WORDS if k in low)
        _log("blocked_signal", url=url, keyword=hit)
        return BlockedError(
            f"Señal de anti-bot ('{hit}') en {what} ({url}). PARA TODO 30-60 min."
        )
    return None


def load_cookie_records(storage: str) -> list[dict]:
    """Cookies del storage conservando domain/path/secure.

    No se fuerza `.abonoteatro.com`: eso convertía cookies host-only de
    `www` (la de sesión) en cookies de dominio, que un navegador real NO
    enviaría a `api.abonoteatro.com`. La API usa Bearer; las cookies solo
    hacen falta en www (refresh/verificación).
    """
    p = Path(storage)
    if not p.exists():
        raise FileNotFoundError(
            f"No existe {storage}. Ejecuta scripts/auth_login.py "
            "(con ABONO_EMAIL/ABONO_PASSWORD en el entorno: scrape.py crea "
            "la sesión solo en el primer pase)."
        )
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        cookies = data.get("cookies")
        if not isinstance(cookies, list):
            raise CorruptStorageError(
                f"Sesión sin lista de cookies en {storage}. "
                "Reloguea: py scripts/auth_login.py"
            )
        records: list[dict] = []
        for c in cookies:
            if not (
                isinstance(c, dict)
                and isinstance(c.get("name"), str)
                and isinstance(c.get("value"), str)
            ):
                continue
            path = c.get("path")
            rec = {
                "name": c["name"],
                "value": c["value"],
                "path": path if isinstance(path, str) and path else "/",
            }
            domain = c.get("domain")
            if isinstance(domain, str) and domain:
                rec["domain"] = domain
            if c.get("secure") is True:
                rec["secure"] = True
            records.append(rec)
        return records
    except CorruptStorageError:
        raise
    except (
        json.JSONDecodeError,
        KeyError,
        TypeError,
        AttributeError,
        UnicodeDecodeError,
    ) as e:
        # Parse corrupto → el relogin lo reescribe. Un OSError (permisos,
        # disco) NO es "sin sesión": se propaga (watchdog, sin relogin).
        raise CorruptStorageError(
            f"Sesión ilegible en {storage} ({e}). Reloguea: py scripts/auth_login.py"
        ) from e


def apply_cookie_records(session: Any, records: list[dict]) -> None:
    """Vuelca los registros en la sesión curl respetando sus atributos."""
    for c in records:
        kw: dict[str, Any] = {"path": c.get("path") or "/"}
        if c.get("domain"):
            kw["domain"] = c["domain"]
        if c.get("secure"):
            kw["secure"] = True
        session.cookies.set(c["name"], c["value"], **kw)


class SessionDeadError(RuntimeError):
    """La sesión murió (401 tras refresh). No reintentar: reloguear."""


class RateLimitedError(RuntimeError):
    """2×429 seguidos: PARAR el run (jamás reloguear ante rate-limit)."""


class BlockedError(RuntimeError):
    """Señal de bloqueo (captcha/WAF/challenge). PARAR (jamás reloguear)."""


class CorruptStorageError(FileNotFoundError):
    """storage_state ilegible. Subclase de FileNotFoundError para que el
    pase la trate como 'sin sesión' (candidata a relogin, que la reescribe)."""


# Palabras de bloqueo (minúsculas) para oler el cuerpo de una respuesta.
# Incluye rate-limit: un 403 con "Rate limit exceeded" es bloqueo, no
# sesión muerta (jamás reloguear tras él). Sin "429" pelado a propósito:
# el status ya se trata en _checked y un 429 en el cuerpo (un id, un precio)
# daría falsos positivos.
BLOCK_WORDS = (
    "captcha",
    "bloquead",
    "suspendid",
    "too many",
    "are you a robot",
    "challenge",
    "rate limit",
    "rate_limit",
    "ratelimited",
)


def token_expired(token: str) -> bool:
    """¿El accessToken JWT está caducado? False si no se puede determinar.

    El endpoint de sesión devuelve SIEMPRE el mismo accessToken incrustado
    (24 h exactas, sin renovación): que exista NO significa que valga. No
    se verifica la firma (confiamos en el endpoint); solo `exp`, que es lo
    que decide si la API lo rechazará. Margen de 60 s por skew.
    """
    if not isinstance(token, str) or token.count(".") != 2:
        return False  # opaco/no JWT: no se puede afirmar; decide el servidor
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
        exp = data.get("exp")
        if not isinstance(exp, (int, float)) or isinstance(exp, bool):
            return False
        return time.time() >= float(exp) - 60
    except Exception:
        return False  # payload raro: no convertir un falso positivo en relogin


def _blocked_session_payload(sess: dict) -> BlockedError | None:
    """Olfatea un 200 de sesión SIN token, sin mirar datos del usuario.

    Un challenge puede llegar como 200 JSON ({"error": "challenge"}) en vez
    de HTML. Sin esto se interpretaría como sesión muerta y se lanzaría un
    relogin, justo lo que el WAF espera. Se excluye `user` para no confundir
    un email/nombre con una señal de bloqueo.
    """
    probe = {k: v for k, v in sess.items() if k != "user"}
    try:
        low = json.dumps(probe, ensure_ascii=False, default=str).lower()
    except Exception:
        low = ""
    for k in BLOCK_WORDS:
        if k in low:
            _log("blocked_signal", what="session_payload", keyword=k)
            return BlockedError(
                f"Señal de anti-bot ('{k}') en la sesión "
                "(200 sin token). PARA TODO 30-60 min."
            )
    return None


class HumanSession:
    """Sesión con cadencia humana: jitter entre peticiones + backoff ante 429."""

    def __init__(self, storage: str | None = None):
        storage = resolve(
            storage
            or os.getenv("STORAGE_STATE")
            or CFG.get("storage_state", "var/profile/storage_state.json")
        )
        records = load_cookie_records(storage)
        self.s = crequests.Session(impersonate="chrome131")
        self.s.headers.update(
            {
                "User-Agent": CFG.get("user_agent") or UA_DEFAULT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "image/avif,image/webp,*/*;q=0.8",
                "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "none",
                "Referer": "https://www.abonoteatro.com/",
            }
        )
        apply_cookie_records(self.s, records)
        # El primer request también guarda la cadencia: sin esto salía con
        # solo el micro-jitter (el momento más observable del pase).
        self._last = time.monotonic()
        self.consecutive_429 = 0

    def _pace(self) -> None:
        """Espera humana entre peticiones (nunca ritmo fijo)."""
        now = time.monotonic()
        gap = random.uniform(MIN_DELAY, MAX_DELAY)
        wait = self._last + gap - now
        if wait > 0:
            time.sleep(wait)
        # micro-jitter extra impredecible
        time.sleep(random.uniform(0.2, 1.1))
        self._last = time.monotonic()

    def _checked(self, r, url: str):
        """Peaje 429: backoff humano y TOPE — el segundo 429 seguido PARA
        el run (RateLimitedError). Cualquier no-429 resetea el contador
        (tienen que ser consecutivos)."""
        if r.status_code == 429:
            self.consecutive_429 += 1
            backoff = min(60 * (2 ** (self.consecutive_429 - 1)), 1800)
            backoff += random.uniform(0, 30)
            try:
                ra = r.headers.get("Retry-After") if r.headers is not None else None
                if ra is not None:
                    backoff = max(backoff, min(float(ra), 1800))
            except (TypeError, ValueError, AttributeError):
                pass  # Retry-After ilegible: vale el backoff propio
            _log("rate_limited", url=url, backoff_s=round(backoff, 1))
            if self.consecutive_429 >= 2:
                raise RateLimitedError(
                    f"STOP: 2×429 seguidos en {url}. PARA TODO 30-60 min."
                )
            print(
                f"429 rate-limit. Backoff humano {backoff:.0f}s. "
                f"Si se repite: PARA el run.",
                file=sys.stderr,
            )
            time.sleep(backoff)
        else:
            self.consecutive_429 = 0
        return r

    def get(self, url: str, **kw: Any) -> Any:
        """GET con headers XHR, ritmo humano y chequeo 429/auth."""
        headers: dict[str, str] = {"Accept": "application/json", **XHR_SESSION}
        headers.update(kw.pop("headers", None) or {})
        self._pace()
        r = self.s.get(url, timeout=30, headers=headers, **kw)
        _log("get", url=url, status=r.status_code)
        if r.status_code in (401, 403):
            _log("auth_issue", url=url, status=r.status_code)
            print(
                f"{r.status_code} en {url}: sesión caducada o flag. "
                f"NO reintentes en bucle; revisa la sesión a mano.",
                file=sys.stderr,
            )
        return self._checked(r, url)


def quick_alive(storage: str) -> bool | None:
    """¿La sesión guardada sigue viva? 1 request DIRECTO (sin pacing ni
    backoff): chequeo previo al login, no parte del pase.

    True = viva (accessToken presente y NO caducado). False = muerta
    CONFIRMADA (401 sin bloqueo, 200 sin token o JWT expirado: procede
    login). None = indeterminado
    (403 sin bloqueo, 429, red caída, no-JSON/posible bloqueo): NO quemar
    un login a ciegas (un 403 puede ser flag/WAF, no sesión caducada).
    """
    try:
        records = load_cookie_records(storage)
    except (FileNotFoundError, CorruptStorageError):
        return False  # sin sesión o ilegible: el login la (re)crea
    except (OSError, ValueError):
        return None  # permisos/disco/ruta inválida: no determinable, no tocar
    try:
        s = crequests.Session(impersonate="chrome131")
        try:
            apply_cookie_records(s, records)
            r = s.get(
                f"{BASE}/api/auth/session",
                timeout=30,
                headers={
                    "Accept": "application/json",
                    "User-Agent": CFG.get("user_agent") or UA_DEFAULT,
                },
            )
        finally:
            with contextlib.suppress(Exception):
                s.close()
    except Exception:
        return None
    if r.status_code == 429:
        return None
    try:
        sess = r.json() if r.status_code == 200 else {}
    except Exception:
        return None
    if not isinstance(sess, dict):
        return None
    user = sess.get("user")
    if not isinstance(user, dict):
        user = {}
    token = sess.get("accessToken")
    if token and user.get("userMarketId"):
        # 24 h cumplidas: solo un relogin lo cura.
        return not token_expired(token)
    if r.status_code == 200:
        # 200 sin token = el servidor no reconoce la sesión (cuerpo {}):
        # es el modo habitual de "sesión muerta". Procede el relogin...
        # salvo que el cuerpo delate un challenge (200 JSON sin HTML).
        if _blocked_session_payload(sess) is not None:
            return None
        return False
    if r.status_code == 401:
        try:
            body = (r.text or "").lower()
        except Exception:
            body = ""
        if any(k in body for k in BLOCK_WORDS):
            return None  # posible bloqueo: no es "muerta", es "no tocar"
        return False
    if r.status_code == 403:
        # 403 sin bloqueo = flag/WAF o permiso denegado, NO sesión caducada
        # confirmada: un relogin no lo cura y quemaría el intento de 12 h.
        return None
    return None


class AbonoAPI(HumanSession):
    """Cliente autenticado de api.abonoteatro.com, igual que la web oficial.

    Flujo: cookies de storage_state -> /api/auth/session (accessToken +
    userMarketId, solo en memoria, nunca a disco) -> llamadas con los
    headers exactos del interceptor de la app. Ante 401: renueva sesión
    UNA vez; si persiste, la sesión murió (relogin con auth_login.py).
    """

    def __init__(self, storage: str | None = None):
        super().__init__(storage)
        self._api_headers: dict[str, str] | None = None
        self._token_from_cache: bool = False
        self._load_cached_access_token()

    def _load_cached_access_token(self) -> bool:
        """Reutiliza un accessToken persistido si su JWT no ha caducado."""
        try:
            if not ACCESS_TOKEN_CACHE_FILE.exists():
                return False
            data = json.loads(ACCESS_TOKEN_CACHE_FILE.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return False
            token = data.get("accessToken") or data.get("access_token") or data.get("token")
            market = data.get("userMarketId") or data.get("market") or data.get("user_market_id")
            market = "" if market is None else str(market)
            if not token or not market:
                return False
            if token_expired(str(token)):
                return False
            self._api_headers = {
                "Accept": "application/ld+json",
                "Authorization": f"Bearer {token}",
                "X-MARKET": market,
                "X-USER-TYPE": "SUBSCRIBER",
                "X-LOCALE": "es_ES",
                **XHR_FETCH,
            }
            self._token_from_cache = True
            return True
        except Exception:
            return False

    def _save_cached_access_token(self, token: str, market: str) -> None:
        """Persiste el accessToken para reutilizarlo entre pases."""
        try:
            ACCESS_TOKEN_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
            ACCESS_TOKEN_CACHE_FILE.write_text(
                json.dumps(
                    {
                        "accessToken": token,
                        "userMarketId": market,
                        "saved_at": time.time(),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except OSError:
            pass

    def _refresh_auth(self) -> dict[str, str]:
        self._pace()
        url = f"{BASE}/api/auth/session"
        r = self.s.get(
            url, timeout=30, headers={"Accept": "application/json", **XHR_SESSION}
        )
        _log("session_refresh", status=r.status_code)
        r = self._checked(r, url)  # un 429 aquí también cuenta (y puede parar)
        if r.status_code == 429:
            # Primer 429 (el 2º ya paró en _checked): STOP, jamás relogin
            # ante rate-limit.
            raise RuntimeError(
                f"Refresh de sesión con 429 en {url}. PARA TODO 30-60 min."
            )
        blocked = _blocked_or(r, url, "refresh de sesión")
        if blocked is not None:
            raise blocked
        if r.status_code == 200:
            try:
                sess = r.json()
            except Exception as e:
                raise BlockedError(
                    f"Refresh 200 no-JSON (posible challenge) "
                    f"en {url}. PARA TODO 30-60 min."
                ) from e
        elif r.status_code == 401:
            sess = {}  # sesión caducada/rechazada: candidata a relogin
        elif r.status_code == 403:
            # 403 sin keywords = flag/WAF o permiso: NO es sesión caducada.
            # Un relogin no lo cura y quemaría el intento de 12 h.
            raise RuntimeError(
                f"Refresh de sesión: 403 sin señal de bloqueo "
                f"en {url}. STOP: no relogues, revisa WAF/IP."
            )
        else:
            # 5xx o raro: infra, no sesión muerta (un relogin no lo cura y
            # quemaría el intento de las 12 h).
            raise RuntimeError(
                f"Refresh de sesión: HTTP {r.status_code} "
                f"inesperado en {url}. STOP: no se evalúa ni persiste."
            )
        if not isinstance(sess, dict):
            sess = {}
        token = sess.get("accessToken", "")
        user = sess.get("user")
        if not isinstance(user, dict):
            user = {}
        market = user.get("userMarketId", "")
        market = "" if market is None else str(market)  # header siempre str
        if not token or not market:
            # Sin token NO hay pase posible. Casi siempre es sesión muerta
            # (cookies rechazadas → 200 vacío / 401), pero un 200 JSON con
            # "challenge"/"too many" NO debe reloguear: sería el patrón que
            # el WAF espera. El reintento está acotado (1 login / 12 h).
            blocked = _blocked_session_payload(sess)
            if blocked is not None:
                raise blocked
            raise SessionDeadError(
                "Sesión NextAuth sin accessToken/userMarketId "
                f"(HTTP {r.status_code}). Reloguea "
                "(scripts/auth_login.py o a mano)."
            )
        if token_expired(token):
            # El endpoint devuelve el mismo JWT de 24 h aunque esté caducado.
            # Sin esta comprobación se manda un Bearer muerto, la API da 401
            # y auth_login podía responder "sesión válida" sin loguear.
            raise SessionDeadError(
                "Sesión NextAuth con accessToken caducado "
                "(>24 h, sin renovación). Reloguea "
                "(scripts/auth_login.py)."
            )
        self._api_headers = {
            "Accept": "application/ld+json",
            "Authorization": f"Bearer {token}",
            "X-MARKET": market,
            "X-USER-TYPE": "SUBSCRIBER",
            "X-LOCALE": "es_ES",
            **XHR_FETCH,
        }
        self._token_from_cache = False
        self._save_cached_access_token(token, market)
        return self._api_headers

    def api_get(self, path: str, **kw: Any) -> Any:
        """GET a /api/<path> con auth + pacing + 1 reintento tras refresh."""
        if self._api_headers is None:
            self._refresh_auth()
        if self._api_headers is None:
            raise RuntimeError("sin cabeceras de API tras refresh (STOP)")
        self._pace()
        url = f"{API}/{path.lstrip('/')}"
        r = self.s.get(url, timeout=30, headers=self._api_headers, **kw)
        _log("api_get", url=url, status=r.status_code)
        if r.status_code == 401:
            # 401 con challenge no es token caducado: mirar bloqueo ANTES de
            # refrescar (un refresh no lo cura y quemaría el relogin).
            blocked = _blocked_or(r, url, "API autenticada")
            if blocked is not None:
                raise blocked
            # Token caducado: renovar sesión UNA vez (no bucle).
            self._refresh_auth()
            if self._api_headers is None:
                raise RuntimeError("sin cabeceras de API tras refresh (STOP)")
            self._pace()
            r = self.s.get(url, timeout=30, headers=self._api_headers, **kw)
            _log("api_get_retry", url=url, status=r.status_code)
            if r.status_code == 401:
                raise SessionDeadError(
                    "401 tras refresh: sesión muerta. Reloguea (scripts/auth_login.py)."
                )
        if r.status_code == 403:
            blocked = _blocked_or(r, url, "API autenticada")
            if blocked is not None:
                raise blocked
            # 403 sin keywords = flag/WAF o permiso denegado, NO 401 de token
            # caducado: un relogin no lo cura y quemaría el intento de 12 h.
            # STOP indeterminado (watchdog), sin relogin.
            raise RuntimeError(
                f"403 en API autenticada sin señal de bloqueo "
                f"({url}): STOP, no reloguear — revisa infra/WAF "
                f"antes de reintentar."
            )
        return self._checked(r, url)

    def month_calendar(self, year: int, month: int) -> dict:
        """Calendario mensual completo en 1 request (sesiones del mes)."""
        r = self.api_get(f"web/events_sessions_individuals/calendar/{year}/{month}")
        if r.status_code != 200:
            raise RuntimeError(f"Calendario {year}/{month}: HTTP {r.status_code}")
        try:
            data = r.json()
        except Exception as e:
            raise BlockedError(
                f"Calendario {year}/{month}: 200 no-JSON "
                "(posible challenge). PARA TODO 30-60 min."
            ) from e
        return {"items": _need_items(data, f"Calendario {year}/{month}")}

    def events_page(self, page: int = 1, per_page: int = 10) -> dict:
        """Página del catálogo de eventos. `per_page` hasta 1000 verificado
        (2026-11-03): la última página trae menos items que `per_page` o vacía.
        `totalItems`/`lastPage` pueden venir null: la completitud se detecta
        por página corta."""
        r = self.api_get(f"web/events?page={page}&itemsPerPage={per_page}")
        if r.status_code != 200:
            raise RuntimeError(f"Catálogo p{page}: HTTP {r.status_code}")
        try:
            data = r.json()
        except Exception as e:
            raise BlockedError(
                f"Catálogo p{page}: 200 no-JSON "
                "(posible challenge). PARA TODO 30-60 min."
            ) from e
        total = None
        if isinstance(data, dict):
            for key in ("totalItems", "total", "hydra:totalItems"):
                value = data.get(key)
                if (
                    isinstance(value, int)
                    and not isinstance(value, bool)
                    and value >= 0
                ):
                    total = value
                    break
        return {"items": _need_items(data, f"Catálogo p{page}"), "total": total}

    def search(
        self, text: str = "", day: str = "", page: int = 1, per_page: int = 10
    ) -> list[dict]:
        """Búsqueda dirigida (1 request): texto y/o día concreto.

        Mismos filtros que la web: multiName (buscador), sessionDate
        (YYYY-MM-DD). Para vigilancias puntuales, no para rutina.
        """
        params: dict[str, str] = {"page": str(page), "itemsPerPage": str(per_page)}
        if text:
            params["multiName"] = text
        if day:
            params["sessionDate"] = day
        r = self.api_get("web/events?" + urllib.parse.urlencode(params))
        if r.status_code != 200:
            raise RuntimeError(f"Buscar: HTTP {r.status_code}")
        try:
            data = r.json()
        except Exception as e:
            raise BlockedError(
                "Buscar: 200 no-JSON (posible challenge). PARA TODO 30-60 min."
            ) from e
        return _need_items(data, "Buscar")

    @staticmethod
    def photo_url(photo_id: str) -> str:
        """URL pública del fichero/cartel en la API de medios."""
        return f"https://api.abonoteatro.com/api/files/{photo_id}/raw"
