"""Scraper de programación Abonoteatro — pase de vigilancia para GitHub Actions.

Diseño anti-baneo con estado (var/data/state.json):
- Orden calendario primero: cada pase baja los calendarios del mes actual y
  el siguiente (2 requests) y hace diff de sesiones contra la memoria
  `seen`. Las fechas nuevas de eventos ya vistos avisan con la metadata
  cacheada (venue/address/types/price/photos/dates).
- Catálogo solo cuando hace falta: barrido diario (1 vez/día en Madrid:
  altas lejanas sin sesiones en los próximos 2 meses + refresco de
  metadata) o si el calendario trae títulos desconocidos (se resuelve en
  ese mismo pase con el catálogo; fallback de búsqueda puntual o calendario
  diario). Sin novedades, 2 requests y fin.
- Las subidas de precio NO avisan.
- Primer pase con estado vacío: siembra en silencio (sin ráfaga de avisos).
- Novedades = diff de catálogo contra `seen`: cada evento avisa UNA vez
  (ausente >180 días se olvida y si vuelve re-avisa). Lo filtrado o
  desbordado NO se siembra: reavisa si cambia.
- Search-link (títulos sin cruce, p. ej. eventos fuera del listado por
  defecto): 1 request por título NUEVO con memoria persistente y tope
  diario (title_search_budget_per_day).
- Avisos: 1 mensaje por novedad a la cola novelty_queue.json, con cartel
  cacheado por id en var/data/media (las fotos son públicas: GET anónimo,
  sin sesión ni cupo), filtrables con `filters` (lista de reglas OR; dentro
  de cada regla AND: price_above/venues/types) y `exclude_filters`.

Uso:
    python3 scripts/scrape.py             # pase de vigilancia + entrega Telegram
    python3 scripts/scrape.py --dry-run   # no escribe estado/colas ni entrega

Ante 401 tras refresh: STOP (sesión muerta → relogin). Catálogo
incompleto: STOP + aviso (nada de novedades falsas por corte).

Operación mínima DENTRO del pase:
- Lock anti-solape (otro pase vivo → salida silenciosa rc=0).
- Relogin reactivo: sin sesión o token muerto → un ÚNICO intento de login
  humano (guardas: auto_relogin, ventana ES, cooldown, credenciales,
  display; JAMÁS tras captcha/429) y re-run del pase (máx 2 intentos).
- Watchdog: pase ≠0 → aviso por stderr y por Telegram (dedupe 12 h).
  Éxito = silencio.
- Avisos: al terminar OK entrega la cola por la Bot API de Telegram
  (cartel + caption en el mismo mensaje).
El CUÁNDO lo decide el workflow de GitHub Actions (.github/workflows).
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import sys
import time
import traceback
import unicodedata
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))
from api_client import (  # noqa: E402
    ROOT,
    AbonoAPI,
    BlockedError,
    RateLimitedError,
    SessionDeadError,
)
from app_config import CFG  # noqa: E402

try:
    from zoneinfo import ZoneInfo as _ZoneInfo
except ImportError:  # Python sin zoneinfo: fallback a hora local (con aviso)
    _ZoneInfo = None

DATA = ROOT / "var" / "data"
STATE_FILE = DATA / "state.json"
# Rangos validados en app_config.load(): per_page>=1, max_pages>=1, budget>=0.
CATALOG_PER_PAGE = int(CFG.get("catalog_per_page", 1000))
CATALOG_MAX_PAGES = int(CFG.get("catalog_max_pages", 6))  # cortafuegos
SEARCH_BUDGET_DAY = int(CFG.get("title_search_budget_per_day", 30))
# Colisiones de nombre: máx detalles de evento/pase para desambiguar
# (auto-recupera: si el presupuesto no da, se reintentan mañana).
# Con el endpoint diario como fuente principal para no enlazados, el fallback
# por detalle solo se usa si se activa explícitamente (`collide_budget_per_day>0`).
# Colisiones de nombre: presupuesto por defecto ya permite cerrar unos
# pocos grupos por pase (antes 0: solo caché, agotaba rápidamente el
# presupuesto de 60 fechas diarias en días con muchos homónimos).
COLLIDE_BUDGET_DAY = int(CFG.get("collide_budget_per_day", 4))
# Días/pase que podemos enriquecer con el endpoint diario (rescate).
DAILY_ENRICH_BUDGET_DAY = int(CFG.get("daily_enrich_budget_per_day", 120))
DAILY_ENRICH_BUDGET_PASS = int(CFG.get("daily_enrich_budget_per_pass", 20))
QUEUE_CAP = 20  # cortafuegos de avalancha (día raro con 50 novedades)
# Reglas independientes (OR).
FILTERS = tuple(r for r in (CFG.get("filters") or ()) if isinstance(r, dict))
# Filtros inversos (lista negra): si cumple alguna regla -> NO avisar.
EXCLUDE_FILTERS = tuple(
    r for r in (CFG.get("exclude_filters") or ()) if isinstance(r, dict)
)


def _to_int(v, default: int) -> int:
    """int() que no revienta ante estado corrupto (usa el default)."""
    if isinstance(v, bool):
        return default
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


_TZ_WARNED = False  # avisar una sola vez si falta tzdata


def _tz_madrid_now():
    """now() en Europe/Madrid, o (hora local, True=fallback) sin tzdata."""
    global _TZ_WARNED
    try:
        if _ZoneInfo is None:
            raise ImportError("sin zoneinfo")
        return datetime.now(_ZoneInfo("Europe/Madrid")), False
    except Exception:
        # Fallback a hora local si no hay zoneinfo/tzdata: no debe tumbar el pase.
        if not _TZ_WARNED:
            _TZ_WARNED = True
            print(
                "AVISO: sin tzdata, uso hora local en vez de Europe/Madrid "
                "(pip install tzdata lo arregla).",
                file=sys.stderr,
            )
        return datetime.now(), True


def _today_madrid() -> date:
    """Hoy en Europe/Madrid (la cartelera vive en hora peninsular; el host
    puede estar en UTC y el borde de medianoche clasificaría mal)."""
    return _tz_madrid_now()[0].date()


def _now_madrid_hm() -> str:
    """Ahora en Europe/Madrid como 'YYYY-MM-DD HH:MM' (para podar sesiones
    ya pasadas de hoy; el corte por día solo las quitaba mañana)."""
    return _tz_madrid_now()[0].strftime("%Y-%m-%d %H:%M")


def _fmt_session(date_s: str, start_iso: str | None) -> str:
    """`2026-10-18 19:30` — fecha + hora local de Madrid (la API va en UTC)."""
    if start_iso and _ZoneInfo is not None:
        try:
            iso = start_iso[:-1] + "+00:00" if start_iso.endswith("Z") else start_iso
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)  # naive = UTC de la API
            dt = dt.astimezone(_ZoneInfo("Europe/Madrid"))
            return f"{dt:%Y-%m-%d %H:%M}"
        except Exception:
            pass
    return date_s or ""


def mdv2(s: str) -> str:
    """NO escapa nada: el gateway (format_message) convierte markdown estándar
    a MarkdownV2 y escapa el resto él mismo. Escapar aquí = escape DOBLE."""
    return s or ""


def norm_name(s: str) -> str:
    """Normaliza un nombre quitando tildes, mayúsculas y signos de puntuación.

    Args:
        s: Cadena de entrada a normalizar.

    Returns:
        Cadena normalizada sin acentos, en minúsculas y con espacios colapsados.
    """
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    s = " ".join(s.lower().split())
    return s.strip(" \t\"'(),.:;!?-/\\[]{}")


def title_norm(s: str) -> str:
    """Normalización determinista para enlazar eventos ↔ sesiones.

    Quita también el sufijo de fecha incrustado (` - 28 de noviembre`,
    ` – 29 de noviembre`) que el calendario añade a algunos títulos.
    No aplica similitud difusa: si dos claves no son exactamente iguales,
    NO se consideran el mismo título.
    """
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    s = " ".join(s.lower().split())
    s = re.sub(r"\s*[–-]\s*\d{1,2}\s+de\s+\w+$", "", s)
    return s.strip(" \t\"'(),.:;!?-/\\[]{}")


# Alias por compatibilidad con variantes de nombre esperadas por tests.
norm_title = title_norm
_title_norm = title_norm


def link_event(title: str, by_name: dict, name_keys: list | None = None) -> tuple:
    """Cruce offline sesión->evento SOLO por clave exacta (sin fuzzy)."""
    key = title_norm(title or "")
    if not key:
        return None, ""
    if key in by_name:
        return by_name[key], "exact"
    return None, ""


def load_state() -> dict:
    """Estado MÍNIMO del pase (var/data/state.json).

    Claves: seen (memoria de novedades: cada evento una vez),
    search_events (descubiertos solo por búsqueda), title_search_tried,
    search_used, catalog_full_seen. El primer pase desde cero siembra
    sin avisar (nada de ráfaga de ~500 avisos de golpe).
    """
    base: dict = {
        "seen": {},
        "search_events": {},
        "title_search_tried": {},
        "search_used": {},
        "collide_used": {},
        "collide_map": {},
        "daily_cache": {},
        "daily_used": {},
        "events_meta": {},
        "catalog_full_seen": False,
        "last_catalog_sweep": None,
    }
    raw: dict = {}
    if STATE_FILE.exists():
        try:
            parsed = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                raw = parsed
            else:
                print(
                    "AVISO: state.json no es un objeto JSON: se re-siembra "
                    "para no inundar de avisos (historial perdido).",
                    file=sys.stderr,
                )
        except Exception as e:
            # JSON truncado/corrupto: sin este aviso el pase se re-sembraba
            # en silencio y parecía que nunca había pasado nada.
            print(
                f"AVISO: state.json ilegible ({type(e).__name__}): se "
                "re-siembra para no inundar de avisos (historial perdido).",
                file=sys.stderr,
            )
    else:
        # state.json ausente pero var/ con restos de vida anterior (media,
        # stamps): posible pérdida de memoria. Se siembra igual para
        # no inundar, pero se avisa ALTO (no silencioso).
        try:
            rest = [p.name for p in DATA.iterdir() if p.name not in ("__pycache__",)]
        except OSError:
            # Best-effort si no podemos listar DATA.
            rest = []
        if rest:
            print(
                f"AVISO: sin state.json pero var/data no está vacío "
                f"({len(rest)} ficheros: posible pérdida de memoria). "
                "Se re-siembra en silencio para no inundar de avisos; "
                "revisa si esperabas historial.",
                file=sys.stderr,
            )
    if isinstance(raw, dict):
        for k in (
            "seen",
            "search_events",
            "title_search_tried",
            "search_used",
            "collide_used",
            "collide_map",
            "daily_cache",
            "daily_used",
            "events_meta",
        ):
            if isinstance(raw.get(k), dict):
                base[k] = raw[k]
        if isinstance(raw.get("last_catalog_sweep"), str):
            base["last_catalog_sweep"] = raw["last_catalog_sweep"]
        # seen corrupto (valores no-dict): descartar esas entradas, no
        # tratarlas como conocidas (un {"eid": 123} haría el evento
        # invisible para siempre). Lo mismo para search_events: una entrada
        # corrupta quedaría como novedad perpetua (nunca queueable).
        base["seen"] = {
            eid: rec for eid, rec in base["seen"].items() if isinstance(rec, dict)
        }
        base["search_events"] = {
            eid: rec
            for eid, rec in base["search_events"].items()
            if isinstance(rec, dict) and rec.get("event_id")
        }
        # dates corruptas (no-lista o mezcla): solo str válidas; si no es
        # lista, se borra la clave (se re-siembra la baseline sin avisar).
        for rec in base["seen"].values():
            if "dates" in rec:
                d = rec["dates"]
                rec["dates"] = (
                    sorted({x for x in d if isinstance(x, str)})
                    if isinstance(d, list)
                    else None
                )
                if rec["dates"] is None:
                    del rec["dates"]
        if raw.get("catalog_full_seen") is True:
            base["catalog_full_seen"] = True
    if base["catalog_full_seen"] and not base["seen"]:
        # Sin memoria (p. ej. seen vaciado a mano): siembra en vez de avisar
        # de todo el catálogo (nada de ráfaga de ~500 avisos).
        base["catalog_full_seen"] = False
    return base


def _write_text_atomic(path: Path, text: str) -> None:
    """Texto plano atómico (sellos): tmp único + rename."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        os.replace(tmp, path)
    except PermissionError:
        # Windows/lockers: reintento único antes de fallar
        time.sleep(1)
        os.replace(tmp, path)


def _write_json(path: Path, obj, indent: int | None = 1) -> None:
    """Escritura atómica tmp+rename: un crash a mitad no deja JSON truncado."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(
            json.dumps(obj, ensure_ascii=False, indent=indent), encoding="utf-8"
        )
        try:
            os.replace(tmp, path)
        except PermissionError:
            # Windows: destino abierto por otro proceso (antivirus/visor).
            time.sleep(1)
            os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            # Limpieza best-effort del tmp si falla la escritura.
            tmp.unlink(missing_ok=True)
        raise


def _clean_tmps() -> None:
    """Limpia tmp huérfanos de escrituras interrumpidas (`*.pid.tmp`).
    Solo con el lock cogido: ningún otro pase puede estar escribiendo."""
    try:
        for p in DATA.glob("*.tmp"):
            try:
                if p.is_file():
                    p.unlink(missing_ok=True)
            except OSError:
                # Best-effort: ignorar fallo al borrar un tmp concreto.
                pass
    except OSError:
        # Best-effort: ignorar si DATA no accesible.
        pass


QUEUE_FILE = DATA / "novelty_queue.json"


def _read_queue() -> list:
    """Lee la cola pendiente del pase anterior (crash a mitad de pase o de
    entrega). Si no hay, lista vacía.

    Una cola ilegible se APARTA a .bad y se avisa: antes se devolvía [] y el
    pase la sobrescribía en silencio, perdiendo avisos pendientes.
    """
    if not QUEUE_FILE.exists():
        return []
    try:
        raw = json.loads(QUEUE_FILE.read_text(encoding="utf-8-sig"))
    except Exception as e:
        print(
            f"AVISO: cola de avisos ilegible ({type(e).__name__}): se "
            "aparta a .bad; revisa si esperabas avisos pendientes.",
            file=sys.stderr,
        )
        with contextlib.suppress(OSError):
            QUEUE_FILE.replace(QUEUE_FILE.with_suffix(".bad"))
        return []
    if not isinstance(raw, list):
        print(
            "AVISO: cola de avisos corrupta (no es una lista): se aparta a .bad.",
            file=sys.stderr,
        )
        with contextlib.suppress(OSError):
            QUEUE_FILE.replace(QUEUE_FILE.with_suffix(".bad"))
        return []
    return raw


def _merge_queue(queue: list) -> list:
    """Fusiona la cola pendiente anterior (crash a mitad de pase o de
    entrega) con la nueva: lo viejo primero (orden cronológico), sin
    duplicar por URL (manda lo nuevo, que trae fechas al día)."""
    old = _read_queue()
    if not old:
        return queue

    def key(ev):
        return (ev.get("url") or ev.get("title")) if isinstance(ev, dict) else None

    fresh = {key(ev) for ev in queue if isinstance(ev, dict)}
    merged = [ev for ev in old if isinstance(ev, dict) and key(ev) not in fresh]
    if merged:
        print(
            f"📥 {len(merged)} avisos pendientes del pase anterior (no se pierden)",
            file=sys.stderr,
        )
    return merged + queue


def save_state(state: dict, dry_run: bool) -> None:
    """Guarda el estado en disco aplicando poda anti-crecimiento.

    Args:
        state: Diccionario de estado a persistir.
        dry_run: Si es True, no escribe nada en disco.
    """
    if dry_run:
        return
    # Poda anti-crecimiento: search_used solo 7 días, tried top 1000.
    # Las claves se filtran por forma de fecha: una clave corrupta no puede
    # expulsar días reales del orden lexicográfico.
    _day_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    try:
        days = sorted(
            k
            for k in state.get("search_used", {})
            if isinstance(k, str) and _day_re.match(k)
        )
        for k in days[:-7]:
            state["search_used"].pop(k, None)
        tried = state.get("title_search_tried", {})
        if isinstance(tried, dict) and len(tried) > 1000:
            for k in list(tried)[: len(tried) - 1000]:
                tried.pop(k, None)
        # search_events no tenía tope: crecía sin cota y, como forma parte de
        # `catalog`, impedía podar `seen` para siempre. 1000 es holgado.
        se = state.get("search_events", {})
        if isinstance(se, dict) and len(se) > 1000:
            for k in list(se)[: len(se) - 1000]:
                se.pop(k, None)
    except Exception:
        # Poda best-effort ante estado inesperado; seguimos guardando.
        pass
    DATA.mkdir(parents=True, exist_ok=True)
    _write_json(STATE_FILE, state, indent=None)


def _s(v) -> str:
    """str seguro para campos de la API (un int/dict donde va texto no
    puede tumbar el pase: se degrada a "" o a su repr)."""
    if isinstance(v, str):
        return v
    if v is None or v is False or v is True:
        return ""
    try:
        return str(v)
    except Exception:
        return ""


def _eid(v):
    """id de evento como str (un int no puede colisionar con claves str
    de `seen` ni romper `eid[:8]`). None si no hay."""
    if isinstance(v, str) and v:
        return v
    if isinstance(v, bool) or v is None:
        return None
    try:
        s = str(v)
        return s or None
    except Exception:
        return None


def norm_session(it: dict) -> dict:
    """Normaliza una sesión de la API al formato interno.

    Args:
        it: Diccionario con datos de sesión de la API.

    Returns:
        Diccionario normalizado con session_id, date, start, title y format.
    """
    if not isinstance(it, dict):
        it = {}
    return {
        "session_id": it.get("id"),
        "date": (_s(it.get("startAt")) or "")[:10],
        "start": _s(it.get("startAt")) or None,
        "title": _s(it.get("eventName")),
        "format": _s(it.get("eventFormat")) or None,
    }


def norm_event(ev: dict) -> dict:
    """Normaliza un evento de la API al formato interno.

    Args:
        ev: Diccionario con datos de evento de la API.

    Returns:
        Diccionario normalizado con event_id, name, venue, address, types,
        start, price_max y photos.
    """
    if not isinstance(ev, dict):
        ev = {}
    enc = ev.get("enclosure")
    enc = enc if isinstance(enc, dict) else {}
    # Campos que TRAE la API pero no se persisten: category/rating/
    # ratings_count (siempre nulos), format (siempre 'standard'), end
    # (sin uso) y price_min_sub (siempre 0). Se conserva types
    # (taxonomía real: Monólogo, Teatro…) por si un filtro futuro lo pide;
    # hoy no cuesta ni un request de más.
    # OJO: la API a veces manda null en vez de [] (types/photos): el `or []`
    # evita un TypeError que antes escapaba al watchdog.
    return {
        "event_id": _eid(ev.get("id")),
        "name": _s(ev.get("name")),
        "venue": _s(enc.get("name") if isinstance(enc, dict) else ""),
        "address": _s(enc.get("address") if isinstance(enc, dict) else ""),
        "types": [
            t.get("name")
            for t in (ev.get("types") or [])
            if isinstance(t, dict) and isinstance(t.get("name"), str)
        ],
        "start": _s(ev.get("startAt")),
        "price_max": ev.get("priceMaxTicket"),
        "photos": [
            AbonoAPI.photo_url(p.get("id", ""))
            for p in (ev.get("photos") or [])
            if isinstance(p, dict) and p.get("id")
        ],
    }


def _month_of(ev: dict, fallback: tuple[int, int]) -> tuple[int, int]:
    try:
        d = date.fromisoformat((ev.get("start") or "")[:10])
        return d.year, d.month
    except (ValueError, TypeError):
        return fallback


def _relative_photo(abs_path: str) -> str:
    """Ruta de cartel relativa a var/data (portable ante mudanzas)."""
    try:
        return str(Path(abs_path).relative_to(DATA).as_posix()) if abs_path else ""
    except ValueError:
        return abs_path


def _start_display(ev: dict) -> str:
    """Fecha/hora de inicio formateada, para usarla si no hay calendario."""
    if not isinstance(ev, dict):
        return ""
    start = _s(ev.get("start"))
    return _fmt_session(start[:10], start) if start else ""


_POSTER_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
_POSTER_MAX_BYTES = 12 * 1024 * 1024  # cartel anormalmente grande: se ignora


def _download_poster(ev: dict, dry_run: bool, api=None) -> str | None:
    """Descarga el cartel (foto PÚBLICA: GET anónimo, sin sesión ni cupo)
    a var/data/media y devuelve la ruta local.

    Cacheada por id (si ya está en disco, cero peticiones).
    Con `api` se guarda la cadencia humana antes de descargar (los carteles
    van al mismo host API: 20 GETs en ráfaga también son señal).
    Fail-soft: sin cartel, la alerta sale como texto.
    """
    if dry_run:
        return None
    if not ev:
        return None
    photos = ev.get("photos") or []
    if not photos or not isinstance(photos[0], str):
        return None
    url = photos[0]
    # Id del cartel: el segmento antes de /raw cuando existe; si no, hash de
    # la URL. Un fallback fijo ("raw") haría que TODOS los carteles
    # compartieran fichero de caché.
    parts = url.split("?")[0].rstrip("/").split("/")
    pid = parts[-2] if len(parts) >= 2 and parts[-1] == "raw" else parts[-1]
    if not re.fullmatch(r"[A-Za-z0-9_-]{4,}", pid or ""):
        pid = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
    pid = re.sub(
        r"[^A-Za-z0-9_-]", "_", pid
    )  # el id viene de la API: sin sorpresas en disco
    dest_dir = DATA / "media"
    for _ext in (".jpg", ".png", ".webp", ".gif"):
        _cached = dest_dir / f"{pid}{_ext}"
        try:
            if _cached.is_file() and _cached.stat().st_size > 1024:
                return str(_cached)  # caché: sin petición
        except OSError:
            pass
    try:
        if api is not None:
            with contextlib.suppress(Exception):
                api._pace()  # misma cadencia que la API: no ráfagas
        from curl_cffi import requests as crequests

        dest_dir.mkdir(parents=True, exist_ok=True)
        r = crequests.get(url, timeout=15, impersonate="chrome131")
        if r.status_code != 200 or len(r.content) <= 1024:
            return None
        if len(r.content) > _POSTER_MAX_BYTES:
            print(f"(cartel {pid} demasiado grande: sin foto)", file=sys.stderr)
            return None
        ctype = ""
        with contextlib.suppress(Exception):
            ctype = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
        if not ctype.startswith("image/"):
            # 200 con HTML/JSON (portal cautivo, error disfrazado): no es foto.
            print(
                f"(cartel {pid}: content-type {ctype or '?'} no es imagen)",
                file=sys.stderr,
            )
            return None
        dest = dest_dir / f"{pid}{_POSTER_EXT.get(ctype, '.jpg')}"
        # Escritura atómica: un corte a mitad no deja un JPG truncado que la
        # caché (size > 1024) daría por bueno para siempre.
        tmp = dest.with_name(f"{dest.name}.{os.getpid()}.tmp")
        try:
            tmp.write_bytes(r.content)
            os.replace(tmp, dest)
        except OSError:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            raise
        return str(dest)
    except Exception as e:
        print(f"(cartel no descargable: {e})", file=sys.stderr)
    return None


def _norm_terms(terms) -> tuple[str, ...]:
    out = []
    for term in terms:
        if isinstance(term, str):
            norm = norm_name(term)
            if norm:
                out.append(norm)
    return tuple(out)


def _venue_matches(ev: dict, terms=None) -> bool:
    """Sala configurada por subcadena normalizada (sin tildes/case).

    `terms` permite evaluar una regla concreta. True si no hay lista.
    Un término vacío no cuenta (un "..." no es comodín).
    """
    if terms is None or not terms:
        return True
    venue = norm_name(ev.get("venue") or "")
    if not venue:
        return False
    return any(term in venue for term in _norm_terms(terms))


def _type_matches(ev: dict, terms=None) -> bool:
    """Tipo configurado por componente exacto normalizado.

    "Teatro" casa con "Teatro / Teatro Musical"; "Música" NO casa con
    "Teatro Musical" (la subcadena daría un falso positivo).
    """
    if terms is None or not terms:
        return True
    raw = [t for t in (ev.get("types") or []) if isinstance(t, str)]
    full = {norm_name(t) for t in raw}
    parts: set[str] = set()
    for t in raw:
        for part in t.split("/"):
            norm = norm_name(part)
            if norm:
                parts.add(norm)
    return any(w in full or w in parts for w in _norm_terms(terms))


def _rule_matches_non_price(ev: dict, rule: dict) -> bool:
    """Criterios de sala/tipo de UNA regla (AND; listas OR internas)."""
    venues = rule.get("venues") or ()
    if venues and not _venue_matches(ev, venues):
        return False
    types = rule.get("types") or ()
    return not types or _type_matches(ev, types)


def _rule_matches(ev: dict, rule: dict) -> bool:
    """Una regla: todos sus campos presentes deben cumplirse (AND)."""
    if not any(k in rule for k in ("price_above", "venues", "types")):
        return False  # regla vacía: nunca un "todo" accidental
    if "price_above" in rule:
        price = ev.get("price_max")
        if not (
            isinstance(price, (int, float))
            and not isinstance(price, bool)
            and price > rule["price_above"]
        ):
            return False
    return _rule_matches_non_price(ev, rule)


def _event_excluded(ev: dict) -> bool:
    """True si el evento está en la lista negra (exclude_filters)."""
    if not isinstance(ev, dict) or not EXCLUDE_FILTERS:
        return False
    return any(_rule_matches(ev, rule) for rule in EXCLUDE_FILTERS)


def _event_matches(ev: dict) -> bool:
    """Filtro de aviso: reglas OR. Si `filters` está vacío, se avisa todo."""
    if not isinstance(ev, dict):
        return False
    if _event_excluded(ev):
        return False
    if not FILTERS:
        return True
    return any(_rule_matches(ev, rule) for rule in FILTERS)


def _rule_desc(rule: dict) -> str:
    parts = []
    if "price_above" in rule:
        parts.append(f"precio>{rule['price_above']:g}€")
    if rule.get("venues"):
        parts.append("salas " + "/".join(rule["venues"]))
    if rule.get("types"):
        parts.append("tipos " + "/".join(rule["types"]))
    return " y ".join(parts) or "sin criterios"


def _filter_desc() -> str:
    """Descripción legible del filtro activo (para stderr/avisos)."""
    if not FILTERS:
        return ""
    return " o ".join(
        f"[{i + 1}] ({_rule_desc(rule)})" for i, rule in enumerate(FILTERS)
    )


def fetch_months_and_link(
    api: AbonoAPI,
    months: set,
    catalog: dict,
    by_name: dict,
    state: dict,
    dry_run: bool,
    prefetched: dict | None = None,
) -> dict[str, list[str]]:
    """Calendario: 1 request POR MES (los meses base ya vienen precargados).

    Por mes: usa el calendario precargado o lo baja de la API. Al final, UN
    solo cruce sesiones↔catálogo offline (por título exacto) sobre todos los
    meses: así un evento enlazado en el mes 2 también recoge sus fechas del
    mes 1. Devuelve {eid: [fechas "YYYY-MM-DD HH:MM"]}.
    """
    today_s = _today_madrid().isoformat()
    dates_by_event: dict[str, set] = {}
    all_sessions: list[dict] = []
    for y, m in sorted(months):
        key = f"{y:04d}-{m:02d}"
        if (
            prefetched is not None
            and key in prefetched
            and isinstance(prefetched.get(key), dict)
        ):
            # Mes precargado en este mismo pase (0 requests).
            data = prefetched[key]
        else:
            try:
                data = api.month_calendar(y, m)
            except SessionDeadError:
                raise
            except (RateLimitedError, BlockedError):
                raise  # STOP: ni seguir sin fechas ni silenciarlo en rc=0
            except RuntimeError as e:
                print(
                    f"🗓 calendario {y}-{m:02d}: {e} (avisos saldrán sin fechas)",
                    file=sys.stderr,
                )
                continue
        items = data.get("items", []) if isinstance(data, dict) else []
        sessions = sorted(
            (norm_session(i) for i in items if isinstance(i, dict)),
            key=lambda e: (e["date"] or "", e["start"] or ""),
        )
        all_sessions.extend(sessions)
        print(
            f"🗓 calendario {y}-{m:02d}: {mdv2(str(len(sessions)))} sesiones",
            file=sys.stderr,
        )
    # Cruce offline ÚNICO sesiones ↔ eventos + recolección de fechas futuras.
    # Clave (date, start UTC): dos instantes distintos que caen en el
    # mismo minuto Madrid (cambio de hora) no se colapsan; se podan las
    # sesiones de hoy ya pasadas (comparar solo el día las avisaba).
    matched = 0
    now_hm = _now_madrid_hm()
    name_keys = list(by_name.keys())  # snapshot: 1 lista para N sesiones
    for s in all_sessions:
        ev, how = link_event(s["title"] or "", by_name, name_keys)
        if ev:
            s["event_id"] = ev["event_id"]
            s["venue"] = ev["venue"]
            s["price_max"] = ev["price_max"]
            matched += 1
            key = (s.get("date") or "", s.get("start") or "")
            fs = _fmt_session(*key)
            if fs >= now_hm or (not s.get("start") and key[0] >= today_s):
                dates_by_event.setdefault(ev["event_id"], set()).add(key)
    print(
        f"🗓 cruce: {mdv2(str(matched))} sesiones con sala "
        f"de {mdv2(str(len(all_sessions)))}",
        file=sys.stderr,
    )
    _dates_out = {
        eid: sorted({_fmt_session(d, st) for d, st in v})
        for eid, v in dates_by_event.items()
    }
    return _dates_out, all_sessions


def search_link_titles(
    api: AbonoAPI,
    catalog: dict,
    by_name: dict,
    all_sessions: list,
    state: dict,
    dry_run: bool,
    excluded: set | None = None,
    min_dates: int = 1,
) -> tuple[int, int]:
    """Search-link por título: dirigido multi-fecha y residual tras Daily.

    Solo considera títulos de sesiones que siguen SIN event_id y sin eventId
    en la caché diaria (ese calendario ya las resuelve a coste 0). Con
    ``min_dates`` > 1 solo busca títulos presentes en al menos esas fechas
    distintas y prioriza los de más fechas (mayor ahorro de calendarios).
    """
    today_s = _today_madrid().isoformat()
    tried = state.setdefault("title_search_tried", {})
    used = state.setdefault("search_used", {})
    search_events = state.setdefault("search_events", {})
    budget_left = SEARCH_BUDGET_DAY - _to_int(used.get(today_s, 0), 0)
    skip = excluded or set()
    daily_cache = state.get("daily_cache")

    seen_titles: dict[str, str] = {}
    dates_by_title: dict[str, set[str]] = {}
    for s in all_sessions:
        if not isinstance(s, dict) or s.get("event_id"):
            continue
        day = _s(s.get("date"))
        day_cache = daily_cache.get(day) if isinstance(daily_cache, dict) else None
        cached_entry = (
            day_cache.get(s.get("session_id"))
            if isinstance(day_cache, dict)
            else None
        )
        if isinstance(cached_entry, dict) and _eid(
            cached_entry.get("eventId") or cached_entry.get("event_id")
        ):
            continue
        # Un título que solo aparece en funciones pasadas no puede generar
        # avisos futuros: no gastes una búsqueda en él.
        if day and day < today_s:
            continue
        kk = title_norm(s.get("title") or "")
        if not kk or kk in by_name or kk in tried or kk in skip:
            continue
        seen_titles.setdefault(kk, s.get("title") or "")
        if day:
            dates_by_title.setdefault(kk, set()).add(day)

    candidates = list(seen_titles.items())
    if min_dates > 1:
        candidates = [
            (k, orig)
            for k, orig in candidates
            if len(dates_by_title.get(k, ())) >= min_dates
        ]
        # Sort estable: a igual número de fechas, orden de aparición.
        candidates.sort(key=lambda item: -len(dates_by_title.get(item[0], ())))

    n_linked = n_none = 0
    for k, orig in candidates:
        if budget_left <= 0:
            print(
                f"🔎 presupuesto de búsqueda agotado "
                f"({mdv2(str(len(candidates)))} títulos pendientes)",
                file=sys.stderr,
            )
            break
        used[today_s] = _to_int(used.get(today_s, 0), 0) + 1
        budget_left -= 1
        save_state(state, dry_run)
        try:
            found = [
                e
                for e in api.search(text=(orig or k)[:60], per_page=50)
                if isinstance(e, dict) and e.get("id")
            ]
        except SessionDeadError:
            raise
        except (RateLimitedError, BlockedError):
            raise
        except RuntimeError as e:
            print(f"buscar '{k[:40]}': {e} (sigo)", file=sys.stderr)
            continue
        hit = None
        if len(found) == 1:
            hit = found[0]
        elif found:
            exact_hits = [e for e in found if title_norm(e.get("name") or "") == k]
            if len(exact_hits) == 1:
                hit = exact_hits[0]
        eid = _eid(hit.get("id")) if hit else ""
        if eid:
            catalog[eid] = norm_event(hit)
            by_name[k] = catalog[eid]
            search_events.pop(eid, None)
            search_events[eid] = catalog[eid]
            n_linked += 1
            print(
                f"🔎 search-link '{mdv2(k[:40])}' -> '{mdv2(catalog[eid]['name'][:40])}'",
                file=sys.stderr,
            )
        else:
            n_none += 1
        tried[k] = eid
    if n_linked or n_none:
        print(
            f"🔎 búsquedas: {n_linked} enlazadas, {n_none} sin candidato",
            file=sys.stderr,
        )
    return n_linked, n_none


def _link_sessions_by_name(
    all_sessions: list,
    dates_by_event: dict,
    by_name: dict,
    daily_cache: dict | None,
    today_s: str,
) -> int:
    """Enlaza por título exacto las sesiones que siguen sin evento.

    No toca sesiones ya enlazadas ni pisa un ``eventId`` distinto que ya
    conozca la caché diaria: ese calendario es más preciso y resolverá
    después.
    """
    now_hm = _now_madrid_hm()
    name_keys = list(by_name.keys())
    cache = daily_cache if isinstance(daily_cache, dict) else {}
    linked = 0
    for s in all_sessions:
        if not isinstance(s, dict) or s.get("event_id"):
            continue
        ev, _how = link_event(s.get("title") or "", by_name, name_keys)
        if not isinstance(ev, dict):
            continue
        eid = _eid(ev.get("event_id") or ev.get("id"))
        if not eid:
            continue
        sid = s.get("session_id")
        day_cache = cache.get(s.get("date"))
        cached_entry = day_cache.get(sid) if isinstance(day_cache, dict) else None
        if isinstance(cached_entry, dict):
            cached_eid = _eid(
                cached_entry.get("eventId") or cached_entry.get("event_id")
            )
            if cached_eid and cached_eid != eid:
                continue
        s["event_id"] = eid
        s["venue"] = ev.get("venue")
        s["price_max"] = ev.get("price_max")
        fs = _fmt_session(s.get("date") or "", s.get("start"))
        if fs and fs >= (now_hm if len(fs) > 10 else today_s):
            prev = dates_by_event.get(eid) or []
            dates_by_event[eid] = sorted(set(prev) | {fs})
        linked += 1
    return linked


def _fix_collided_names(
    api: AbonoAPI,
    catalog: dict,
    all_sessions: list,
    dates_by_event: dict,
    novelty: set,
    state: dict,
    today_s: str,
    dry_run: bool,
) -> list[str]:
    """Colisiones de nombre: sesiones del calendario que el cruce rechazó.

    Dos eventos homónimos dejan sus sesiones del calendario SIN asignar (el
    cruce no sabe a cuál van) y el evento sale sin fechas aunque tenga
    funciones reales este mes. Se arregla con el DETALLE de cada evento
    (1 req c/u): devuelve las MISMAS sesiones por id, así que el cruce
    sesión→evento es exacto y único.

    El resultado se CACHEA en state["collide_map"][nombre_norm] =
    {eid: {session_id: "YYYY-MM-DD HH:MM"}}: cada pase reasigna esas fechas
    a coste 0 y SOLO refresca los detalles del grupo cuando el calendario
    trae sesiones de ese título desconocidas. Coste convergente: backlog de
    8 detalles/pase hasta vaciarlo; después ~0 (2/pase solo si un título
    homónimo publica funciones nuevas). Presupuesto diario por pase
    (COLLIDE_BUDGET_DAY); agotado o --dry-run, el pase sigue usando la
    caché sin requests. Devuelve los eids cuya caché refrescó este pase
    con fechas nuevas (la reinyección rutinaria de caché no se reporta).
    """
    by_group: dict[str, list[str]] = {}
    for eid, ev in catalog.items():
        if isinstance(ev, dict) and ev.get("event_id"):
            by_group.setdefault(title_norm(ev.get("name") or ""), []).append(eid)

    now_hm = _now_madrid_hm()  # 'YYYY-MM-DD HH:MM' (sirve también a fechas)
    used = state.setdefault("collide_used", {})
    stored_all = state.setdefault("collide_map", {})
    for gone in [k for k in stored_all if k not in by_group or len(by_group[k]) < 2]:
        stored_all.pop(gone, None)

    fixed: list[str] = []
    refetch: list[tuple[str, list[str], set]] = []
    for gg, eids in by_group.items():
        if len(eids) < 2:
            continue
        group_sessions = [
            s for s in all_sessions if title_norm(s.get("title") or "") == gg
        ]
        cal_ids = {s.get("session_id") for s in group_sessions if s.get("session_id")}
        if not cal_ids:
            continue
        cached = stored_all.get(gg) or {}
        # 1. Inyección desde caché (0 req): rutinaria, no se reporta.
        for eid in eids:
            mp = cached.get(eid) or {}
            fss = set()
            for sid, fs in mp.items():
                if sid in cal_ids and fs >= (now_hm if len(fs) > 10 else today_s):
                    fss.add(fs)
            prev = dates_by_event.get(eid) or []
            if fss - set(prev):
                dates_by_event[eid] = sorted(set(prev) | fss)
        # 2. ¿Sesiones del título que la caché no conoce? → refresco.
        known_ids = set()
        for mp in cached.values():
            known_ids.update(mp.keys())
        if cal_ids - known_ids:
            refetch.append((gg, eids, cal_ids))

    if not refetch:
        return fixed
    # Prioridad: grupos con novedad (el aviso necesita fechas YA), resto tras.
    refetch.sort(key=lambda t: 0 if set(t[1]) & novelty else 1)

    for gg, eids, cal_ids in refetch:
        if used.get(today_s, 0) >= COLLIDE_BUDGET_DAY:
            print(
                f"{chr(0x26A0)}️ presupuesto de desambiguación agotado: "
                f"{mdv2(str(len(refetch)))} grupos con sesiones nuevas "
                "sin resolver (se reintenta en el siguiente pase)",
                file=sys.stderr,
            )
            break
        for eid in eids:
            if used.get(today_s, 0) >= COLLIDE_BUDGET_DAY:
                break
            if dry_run:
                fixed.append(eid)  # candidato; caché no toca requests
                continue
            used[today_s] = _to_int(used.get(today_s, 0), 0) + 1
            try:
                r = api.api_get(f"web/events/{eid}/event_sessions_individuals")
                if r.status_code != 200:
                    raise RuntimeError(f"HTTP {r.status_code}")
                items = r.json().get("eventSessionsIndividuals") or []
            except SessionDeadError:
                raise
            except (RateLimitedError, BlockedError):
                raise  # STOP: ni seguir ni arriesgar una asignación falsa
            except RuntimeError as e:
                print(f"detalle {eid[:8]}: {e} (sigo)", file=sys.stderr)
                continue
            except Exception as e:  # JSON roto: no asignar a ciegas
                # Respuesta ilegible: no asignar datos parciales, seguimos.
                print(
                    f"detalle {eid[:8]}: respuesta ilegible ({type(e).__name__}: {e})",
                    file=sys.stderr,
                )
                continue
            # El detalle es la VERDAD del evento: REEMPLAZA su caché.
            mp = {}
            for s in items:
                if isinstance(s, dict) and s.get("id") and s.get("startAt"):
                    mp[_s(s["id"])] = _fmt_session(
                        _s(s["startAt"])[:10], _s(s["startAt"])
                    )
            stored_all.setdefault(gg, {})[eid] = mp
            fss = {
                fs
                for sid, fs in mp.items()
                if sid in cal_ids and fs >= (now_hm if len(fs) > 10 else today_s)
            }
            prev = dates_by_event.get(eid) or []
            if fss - set(prev):
                dates_by_event[eid] = sorted(set(prev) | fss)
                fixed.append(eid)
            already_ids = set()
            for other in eids:
                already_ids.update((stored_all.get(gg, {}).get(other) or {}).keys())
            if not (cal_ids - already_ids):
                break  # todo el título cubierto: no pidas más detalles
        print(
            f"🔗 colisión '{mdv2(gg[:40])}': {mdv2(str(len(eids)))} "
            "eventos resueltos por id de sesión",
            file=sys.stderr,
        )
    return fixed


def _resolve_unlinked_by_day(
    api: AbonoAPI,
    all_sessions: list,
    dates_by_event: dict,
    catalog: dict,
    state: dict,
    today_s: str,
    dry_run: bool,
    excluded: set[str] | None = None,
    by_name: dict | None = None,
) -> int:
    """Rescue unresolved sessions using rich daily calendar endpoint.

    The monthly endpoint only carries title + id + time, so some sessions
    never match (titles with dates, typos, deleted events...). The daily
    endpoint for one date carries ``eventId`` for every session that day, so
    it can link all unresolved sessions without guessing titles.

    Only days with unresolved sessions are fetched. Results are cached in
    ``state["daily_cache"]`` by date. ``excluded`` son los títulos
    normalizados con homónimos conocidos que no deben propagarse;
    ``by_name`` es el cruce exacto título→evento del calendario mensual.
    """
    daily_cache = state.setdefault("daily_cache", {})
    # Podar cache diaria antigua (>30 días) para no crecer sin cota.
    try:
        _cutoff = _today_madrid().toordinal() - 30
        for _k in list(daily_cache):
            try:
                _d = date.fromisoformat(_k)
                if (_today_madrid() - _d).days > 30:
                    daily_cache.pop(_k, None)
            except ValueError:
                pass
    except Exception:
        pass
    by_date = {}
    for s in all_sessions:
        if s.get("event_id") or not s.get("session_id") or not s.get("date"):
            continue
        by_date.setdefault(s["date"], []).append(s)

    # Títulos resueltos por el diario en este pase. Solo se propaga con
    # coincidencia normalizada EXACTA; un homónimo invalida la clave.
    title_links: dict[str, str] = {}
    ambiguous_titles: set[str] = set()
    propagated: list[dict] = []
    missing = object()

    def _drop_date_if_unused(eid: str, fs: str) -> None:
        """Quita `fs` de dates_by_event si ninguna otra sesión la sostiene."""
        if not fs:
            return
        vals = dates_by_event.get(eid)
        if not vals or fs not in vals:
            return
        for other in all_sessions:
            if not isinstance(other, dict) or other.get("event_id") != eid:
                continue
            ofs = _fmt_session(other.get("date") or "", other.get("start"))
            if ofs == fs:
                return
        rest = [x for x in vals if x != fs]
        if rest:
            dates_by_event[eid] = sorted(set(rest))
        else:
            dates_by_event.pop(eid, None)

    def _revert_propagations(key: str) -> int:
        """Revierte los enlaces propagados con `key`; devuelve cuántos."""
        reverted = 0
        for rec in list(propagated):
            if rec.get("key") != key:
                continue
            s = rec["session"]
            if s.get("event_id") != rec["eid"]:
                continue
            for field, prev in rec["prev"].items():
                if prev is missing:
                    s.pop(field, None)
                else:
                    s[field] = prev
            _drop_date_if_unused(rec["eid"], rec["fs"])
            propagated.remove(rec)
            reverted += 1
        return reverted

    def _register_title(key: str, eid: str) -> int:
        """Registra título→evento; devuelve propagaciones revertidas."""
        if (
            not key
            or not eid
            or key in ambiguous_titles
            or (excluded is not None and key in excluded)
        ):
            return 0
        prev = title_links.get(key)
        known = by_name.get(key) if isinstance(by_name, dict) else None
        known_eid = ""
        if isinstance(known, dict):
            known_eid = _eid(known.get("event_id") or known.get("id"))
        elif isinstance(known, str):
            known_eid = _eid(known)
        if (prev and prev != eid) or (known_eid and known_eid != eid):
            reverted = _revert_propagations(key)
            title_links.pop(key, None)
            ambiguous_titles.add(key)
            return reverted
        title_links.setdefault(key, eid)
        return 0

    now_hm = _now_madrid_hm()
    _today = today_s
    linked = 0
    # Presupuesto PERSISTENTE (por día natural): un pase no puede gastar el
    # tope completo; con 12 pases/día cubre cada cron como 1/12.
    daily_used = state.setdefault("daily_used", {})
    for gone in [k for k in daily_used if k != today_s]:
        daily_used.pop(gone, None)
    used_days = _to_int(daily_used.get(today_s, 0), 0)
    pass_used = 0
    budget_warned = False
    for date_str, unresolved in by_date.items():
        # `by_date` se construyó al principio: la propagación de una fecha
        # anterior puede haber enlazado ya todas las sesiones de esta.
        unresolved = [s for s in unresolved if not s.get("event_id")]
        if not unresolved:
            continue
        # Las funciones ya pasadas no pueden ser novedad ni generar aviso:
        # no gastes una llamada diaria en resolverlas.
        if date_str < today_s:
            continue
        ids = {s["session_id"] for s in unresolved}
        cached = daily_cache.get(date_str)
        cache_hit = isinstance(cached, dict) and ids.issubset(cached.keys())
        if not cache_hit:
            if dry_run:
                continue
            if (
                used_days >= DAILY_ENRICH_BUDGET_DAY
                or pass_used >= DAILY_ENRICH_BUDGET_PASS
            ):
                # Solo corta si hace falta una request: las fechas ya
                # cacheadas se siguen aplicando a coste 0.
                if not budget_warned:
                    pending = 0
                    for _d, _sessions in by_date.items():
                        if _d < today_s:
                            continue
                        _left = [x for x in _sessions if not x.get("event_id")]
                        if not _left:
                            continue
                        _cached = daily_cache.get(_d)
                        if not (
                            isinstance(_cached, dict)
                            and {
                                x["session_id"] for x in _left
                            }.issubset(_cached.keys())
                        ):
                            pending += 1
                    if used_days >= DAILY_ENRICH_BUDGET_DAY:
                        print(
                            f"{chr(0x26A0)}️ presupuesto diario de enriquecimiento "
                            f"agotado: {mdv2(str(pending))} fecha(s) "
                            "sin resolver (se reintentará mañana)",
                            file=sys.stderr,
                        )
                    else:
                        print(
                            f"{chr(0x26A0)}️ tope por pase de enriquecimiento "
                            f"agotado: {mdv2(str(pending))} fecha(s) "
                            "sin resolver (se reintentará en el siguiente pase)",
                            file=sys.stderr,
                        )
                    budget_warned = True
                continue
            used_days += 1
            pass_used += 1
            daily_used[today_s] = used_days
            # Persistir YA: si el pase muere después, la request sigue
            # contada y el siguiente pase no reabre el tope.
            save_state(state, dry_run)
            y, m, d = date_str.split("-")
            try:
                r = api.api_get(f"web/events_sessions_individuals/calendar/{y}/{m}/{d}")
                if r.status_code != 200:
                    raise RuntimeError(f"HTTP {r.status_code}")
                data = r.json()
                items = data.get("items", []) if isinstance(data, dict) else []
            except Exception as e:
                # Diario inaccesible/corrupto: seguimos sin bloquear el pase.
                print(f"calendario diario {date_str}: {e} (sigo)", file=sys.stderr)
                daily_cache[date_str] = {}
                continue
            cached = {}
            for it in items:
                if not isinstance(it, dict) or not it.get("id"):
                    continue
                entry = {
                    "eventId": _eid(it.get("eventId") or it.get("event_id")),
                    "eventName": _s(it.get("eventName") or it.get("name")),
                    "enclosureName": _s(it.get("enclosureName")),
                    "priceMaxTicket": it.get("priceMaxTicket"),
                    "photos": [
                        p.get("id")
                        for p in (it.get("photos") or [])
                        if isinstance(p, dict) and p.get("id")
                    ],
                    "startAt": _s(it.get("startAt")),
                }
                cached[it["id"]] = entry
            daily_cache[date_str] = cached

        if not isinstance(cached, dict) or not cached:
            continue

        # Resolver sesiones de ese día a partir de la cache.
        day_keys: set[str] = set()
        for s in unresolved:
            sid = s.get("session_id")
            entry = cached.get(sid) if isinstance(cached, dict) else None
            if not isinstance(entry, dict):
                continue
            eid = entry.get("eventId")
            if not eid:
                continue
            if eid not in catalog:
                # Evento no visto antes: lo incorporamos desde el diario.
                name = entry.get("eventName") or ("Evento " + eid[:8])
                pm = entry.get("priceMaxTicket")
                venue = entry.get("enclosureName") or ""
                photos = entry.get("photos") or []
                photo_urls = [AbonoAPI.photo_url(p) for p in photos if p]
                catalog[eid] = {
                    "event_id": eid,
                    "name": name,
                    "venue": venue,
                    "address": "",
                    "types": [],
                    "start": s.get("start") or entry.get("startAt"),
                    "price_max": pm,
                    "photos": photo_urls,
                }
                state.setdefault("search_events", {})[eid] = catalog[eid]
            ev = catalog.get(eid)
            if not isinstance(ev, dict):
                continue
            s["event_id"] = eid
            s["venue"] = ev.get("venue")
            s["price_max"] = ev.get("price_max")
            fs = _fmt_session(s.get("date") or "", s.get("start"))
            if fs and fs >= (now_hm if len(fs) > 10 else _today):
                prev = dates_by_event.get(eid) or []
                dates_by_event[eid] = sorted(set(prev) | {fs})
            linked += 1
            # Título de la sesión y nombre del item diario: ambos valen como
            # clave exacta para enlazar las demás fechas del mismo evento.
            for key in (
                title_norm(_s(s.get("title"))),
                title_norm(_s(entry.get("eventName"))),
            ):
                if not key:
                    continue
                linked -= _register_title(key, eid)
                if title_links.get(key) == eid:
                    day_keys.add(key)

        # Propagar SOLO por clave exacta a sesiones aún sin evento. Nunca se
        # toca un event_id existente y un homónimo deja la clave ambigua.
        if not day_keys:
            continue
        for s in all_sessions:
            if not isinstance(s, dict) or s.get("event_id"):
                continue
            key = title_norm(_s(s.get("title")))
            if not key or key not in day_keys:
                continue
            eid = title_links.get(key)
            if not eid:
                continue
            ev = catalog.get(eid)
            if not isinstance(ev, dict):
                continue
            # Si la caché de esa fecha ya conoce otro evento para la misma
            # sesión, no se pisa: se resolverá (y desambiguará) a su llegada.
            day_cache = daily_cache.get(s.get("date"))
            cached_entry = (
                day_cache.get(s.get("session_id"))
                if isinstance(day_cache, dict)
                else None
            )
            if isinstance(cached_entry, dict):
                cached_eid = cached_entry.get("eventId")
                if cached_eid and cached_eid != eid:
                    continue
            prev_vals = {
                field: s.get(field, missing)
                for field in ("event_id", "venue", "price_max")
            }
            s["event_id"] = eid
            s["venue"] = ev.get("venue")
            s["price_max"] = ev.get("price_max")
            fs = _fmt_session(s.get("date") or "", s.get("start"))
            if fs and fs >= (now_hm if len(fs) > 10 else _today):
                prev = dates_by_event.get(eid) or []
                dates_by_event[eid] = sorted(set(prev) | {fs})
            propagated.append(
                {
                    "session": s,
                    "key": key,
                    "eid": eid,
                    "fs": fs,
                    "prev": prev_vals,
                }
            )
            linked += 1
    return linked


# Alias por compatibilidad con variantes de nombre esperadas por tests.
resolve_unlinked_by_day = _resolve_unlinked_by_day
_resolve_unlinked = _resolve_unlinked_by_day
_resolve_unlinked_sessions = _resolve_unlinked_by_day


def _prune_media(max_days: int = 30) -> None:
    """Poda carteles de var/data/media más viejos de N días. Es caché
    (se redescarga sola). También poda screenshots de login con error
    (`login_*.png`), que si no se acumulan sin límite."""
    try:
        media = DATA / "media"
        if media.is_dir():
            cutoff = time.time() - max_days * 86400
            for p in media.iterdir():
                try:
                    if p.is_file() and p.stat().st_mtime < cutoff:
                        p.unlink(missing_ok=True)
                except OSError:
                    pass
    except OSError:
        pass
    try:
        cutoff = time.time() - max_days * 86400
        for p in DATA.glob("login_*.png"):
            try:
                if p.is_file() and p.stat().st_mtime < cutoff:
                    p.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


SEEN_RETENTION_DAYS = 180  # ausente del catálogo más de N días: se olvida
# (si vuelve, re-avisa como novedad; sin esto, `seen` crece sin cota).


def _seen_record_event(eid: str, rec: dict) -> dict | None:
    """Reconstruye el evento normalizado (campos de `norm_event`) desde una
    entrada de `state["seen"]`. None si el registro no es válido."""
    if not isinstance(rec, dict) or not isinstance(eid, str) or not eid:
        return None
    photos = rec.get("photos")
    if not isinstance(photos, list):
        photos = []
    types = rec.get("types")
    if not isinstance(types, list):
        types = []
    return {
        "event_id": eid,
        "name": _s(rec.get("title")),
        "venue": _s(rec.get("venue")),
        "address": _s(rec.get("address")),
        "types": [t for t in types if isinstance(t, str)],
        "start": _s(rec.get("start")),
        "price_max": rec.get("price"),
        "photos": [p for p in photos if isinstance(p, str)],
    }


def _sync_seen_metadata(rec: dict, ev: dict) -> None:
    """Vuelca la metadata necesaria para avisar/filtrar en una entrada de
    `seen` (sin tocar fechas ni marcas temporales)."""
    rec["title"] = ev.get("name") or ""
    rec["price"] = ev.get("price_max")
    rec["venue"] = ev.get("venue") or ""
    rec["address"] = ev.get("address") or ""
    rec["types"] = [t for t in (ev.get("types") or []) if isinstance(t, str)]
    rec["start"] = ev.get("start") or ""
    rec["photos"] = [p for p in (ev.get("photos") or []) if isinstance(p, str)]


def _catalog_from_state(state: dict) -> dict[str, dict]:
    """Catálogo (parcial) con lo que ya sabemos: `seen` + `events_meta` +
    `search_events`. `events_meta` recuerda también eventos filtrados/no
    sembrados para no volver a pedir catálogo por su título."""
    catalog: dict[str, dict] = {}
    seen = state.get("seen")
    if isinstance(seen, dict):
        for eid, rec in seen.items():
            ev = _seen_record_event(eid, rec)
            if ev is not None:
                catalog[eid] = ev
    for key in ("events_meta", "search_events"):
        extra = state.get(key)
        if isinstance(extra, dict):
            for eid, ev in extra.items():
                if isinstance(ev, dict):
                    fresh = dict(ev)
                    fresh.setdefault("event_id", eid)
                    catalog[eid] = fresh
    return catalog


def _fetch_catalog_listing(api: AbonoAPI) -> dict[str, dict]:
    """Catálogo COMPLETO paginado. Si la serie no llega completa, lanza
    RuntimeError (run neutro: nada de novedades/caídas falsas)."""
    listing: dict[str, dict] = {}
    complete = False
    page = 1
    while page <= CATALOG_MAX_PAGES:
        try:
            data = api.events_page(page, per_page=CATALOG_PER_PAGE)
        except SessionDeadError:
            raise
        except (RateLimitedError, BlockedError):
            raise  # STOP: ni catálogo parcial silencioso
        except RuntimeError as e:
            print(f"catálogo p{page}: {e} (interrumpo)", file=sys.stderr)
            break
        items = data.get("items", []) if isinstance(data, dict) else []
        if not items:
            if page == 1 and not listing:
                # p1 vacía = respuesta sospechosa (¿API caída a medias?),
                # no un catálogo legítimamente vacío: STOP con aviso.
                raise RuntimeError(
                    "catálogo p1 vacío (0 eventos): sin diff ni persistencia hoy"
                )
            complete = True
            break
        for ev in items:
            if not isinstance(ev, dict):
                continue
            eid = _eid(ev.get("id"))
            if eid:
                listing[eid] = norm_event(ev)
        print(
            f"📚 catálogo p{mdv2(str(page))}: +{mdv2(str(len(items)))} "
            f"(total {mdv2(str(len(listing)))})",
            file=sys.stderr,
        )
        total = data.get("total") if isinstance(data, dict) else None
        if (
            isinstance(total, int)
            and not isinstance(total, bool)
            and len(listing) >= total
        ):
            complete = True
            break
        if len(items) < CATALOG_PER_PAGE:
            complete = True
            break
        page += 1
    if not complete:
        # STOP + watchdog (con dedupe 12h el ruido de un blip es 1 aviso,
        # no una ráfaga). El mensaje dice DÓNDE se rompió.
        raise RuntimeError(
            f"catálogo incompleto en p{page} "
            f"({len(listing)} eventos vistos de "
            f"~{CATALOG_MAX_PAGES * CATALOG_PER_PAGE} con tope): "
            "nada se evalúa ni persiste hoy"
        )
    return listing


def _prefetch_months(
    api: AbonoAPI,
    months: set,
) -> dict[str, dict]:
    """Descarga los meses indicados (el diff de calendarios va ANTES de
    decidir si hace falta catálogo). Devuelve {clave 'YYYY-MM': data} para
    pasárselo a `fetch_months_and_link`."""
    out: dict[str, dict] = {}
    for y, m in sorted(months):
        key = f"{y:04d}-{m:02d}"
        try:
            data = api.month_calendar(y, m)
        except SessionDeadError:
            raise
        except (RateLimitedError, BlockedError):
            raise
        except RuntimeError as e:
            print(
                f"🗓 calendario {y}-{m:02d}: {e} (avisos saldrán sin fechas)",
                file=sys.stderr,
            )
            out[key] = {}
            continue
        out[key] = data if isinstance(data, dict) else {}
    return out


def _unknown_titles_in_months(
    prefetched: dict, known: set[str], today_s: str, now_hm: str
) -> list[str]:
    """Títulos de sesiones futuras que no casan con ningún evento conocido."""
    unknown: set[str] = set()
    for data in prefetched.values():
        if not isinstance(data, dict):
            continue
        for it in data.get("items") or []:
            if not isinstance(it, dict):
                continue
            s = norm_session(it)
            date_s = s.get("date") or ""
            if not date_s:
                continue
            start = s.get("start")
            if start:
                if _fmt_session(date_s, start) < now_hm:
                    continue  # función ya pasada: no es noticia
            elif date_s < today_s:
                continue
            key = title_norm(s.get("title") or "")
            if key and key not in known:
                unknown.add(key)
    return sorted(unknown)


def cmd_pass(api: AbonoAPI, dry_run: bool) -> int:
    """Ejecuta el pase de vigilancia (GitHub Actions).

    Orden: primero los 2 calendarios (mes actual + siguiente = 2 requests);
    el catálogo solo se pide si toca el barrido diario (una vez por día en
    Madrid) o si los calendarios traen títulos desconocidos. Las subidas de
    precio no avisan.

    Args:
        api: Cliente API autenticado.
        dry_run: Si es True, no escribe estado/colas en disco.

    Returns:
        Código de salida (0 si OK).
    """
    state = load_state()
    if not dry_run:
        _prune_media()
    today = _today_madrid()
    today_s = today.isoformat()
    now_hm = _now_madrid_hm()

    current = (today.year, today.month)
    nxt = (current[0] + (current[1] == 12), current[1] % 12 + 1)
    months = {current, nxt}

    # 0. Calendario primero (2 requests: mes actual + siguiente).
    listing: dict[str, dict] = {}
    catalog_fetched = False
    unknown_keys: list[str] = []
    prefetched = _prefetch_months(api, months)
    stub_catalog = _catalog_from_state(state)
    known_keys = {
        title_norm(ev.get("name") or "")
        for ev in stub_catalog.values()
        if isinstance(ev, dict) and title_norm(ev.get("name") or "")
    }
    # Títulos ya buscados (con o sin candidato) no se re-resuelven.
    tried_titles = state.get("title_search_tried")
    if isinstance(tried_titles, dict):
        known_keys |= {k for k in tried_titles if isinstance(k, str)}
    unknown_keys = _unknown_titles_in_months(
        prefetched, known_keys, today_s, now_hm
    )
    used_search = _to_int((state.get("search_used") or {}).get(today_s, 0), 0)
    if SEARCH_BUDGET_DAY - used_search <= 0:
        # Sin presupuesto de búsqueda, un título fuera del listado no se
        # podría resolver; evita pedir catálogo en bucle cada pase.
        unknown_keys = []
    sweep_due = (
        state.get("last_catalog_sweep") != today_s
        or not state.get("catalog_full_seen")
        or os.environ.get("ABONO_FORCE_NOVELTY", "").lower() in ("1", "true", "yes")
    )
    if unknown_keys and not sweep_due:
        print(
            f"🔎 {len(unknown_keys)} título(s) desconocido(s) en calendario: "
            "resuelvo con catálogo",
            file=sys.stderr,
        )
    if sweep_due or unknown_keys:
        print(
            "📚 barrido diario de catálogo" if sweep_due else "📚 catálogo on-change",
            file=sys.stderr,
        )
        listing = _fetch_catalog_listing(api)
        catalog_fetched = True
        # Memoria de metadatos del catálogo (independiente de `seen`:
        # los eventos filtrados no se siembran en seen pero su título
        # debe quedar conocido para no pedir catálogo cada pase).
        meta = state.get("events_meta")
        if not isinstance(meta, dict):
            meta = state["events_meta"] = {}
        for eid, ev in listing.items():
            if isinstance(ev, dict):
                meta[eid] = ev

    # 1. Mundo = lo ya conocido en `seen` (+ listing si se pidió catálogo).
    seen = state["seen"]
    catalog = _catalog_from_state(state)
    if catalog_fetched:
        catalog.update(state["search_events"])
        catalog.update(listing)
    present = (
        set(listing) | set(state.get("search_events") or {})
        if catalog_fetched
        else None
    )
    novelty = (
        [
            eid
            for eid in catalog
            if eid not in seen
            and (eid in listing or eid in (state.get("search_events") or {}))
        ]
        if catalog_fetched
        else []
    )
    if not state["catalog_full_seen"]:
        # Primer pase desde cero: SIEMBRA (600 avisos de golpe inundarían).
        for eid, ev in catalog.items():
            if isinstance(ev, dict):
                rec = {
                    "title": ev.get("name") or "",
                    "price": ev.get("price_max"),
                    "first_seen": today_s,
                    "last_seen": today_s,
                }
                _sync_seen_metadata(rec, ev)
                seen.setdefault(eid, rec)
        novelty = []
        print(
            f"🆕 0 novedades (primer pase: {mdv2(str(len(catalog)))} eventos sembrados)",
            file=sys.stderr,
        )
    elif catalog_fetched:
        print(
            f"🆕 *{mdv2(str(len(novelty)))} novedades* (diff de catálogo, 0 req extra)",
            file=sys.stderr,
        )
    else:
        print(
            "🆕 vigilancia de calendario (catálogo no solicitado)",
            file=sys.stderr,
        )

    _forced_test_ids = set()
    # Forzar una novedad (solo para pruebas manuales): marca el primer
    # evento del catálogo como novedad, aunque ya estuviera en `seen`.
    # No exige pasar el filtro: el aviso de prueba debe salir igual.
    if (
        os.environ.get("ABONO_FORCE_NOVELTY", "").lower() in ("1", "true", "yes")
        and catalog_fetched
        and state.get("catalog_full_seen")
        and not novelty
    ):
        for eid, ev in (listing or {}).items():
            if isinstance(ev, dict):
                seen.pop(eid, None)
                novelty.append(eid)
                _forced_test_ids.add(eid)
                print(
                    f"🧪 Forzando novedad de prueba: {ev.get('name')}",
                    file=sys.stderr,
                )
                break

    # 3. Calendario: SIEMPRE mes actual + siguiente (ya precargados)
    #    y, si hay novedades accionables, sus meses futuros (máx 2 extra).
    dates_by_event: dict[str, list[str]] = {}

    by_name: dict[str, dict] = {}
    excluded: set[str] = set()  # nombres ambiguos: no se re-añaden jamás
    collisions = 0
    for ev in catalog.values():
        if not isinstance(ev, dict):
            continue
        kk = title_norm(ev.get("name") or "")
        if not kk or kk in excluded:
            continue  # sin nombre no hay cruce; ambiguo ya descartado
        prev_ev = by_name.get(kk)
        if prev_ev is None:
            by_name[kk] = ev
        elif isinstance(prev_ev, dict) and prev_ev.get("event_id") != ev.get(
            "event_id"
        ):
            # Dos eventos distintos con el mismo nombre: se EXCLUYE la
            # clave. El `excluded` evita que un TERCER homónimo la
            # re-añada y vuelva a cruzar fechas ajenas.
            by_name.pop(kk, None)
            excluded.add(kk)
            collisions += 1
    if collisions:
        print(
            f"⚠️ {collisions} colisiones de nombre excluidas del cruce "
            "(esas fechas salen sin asignar)",
            file=sys.stderr,
        )

    forced_ids = getattr(state, "_forced_ids", set()) if False else set()
    # forced_ids se rellena en el bloque de fuerza de prueba (más abajo) antes
    # de llegar aquí; pero el bloque está antes, así que lo recuperamos de una
    # variable local. Usamos una lista en closure.
    actionable = [eid for eid in novelty if _event_matches(catalog.get(eid)) or eid in _forced_test_ids]
    if novelty and not actionable:
        # Todas las novedades se filtran: no se gastan búsquedas por algo que
        # no se va a avisar. El calendario actual+siguiente se baja igual
        # para vigilar fechas nuevas de eventos ya vistos.
        desc = _filter_desc() or "sin criterios"
        print(
            f"🆕 {len(novelty)} novedades fuera del filtro "
            f"({desc}): sin búsquedas; "
            "calendario actual+siguiente para fechas ya vistas",
            file=sys.stderr,
        )
    # None = los meses descargados (permite search-link de títulos no exactos
    # aunque no haya novedades accionables).
    search_months = None
    if actionable:
        month_set = sorted(
            {
                _month_of(catalog[eid], current)
                for eid in actionable
                if isinstance(catalog.get(eid), dict)
            }
        )
        # Un evento recurrente puede tener `startAt` de 2024/2025 y seguir
        # en cartel: pedir ese mes pasado devuelve 0 sesiones y deja sin
        # fechas a las novedades reales. Prioriza meses >= actual.
        upcoming = [m for m in month_set if m >= current]
        if not upcoming:
            # Todos los inicios son pasados: el calendario útil de las
            # novedades es el actual y el siguiente (ya están en `months`).
            upcoming = [current, nxt]
        elif any(m < current for m in month_set) and current not in upcoming:
            # Ongoing + otra novedad futura: search-link también en el mes
            # actual, como antes de la vigilancia permanente.
            upcoming = [current] + upcoming
        if len(upcoming) > 2:
            print(
                f"⚠️ novedades cubren {len(upcoming)} meses futuros; "
                "calendario de novedades solo de 2 (el resto sale sin fechas)",
                file=sys.stderr,
            )
            upcoming = upcoming[:2]
        search_months = set(upcoming)
        months.update(upcoming)
    elif unknown_keys:
        # Título desconocido aunque no haya novedades de catálogo accionables
        # (p. ej. evento fuera del listado por defecto): búsqueda residual.
        search_months = set(months)

    dates_by_event, all_sessions = fetch_months_and_link(
        api, months, catalog, by_name, state, dry_run, prefetched=prefetched
    )

    # 3a. Colisiones de nombre: sesiones del calendario que el cruce no
    #     atrevió a asignar → fechadas por id con el DETALLE del evento
    #     (1 req por evento homónimo; presupuesto diario COLLIDE_BUDGET_DAY).
    collided_fixed = _fix_collided_names(
        api,
        catalog,
        all_sessions,
        dates_by_event,
        set(novelty),
        state,
        today_s,
        dry_run,
    )
    if collided_fixed:
        print(
            f"🔗 {len(collided_fixed)} eventos de títulos homónimos "
            "fechados por id de sesión (detalle del evento)",
            file=sys.stderr,
        )

    # 3a-ter. Búsqueda dirigida: un título repetido en varias fechas se
    # resuelve con 1 request en vez de un calendario diario por fecha.
    if not dry_run:
        _nl, _nn = search_link_titles(
            api,
            catalog,
            by_name,
            all_sessions,
            state,
            dry_run,
            excluded,
            min_dates=2,
        )
        if _nl > 0:
            _linked = _link_sessions_by_name(
                all_sessions,
                dates_by_event,
                by_name,
                state.get("daily_cache"),
                today_s,
            )
            print(
                f"🔎 búsqueda dirigida multi-fecha: {_linked} funciones enlazadas",
                file=sys.stderr,
            )
            # Eventos nuevos descubiertos por la búsqueda: si el catálogo ya
            # tenía baseline, deben entrar como novedad para avisar. En el
            # primer pase se siembran en silencio como el resto.
            if state.get("catalog_full_seen"):
                for eid in catalog:
                    if eid not in seen and eid not in novelty:
                        novelty.append(eid)

    # 3a-bis. Funciones aún no enlazadas: enriquecer por día (endpoint diario)
    # para resolver por eventId real, sin fuzzy.
    daily_linked = _resolve_unlinked_by_day(
        api,
        all_sessions,
        dates_by_event,
        catalog,
        state,
        today_s,
        dry_run,
        excluded=excluded,
        by_name=by_name,
    )
    if daily_linked:
        print(
            f"📅 {daily_linked} funciones enlazadas por calendario diario",
            file=sys.stderr,
        )

    # Search-link residual por título SOLO tras Daily enrichment.
    # Esto evita búsquedas para títulos que Daily resuelve por eventId.
    if (search_months is not None) and not dry_run:
        _nl, _nn = search_link_titles(
            api, catalog, by_name, all_sessions, state, dry_run, excluded
        )
        if _nl or _nn:
            # Vincular ahora los eventos recién descubiertos a las sesiones.
            _link_sessions_by_name(
                all_sessions,
                dates_by_event,
                by_name,
                state.get("daily_cache"),
                today_s,
            )

    if state.get("catalog_full_seen") and catalog_fetched:
        visible_ids = {
            eid
            for eid in catalog
            if eid in listing or eid in (state.get("search_events") or {})
        }
        extra = [eid for eid in catalog if eid in visible_ids and eid not in seen]
        if extra:
            novelty = list(dict.fromkeys(novelty + extra))
            novelty.sort(
                key=lambda eid: (catalog.get(eid, {}) or {}).get("start") or "9999"
            )

    # 3b. Diff por FECHA en eventos ya vistos sobre los calendarios del pase
    # (actual+siguiente siempre; sin requests extra). Sin baseline: se siembra
    # en el paso 5 sin avisar (no inundar); el cambio se detecta en el
    # siguiente pase.
    updates: dict[str, list[str]] = {}  # eid -> fechas nuevas
    for eid, dates in dates_by_event.items():
        if eid in novelty or eid not in catalog or eid not in seen:
            continue
        ev = catalog.get(eid)
        if not isinstance(ev, dict) or not _event_matches(ev):
            continue  # fuera del filtro: sin aviso (baseline se siembra abajo)
        prev_raw = seen.get(eid)
        prev = prev_raw.get("dates") if isinstance(prev_raw, dict) else None
        if prev is None:
            continue  # sin baseline: la siembra del paso 5 lo cubre
        new = sorted(set(dates) - set(prev))
        if new:
            updates[eid] = new
    if updates:
        print(
            f"🆕 {len(updates)} eventos ya vistos con fechas nuevas "
            f"(diff sobre los calendarios del pase)",
            file=sys.stderr,
        )

    # 4. Filtro de aviso + cola (1 mensaje por evento: primero los nuevos,
    #    después fechas nuevas).
    queue: list[dict] = []
    queued_ids: set[str] = set()
    filtered_out = 0
    # Cuarentena: funciones del calendario que no se pudieron enlazar.
    unlinked_sessions = []
    for s in all_sessions:
        if not s.get("event_id"):
            unlinked_sessions.append(
                {
                    "session_id": s.get("session_id"),
                    "title": s.get("title"),
                    "date": s.get("date"),
                    "start": s.get("start"),
                }
            )
    if unlinked_sessions:
        print(
            f"⚠️ {len(unlinked_sessions)} funciones sin evento enlazado "
            "(ver var/data/unlinked_sessions.json)",
            file=sys.stderr,
        )
    stale_out = 0
    stale_ids: set[str] = set()
    pending_items = [(eid, None) for eid in novelty]
    pending_items += [
        (eid, updates[eid])
        for eid in sorted(updates, key=lambda e: updates[e][0])
    ]
    for idx, (eid, new_dates) in enumerate(pending_items):
        ev = catalog.get(eid)
        if not isinstance(ev, dict):
            continue
        price = ev.get("price_max")
        price_known = isinstance(price, (int, float)) and not isinstance(price, bool)
        if not _event_matches(ev) and eid not in _forced_test_ids:
            filtered_out += 1
            continue
        if new_dates is None:
            # Novedad SIN ninguna fecha futura conocida (re-listado de una
            # temporada cerrada, fichas con `start` del pasado...): aviso
            # inútil. Se SIEMBRA igual (paso 5): si le publican una función
            # avisará por fechas nuevas.
            _cands = list(dates_by_event.get(eid, []) or [])
            _start = _start_display(ev)
            if not _cands and _start:
                _cands = [_start]
            _hay_futura = any(d >= (now_hm if len(d) > 10 else today_s) for d in _cands)
            if not _hay_futura:
                stale_out += 1
                stale_ids.add(eid)
                continue
        if len(queue) >= QUEUE_CAP:
            print(
                f"⚠️ cola de avisos llena ({QUEUE_CAP}): "
                f"{len(pending_items) - idx} avisos sin enviar",
                file=sys.stderr,
            )
            break
        item = {
            "title": ev.get("name") or (eid[:8] if isinstance(eid, str) else "?"),
            "price": price if price_known else None,
            "types": [t for t in (ev.get("types") or []) if isinstance(t, str)],
            "venue": ev.get("venue") or "",
            "address": ev.get("address") or "",
            "dates": dates_by_event.get(eid, []),
            # Fallback si el calendario no cubre el mes o el título es ambiguo.
            "start_display": _start_display(ev),
            "url": f"https://www.abonoteatro.com/evento/{eid}",
            # Ruta RELATIVA a var/data: si la carpeta del repo se mueve,
            # la cola sigue valiendo (se resuelve contra ROOT al entregar).
            "photo": _relative_photo(_download_poster(ev, dry_run, api) or ""),
            # URL del cartel para poder redescargarla si la cola se reintenta
            # en un pase posterior (var/data/media no se persiste en GHA).
            "photos": [p for p in (ev.get("photos") or []) if isinstance(p, str)],
        }
        if new_dates is not None:
            item["new_dates"] = new_dates
        queue.append(item)
        queued_ids.add(eid)
        if isinstance(seen.get(eid), dict):
            seen[eid]["price"] = price  # el visto es el avisado, no el viejo

    # 5. Persistencia + salidas.
    if not dry_run:
        DATA.mkdir(parents=True, exist_ok=True)
        _write_json(
            DATA / "unlinked_sessions.json",
            {
                "date": today_s,
                "count": len(unlinked_sessions),
                "items": unlinked_sessions,
            },
        )
        omit = {eid for eid, _ in pending_items} - queued_ids
        omit -= stale_ids  # sin fecha futura: se SIEMBRA (no se avisa)
        present = (
            set(listing) | set(state.get("search_events") or {})
            if catalog_fetched
            else None
        )
        sync_ids = list(present) if catalog_fetched else []
        for eid in sync_ids:
            ev = catalog.get(eid)
            if not isinstance(ev, dict):
                continue
            _rec = seen.get(eid)
            if isinstance(_rec, dict):
                # Visto hoy aunque esté filtrado/desbordado: evita podar un
                # evento vivo solo porque no se avisó de él.
                _rec["last_seen"] = today_s
                _sync_seen_metadata(_rec, ev)
            if eid in omit:
                continue  # filtrado o desbordado: NO sembrar (si no,
                # jamás reavisaría aunque cambie; re-novedad mañana)
            if not isinstance(_rec, dict):
                _rec = {
                    "title": ev.get("name") or "",
                    "price": ev.get("price_max"),
                    "first_seen": today_s,
                    "last_seen": today_s,
                }
                _sync_seen_metadata(_rec, ev)
                seen[eid] = _rec
        # Baseline del diff por fecha: UNIÓN con lo ya visto (el pase solo
        # baja 2 meses; sobrescribir perdería los demás y el siguiente pase
        # los reportaría como "nuevos"). Se podan las pasadas: lo que ya
        # ocurrió no puede ser novedad (las de hoy se comparan con
        # hora+minuto; las sin hora, con el día). Sin catálogo en el pase
        # esto sigue actualizando las fechas de los eventos conocidos.
        for eid, ev in catalog.items():
            if not isinstance(ev, dict):
                continue
            if eid in dates_by_event and isinstance(dates_by_event[eid], list):
                _seen_rec = seen.get(eid)
                prev_d = _seen_rec.get("dates") if isinstance(_seen_rec, dict) else None
                merged = sorted(set(prev_d or []) | set(dates_by_event[eid]))
                if isinstance(seen.get(eid), dict):
                    seen[eid]["dates"] = [
                        d for d in merged if d >= (now_hm if len(d) > 10 else today_s)
                    ]
        if catalog_fetched:
            state["catalog_full_seen"] = True
            state["last_catalog_sweep"] = today_s
            meta = state.get("events_meta")
            if isinstance(meta, dict):
                # Solo se recuerda metadata de eventos NO sembrados en seen
                # (filtrados/desbordados); los vistos ya la llevan en seen.
                for _meta_id in list(meta):
                    if _meta_id not in (present or set()) or _meta_id in seen:
                        meta.pop(_meta_id, None)
        # Poda de memoria: ausente del mundo (catálogo+search) más de
        # SEEN_RETENTION_DAYS días → se olvida (si vuelve, re-avisa).
        # Sin esto, `seen` crece sin cota con eventos muertos.
        try:
            _today_d = date.fromisoformat(today_s)
            if catalog_fetched:
                for _gone in list(seen.keys()):
                    if _gone in (present or set()):
                        continue
                    _r = seen.get(_gone)
                    _ref = (
                        (_r.get("last_seen") or _r.get("first_seen"))
                        if isinstance(_r, dict)
                        else None
                    )
                    try:
                        _ref_d = date.fromisoformat(_ref) if isinstance(_ref, str) else None
                    except ValueError:
                        _ref_d = None
                    if _ref_d is None or (_today_d - _ref_d).days > SEEN_RETENTION_DAYS:
                        seen.pop(_gone, None)
        except Exception:
            # Poda best-effort: no debe tumbar el pase si falla.
            pass
        if catalog_fetched:
            _write_json(
                DATA / "events_catalog.json",
                {
                    "date": today_s,
                    "count": len(catalog),
                    "events": list(catalog.values()),
                },
            )
            # novelties.json es para inspección/depuración. Incluye las fechas
            # (o al menos el inicio) para que quien lo lea no se quede sin
            # ellas; la cola sigue siendo la fuente de entrega.
            _novelties_view = []
            for _nid in novelty:
                _ev = catalog.get(_nid)
                if not isinstance(_ev, dict):
                    continue
                _view = dict(_ev)
                _dates = list(dates_by_event.get(_nid, []) or [])
                _start = _start_display(_ev)
                _view["dates"] = _dates or ([_start] if _start else [])
                _view["dates_start_only"] = bool(not _dates and _start)
                _view["start_display"] = _start
                _novelties_view.append(_view)
            _write_json(
                DATA / "novelties.json",
                {
                    "date": today_s,
                    "count": len(_novelties_view),
                    "events": _novelties_view,
                },
            )
        _write_json(QUEUE_FILE, _merge_queue(queue))
    save_state(state, dry_run)
    _fdesc = _filter_desc()
    filter_note = f", filtro {_fdesc} (fuera: {filtered_out})" if _fdesc else ""
    print(
        f"*✅ Pase OK* — catálogo {mdv2(str(len(catalog)))} eventos, "
        f"{mdv2(str(len(novelty)))} novedades "
        f"(+{mdv2(str(len(updates)))} con fechas nuevas) → "
        f"{mdv2(str(len(queue)))} avisos{filter_note}"
        + (
            f", {mdv2(str(stale_out))} novedades sin fecha futura "
            "(sembradas, sin aviso)"
            if stale_out
            else ""
        )
        + (
            f", {mdv2(str(len(unlinked_sessions)))} funciones sin evento enlazado"
            if unlinked_sessions
            else ""
        ),
        file=sys.stderr,
    )
    return 0


# ─────────────────────── operación mínima del pase ───────────────────────
LOCK = DATA / "daily.lock"
LAST_RELOGIN = DATA / "last_relogin"  # sello de cooldown del relogin
LAST_FAIL = DATA / "last_fail_notify"  # dedupe del aviso de fallo (12 h)
DEDUPE_FAIL_S = 43200
# Señales definitivas de bloqueo: jamás se reloguea ante ellas (incluye
# rate-limit y challenge: un 429/bloqueo no lo cura ningún login).
BLOCK_RE = re.compile(
    r"captcha|challenge|bloquead|suspendid|too many|rate.?limit|\b429\b", re.IGNORECASE
)
# Semáforo de sesión muerta/recuperable (los mismos mensajes que emite
# api_client/scrape: "Reloguea…", "401 tras refresh", "sin accessToken",
# "Sin sesión:"). \breloguea\b para no casar con "no reintentar login".
DEAD_RE = re.compile(
    r"\breloguea\b|401 tras refresh|sin accessToken|Sin sesión:", re.IGNORECASE
)
# Líneas de progreso de Playwright (ruido para el aviso de fallo).
_PLAYWRIGHT_NOISE = re.compile(
    r"^(?:\d+\s*[×x]\s*|- |waiting |locator |attempting |retrying |done[ ,]|"
    r"scrolling |element |button |<html|<button|\.{3,})",
    re.IGNORECASE,
)
# Línea culpable del aviso de fallo (anclada a inicio de línea: evita
# falsos positivos con texto de usuario). Insensible a mayúsculas para
# cazar también "STOP"/"captcha" en cualquier caja.
# Incluye los textos propios de sesión muerta (sin accessToken/401/Sin sesión)
# para que el aviso lleve la causa y no solo "rc=2".
FAIL_RE = re.compile(
    r"^(?:STOP|ERROR|Sin sesión:|reloguea|401 tras refresh"
    r"|.*captcha|.*anti-bot)",
    re.MULTILINE | re.IGNORECASE,
)


def _acquire_lock():
    """Lock exclusivo del pase (fcntl POSIX / msvcrt Windows).

    Solape benigno: otro pase vivo → None → salida silenciosa, rc=0.
    Dos runs solapados = flag; mejor perder una pasada que multiplicarse.
    """
    DATA.mkdir(parents=True, exist_ok=True)
    fd = LOCK.open("a+b")
    try:
        fd.seek(0)  # el byte bloqueado debe ser el MISMO en todo proceso
        # (en "a+b" la posición inicial no está garantizada; sin seek cada
        # proceso bloquearía una región distinta y el lock no excluiría).
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        fd.close()
        return None


def _relogin_window_ok() -> bool:
    """Ventana diurna ES para el relogin automático (anti-ban)."""
    ventana = CFG.get("auto_relogin_window") or [7, 22]
    try:
        lo, hi = int(ventana[0]), int(ventana[-1])
    except (TypeError, ValueError, IndexError):
        lo, hi = 7, 22
    now, _ = _tz_madrid_now()
    return lo <= now.hour <= hi


def _credentials() -> tuple[str, str]:
    """Solo os.environ: en GitHub Actions vienen de los secretos del repo;
    el JSON de ajustes nunca lleva credenciales."""
    return (os.environ.get("ABONO_EMAIL") or "", os.environ.get("ABONO_PASSWORD") or "")


def _run_login() -> tuple[int, str]:
    """scripts/auth_login.py en headless (invisible; ver human.run_with_display)."""
    from human import run_with_display

    return run_with_display(
        [sys.executable, str(ROOT / "scripts" / "auth_login.py")],
        env=dict(os.environ),
        timeout=900,
        needs_display=False,
    )


def _maybe_relogin(text: str, dry_run: bool) -> tuple[bool, str]:
    """Un intento ÚNICO de login humano ante sesión muerta/sin sesión,
    SOLO si las guardas lo permiten. Devuelve (done, nota): la nota se
    loguea SIEMPRE y se añade al aviso de fallo si quedó en no-op."""
    if dry_run or not CFG.get("auto_relogin", True):
        return False, ""
    if BLOCK_RE.search(text or ""):
        return False, ""  # señal de bloqueo: jamás relogin
    email, password = _credentials()
    if not (email and password):
        return False, (
            "auto_relogin activo pero sin credencial: define "
            "ABONO_EMAIL/ABONO_PASSWORD en el entorno (secretos en Actions)"
        )
    if not _relogin_window_ok():
        return False, (
            "fuera de la ventana horaria ES (auto_relogin_window): "
            "no se reloguea de madrugada"
        )
    try:
        last = float(LAST_RELOGIN.read_text().strip())
        last = min(last, time.time())  # salto NTP no alarga el cooldown
        rest = last + float(CFG.get("relogin_cooldown_h", 12)) * 3600 - time.time()
        if rest > 0:
            return False, (
                f"cooldown de relogin activo: faltan {rest / 3600:.1f} h "
                "(borra var/data/last_relogin para forzar)"
            )
    except Exception:
        pass
    print(
        "[relogin] intento ÚNICO de login humano (scripts/auth_login.py, headless)",
        file=sys.stderr,
    )
    rc = -1  # si _run_login lanza (no devuelve rc), se sella igual: algo corrió
    try:
        rc, out = _run_login()
        if rc == 124:
            return False, "relogin: timeout (15 min) sin terminar el login"
        if rc == 10:
            # auth_login: cooldown activo, NO se intentó login. Si aquí se
            # sellara otra vez, cada pase alargaría el cooldown 12 h más y el
            # relogin automático no ocurriría nunca.
            return False, (
                "cooldown de relogin activo en auth_login: no se "
                "reintenta (borra var/data/last_relogin para forzar)"
            )
        if rc != 0:
            tail = [line for line in (out or "").splitlines() if line.strip()]
            # Los logs de progreso de Playwright no dicen nada: quédate con
            # la última línea "humana" (nuestros prints) y si no hay, la cruda.
            human = [line for line in tail if not _PLAYWRIGHT_NOISE.match(line.strip())]
            return False, (
                f"relogin falló (rc={rc}): "
                f"{(human or tail)[-1][:120] if (human or tail) else 'sin salida'}"
            )
        return True, "relogin OK"
    finally:
        # auth_login es el dueño del sello: lo estampa si hubo intento real
        # (0/3/5/7/9) y NO lo estampa si no lo hubo (2/4/6/8/10). Aquí solo
        # se sella lo que auth_login no pudo sellar (excepción, rc desconocido
        # o timeout): así un no-intento jamás alarga el cooldown.
        if rc not in (0, 2, 3, 4, 5, 6, 7, 8, 9, 10):
            with contextlib.suppress(OSError):
                _write_text_atomic(LAST_RELOGIN, str(time.time()))


def _notify_failure(
    rc: int,
    text: str,
    extra: str = "",
    dry_run: bool = False,
) -> None:
    """Watchdog: si el pase sale ≠0, aviso por stderr y por Telegram con
    dedupe 12 h (éxito = silencio). Nunca tumba el pase por avisar.
    En dry-run no se sella (no escribe var/data/*) ni se envía."""
    stamp = time.time()
    try:
        last = float(LAST_FAIL.read_text().strip())
        last = min(last, stamp)  # salto NTP hacia adelante no suprime avisos
        if stamp - last < DEDUPE_FAIL_S:
            return  # ya avisamos hace poco: no duplicar
    except Exception:
        pass
    bad = next((line for line in (text or "").splitlines() if FAIL_RE.match(line)), "")
    lines = [
        f"❌ ABONOTEATRO: pase con fallo ({_tz_madrid_now()[0]:%d/%m %H:%M})",
        f"rc={rc}",
    ]
    if bad:
        lines.append(bad.strip())
    if extra:
        lines.append(extra[:200])
    lines.append("_Si persiste: revisa el log del run o scripts/auth_login.py._")
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    alert = "\n".join(lines)
    print(alert)
    if dry_run:
        return
    with contextlib.suppress(OSError):
        _write_text_atomic(LAST_FAIL, str(stamp))
    try:
        import notify_alerts

        tok, chat = notify_alerts._telegram_credentials()
        ok, err = notify_alerts._send_telegram(alert, "", tok, chat)
        if not ok:
            print(f"ERROR avisando del fallo por Telegram: {err}", file=sys.stderr)
    except Exception as e:
        # El watchdog jamás puede tumbar el pase por fallar al avisar.
        print(f"ERROR avisando del fallo por Telegram: {e}", file=sys.stderr)


def _run_intent(dry_run: bool) -> tuple[int, str, str]:
    """Un intento del pase → (rc, texto_de_fallo, tipo).

    tipo "sesion": sin storage_state, 401 tras refresh, token muerto —
                   candidato a relogin reactivo.
    tipo "stop":   429/bloqueo/página rota — no lo cura ningún login.
    """
    try:
        api = AbonoAPI()
    except FileNotFoundError as e:
        text = f"Sin sesión: {e}"
        print(text, file=sys.stderr)
        return 2, text, "sesion"
    except (OSError, ValueError) as e:
        # Permisos/disco/ruta inválida: NO es "sin sesión" (un relogin no lo
        # curaría y podría pisar nada). STOP + watchdog, sin relogin.
        text = f"STOP: almacenamiento/sesión inaccesible ({e})"
        print(text, file=sys.stderr)
        return 1, text, "stop"
    try:
        return cmd_pass(api, dry_run), "", ""
    except SessionDeadError as e:
        text = f"reloguea (sesión muerta tras refresh): {e}"
        print(text, file=sys.stderr)
        return 1, text, "sesion"
    except RuntimeError as e:
        text = f"STOP: {e}"
        print(text, file=sys.stderr)
        if isinstance(e, (RateLimitedError, BlockedError)) or BLOCK_RE.search(str(e)):
            kind = "stop"  # 429/bloqueo: ningún login lo cura
        elif DEAD_RE.search(str(e)):
            kind = "sesion"
        else:
            kind = "stop"
        return 1, text, kind
    except Exception as e:  # red de seguridad: nunca traceback sin aviso...
        # Último recurso defensivo: logueamos traceback y devolvemos fallo controlado.
        traceback.print_exc()  # ...pero el traceback SÍ va al log
        text = f"STOP inesperado ({type(e).__name__}): {e}"
        print(text, file=sys.stderr)
        return 1, text, "stop"


def main() -> int:
    """Punto de entrada CLI del scraper.

    Returns:
        Código de salida del proceso.
    """
    try:  # consola Windows cp1252: sin esto, un emoji tumba el pase
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        # Defensivo en consolas sin soporte de reconfigure.
        pass
    ap = argparse.ArgumentParser(
        description="Catálogo y novedades de Abonoteatro (API)"
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="no escribe estado/colas (hace las mismas requests; no entrega)",
    )
    args = ap.parse_args()
    # Marca de corral para logs: fecha/hora del pase + separador.
    with contextlib.suppress(Exception):
        print(f"=== abonoteatro — pase {_now_madrid_hm()} ===", file=sys.stderr)

    fd = None
    try:
        try:
            fd = _acquire_lock()
        except OSError as e:
            _notify_failure(
                1,
                f"ERROR: no se puede abrir el lock ({e})",
                "",
                args.dry_run,
            )
            return 1
        if fd is None:
            return 0  # solape benigno: otro pase vivo → silencio, no se toca nada
        _clean_tmps()
        rc, text, kind = _run_intent(args.dry_run)
        note = ""
        if kind == "sesion":
            try:
                done, note = _maybe_relogin(text, args.dry_run)
            except Exception as e:  # el relogin tampoco puede tumbar el aviso
                # No debe impedir el aviso de fallo.
                done, note = False, f"relogin no ejecutable: {e}"
            print(f"[relogin] {note or 'sin acción'}", file=sys.stderr)
            if done:
                rc, text, _ = _run_intent(args.dry_run)  # segundo y ÚLTIMO intento
                if rc != 0:
                    note = f"relogin OK pero el re-run siguió fallando: {text[:120]}"
        if rc != 0:
            _notify_failure(rc, text, note, args.dry_run)
        if rc == 0 and not args.dry_run:
            try:
                import notify_alerts  # entrega la cola por Telegram

                drc = notify_alerts.main()
            except ImportError as e:
                _notify_failure(
                    1,
                    f"ERROR entrega de la cola (import): {e}",
                    "",
                    args.dry_run,
                )
                return 1
            except Exception as e:
                # Entrega defensiva: no debe dejar el proceso sin aviso.
                _notify_failure(
                    1,
                    f"ERROR entrega de la cola: {e}",
                    "",
                    args.dry_run,
                )
                return 1
            if drc != 0:
                _notify_failure(
                    drc,
                    "ERROR: entrega de la cola falló (ver stderr)",
                    "",
                    args.dry_run,
                )
                return drc
        return rc
    except SystemExit:
        raise  # ap.error() y ayuda: no convertir su rc
    except BaseException as e:  # Ctrl+C incluido: aviso antes de salir...
        try:
            traceback.print_exc()
            # dry_run también aquí: un Ctrl+C en simulación no debe escribir
            # el sello del watchdog.
            _notify_failure(
                1,
                f"STOP interrumpido ({type(e).__name__})",
                "",
                args.dry_run,
            )
        except Exception:
            # Último recurso: no debe fallar al salir.
            pass
        return 1
    finally:
        if fd is not None:
            fd.close()
        with contextlib.suppress(Exception):
            print(
                f"=== abonoteatro — fin de pase {_now_madrid_hm()} ===", file=sys.stderr
            )


if __name__ == "__main__":
    raise SystemExit(main())
