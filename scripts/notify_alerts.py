"""Entrega la cola de novedades `var/data/novelty_queue.json` por Telegram.

Envía cada evento directo por la Bot API (`sendPhoto` con caption o
`sendMessage`). Solo borra de la cola lo confirmado; si falla, lo deja para
el siguiente pase.

Modelo "una vez por evento": `scrape.py` encola cada evento NUEVO una única
vez (memoria `seen` del state) y este script es FORMATO + ENTREGA
(los filtros de precio/sala/tipo ya los aplicó el scrape).

- UN bloque por evento: texto con título en glifos bold, precio, sala (su
  nombre ES el link a Google Maps en sintaxis `[nombre](url)`; las
  coordenadas GPS no se muestran en ningún sitio, solo alimentan el link),
  tipo(s) de evento y URL de compra. El cartel (si existe) va como foto del
  mensaje con el texto como caption.
- Fechas: sección "Nuevas fechas:" (en negrita) y, si hay anteriores,
  "Ya anunciadas:" en plano (techo duro MAX_KNOWN: el resto va al pie). Cada
  fecha lleva el día de la semana al final,
  en español: `2026-11-05 19:30 (jueves)`. Un evento nuevo muestra todas sus
  fechas como nuevas. Si el calendario no cubrió el mes, se usa la fecha de
  inicio dentro de la sección que corresponda; si tampoco hay inicio,
  `📅 Fechas no disponibles`.
- El texto va en TEXTO PLANO (los glifos bold ya son negrita visual), con
  UNA excepción como link Markdown: la sala `[nombre](url de Maps)` (al
  copiar/reenviar se pierde el Maps; se conserva el nombre, que es lo
  informativo). La URL de COMPRA va CRUDA en su propia línea: al copiar o
  compartir el aviso a WhatsApp los enlaces de Telegram se quedan atrás
  (la etiqueta copia solo su texto) y WhatsApp solo detecta URLs crudas;
  en Telegram el texto también queda autoenlazado, así que el mismo bloque
  es coherente en los dos chats. Se presupuesta a 1000 unidades UTF-16:
  las APIs de chat recortan (o dan 400) y siempre quieres que el enlace
  de compra sobreviva al recorte.
- **Rutas relativas**: todo se resuelve desde `ROOT` (la raíz del repo).
  La ruta del cartel se calcula en runtime; no hay ninguna ruta fija en el
  código.
- **Sin cartel = texto**: si el evento no trae foto o la descarga falló, se
  envía solo el texto. NO se generan carteles con ffmpeg/Pillow ni
  similares.
- **Telegram**: credenciales por entorno: `TELEGRAM_BOT_TOKEN` y
  `TELEGRAM_CHAT_ID` (o sus equivalentes `ABONO_TELEGRAM_BOT_TOKEN` /
  `ABONO_TELEGRAM_CHAT_ID`). Semántica at-least-once.
- Éxito: stdout vacío (solo resumen por stderr). Fallo: `ERROR: ...` + rc 1
  y la cola no se pierde.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import sys
import unicodedata
import urllib.parse
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "var" / "data"
QUEUE_FILE = DATA / "novelty_queue.json"
DELIVERY_LOCK = DATA / "delivery.lock"
CAPTION_TOTAL = 1000  # presupuesto real: 24 unidades BAJO el límite 1024
TELEGRAM_API = "https://api.telegram.org"
TELEGRAM_PHOTO_MAX_BYTES = 10 * 1024 * 1024  # límite de sendPhoto
FOOTER_DATES = "📅 … y {} fechas más (ver link)"
MAX_KNOWN = 10  # techo duro de "Ya anunciadas": un recurrente con cientos
# de funciones no convierte el caption en una pared de ruido
# y deja margen (1024 - presupuesto 1000) para que un
# ejecutor que copia/añade texto no desborde el envío.


def _utf16_units(s: str) -> int:
    """Longitud del texto en unidades UTF-16 (como la miden las APIs de chat)."""
    return len(s.encode("utf-16-le")) // 2


def _truncate_text(s: str, units: int) -> str:
    """Recorte por unidades UTF-16 (los emojis cuentan 2; cortar por codepoints
    puede dejar el texto por encima del límite de las APIs de chat)."""
    if _utf16_units(s) <= units:
        return s
    out = []
    total = 0
    for ch in s:
        u = len(ch.encode("utf-16-le")) // 2
        if total + u > units:
            break
        out.append(ch)
        total += u
    return "".join(out).rstrip()


_BOLD_MAP = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789",
    "𝗔𝗕𝗖𝗗𝗘𝗙𝗚𝗛𝗜𝗝𝗞𝗟𝗠𝗡𝗢𝗣𝗤𝗥𝗦𝗧𝗨𝗩𝗪𝗫𝗬𝗭𝗮𝗯𝗰𝗱𝗲𝗳𝗴𝗵𝗶𝗷𝗸𝗹𝗺𝗻𝗼𝗽𝗾𝗿𝘀𝘁𝘂𝘃𝘄𝘅𝘆𝘇𝟎𝟏𝟐𝟑𝟒𝟓𝟔𝟕𝟖𝟗",
)
_GPS_COORD = re.compile(r"\s*\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]\s*")


def bold(s: str) -> str:
    """Negrita visual (glifos Unicode): el texto va en plano, sin markdown;
    estos glifos SÍ se ven bold. Solo letras (la URL queda ASCII).
    Tildes: NFD + base bold + diacrítico combinado (Á→𝐀́): sin esto la vocal
    con tilde quedaba sin negrita."""
    # NFC: se mantienen las tildes precompuestas (Á). Las vocales acentuadas
    # no se ponen en negrita (no hay glifo bold con acento en Unicode), pero
    # el acento queda bien colocado. La alternativa NFD (base bold + acento
    # combinado) desplaza el acento en Telegram.
    s = unicodedata.normalize("NFC", s or "")
    out = []
    for ch in s:
        if unicodedata.combining(ch):
            if out:
                out[-1] += ch
            else:
                out.append(ch)
        else:
            out.append(ch.translate(_BOLD_MAP))
    return "".join(out)


def _link_text(s: str) -> str:
    """Texto apto para dentro de un link Markdown: sin []() que lo romperían.
    (En líneas de texto plano el nombre va intacto; solo el link se sanea.)"""
    return s.replace("[", "").replace("]", "").replace("(", "").replace(")", "").strip()


def _oneline(s: str) -> str:
    """Una línea: saltos/tabuladores en título/sala romperían el layout del
    mensaje y podrían generar falsos positivos en el watchdog
    (FAIL_RE por línea). Lo no-str se degrada a "" (cola corrupta)."""
    if not isinstance(s, str):
        return ""
    return re.sub(r"\s+", " ", s).strip()


_WEEKDAYS_ES = (
    "Lunes",
    "Martes",
    "Miércoles",
    "Jueves",
    "Viernes",
    "Sábado",
    "Domingo",
)


def _with_weekday(date_str: str) -> str:
    """'2026-11-05 19:30' -> '2026-11-05 19:30 - Jueves' (es-ES, sin locale, primera mayúscula)."""
    m = re.match(r"^(\d{4}-\d{2}-\d{2})(?:\s|$)", date_str or "")
    if not m:
        return date_str
    try:
        d = date.fromisoformat(m.group(1))
    except ValueError:
        return date_str
    wd = unicodedata.normalize("NFD", _WEEKDAYS_ES[d.weekday()])
    return f"{date_str} - {unicodedata.normalize('NFC', wd)}"


import hashlib

_POSTER_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
_POSTER_MAX_BYTES = 12 * 1024 * 1024  # cartel anormalmente grande: se ignora


def _relative_photo(abs_path: str) -> str:
    """Ruta de cartel relativa a var/data (portable ante mudanzas)."""
    try:
        return str(Path(abs_path).relative_to(DATA).as_posix()) if abs_path else ""
    except ValueError:
        return abs_path


def _download_poster(ev: dict, dry_run: bool = False, api=None) -> str | None:
    """Descarga el cartel a var/data/media y devuelve la ruta local (fail-soft)."""
    if dry_run or not ev:
        return None
    photos = ev.get("photos") or []
    if not photos or not isinstance(photos[0], str):
        return None
    url = photos[0]
    parts = url.split("?")[0].rstrip("/").split("/")
    pid = parts[-2] if len(parts) >= 2 and parts[-1] == "raw" else parts[-1]
    if not re.fullmatch(r"[A-Za-z0-9_-]{4,}", pid or ""):
        pid = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
    pid = re.sub(r"[^A-Za-z0-9_-]", "_", pid)
    dest_dir = DATA / "media"
    for _ext in (".jpg", ".png", ".webp", ".gif"):
        _cached = dest_dir / f"{pid}{_ext}"
        try:
            if _cached.is_file() and _cached.stat().st_size > 1024:
                return str(_cached)
        except OSError:
            pass
    try:
        from curl_cffi import requests as crequests

        dest_dir.mkdir(parents=True, exist_ok=True)
        r = crequests.get(url, timeout=15, impersonate="chrome131")
        if r.status_code != 200 or len(r.content) <= 1024:
            return None
        if len(r.content) > _POSTER_MAX_BYTES:
            return None
        ctype = ""
        with contextlib.suppress(Exception):
            ctype = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
        if not ctype.startswith("image/"):
            return None
        dest = dest_dir / f"{pid}{_POSTER_EXT.get(ctype, '.jpg')}"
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




def _maps_link(address: str, venue: str = "") -> tuple[str, str]:
    """Devuelve (dirección limpia, link a Google Maps o "").

    Para que el link apunte al RECINTO exacto (y no a unas coordenadas
    sueltas que pueden caer en la calle), se busca por nombre de sala +
    dirección. Las coords [lat, lon] solo se usan como respaldo cuando no
    hay nombre de sala. Las coords NO se muestran en el texto.
    """
    clean = _GPS_COORD.sub("", address or "").strip().rstrip(",")
    venue_clean = _GPS_COORD.sub("", venue or "").strip()
    if venue_clean:
        query = venue_clean
        if clean:
            query = f"{venue_clean} {clean}"
        url = (
            "https://www.google.com/maps/search/?api=1&query="
            + urllib.parse.quote(query)
        )
        return clean, url
    m = _GPS_COORD.search(address or "")
    if m:
        url = (
            f"https://www.google.com/maps/search/?api=1&query={m.group(1)},{m.group(2)}"
        )
        return clean, url
    return clean, ""


LBL_NEW = f"🆕 {bold('Nuevas fechas:')}"
LBL_KNOWN = f"▪️ {bold('Ya anunciadas:')}"


def caption(ev: dict, new_dates=None) -> str:
    """Texto del mensaje: cabecera (título/precio/sala/dirección+Maps),
    fechas hasta agotar el presupuesto (pie con el nº restante) y URL
    de compra.

    new_dates: None (evento NUEVO) → todas las fechas bajo "Nuevas fechas".
    Lista (evento YA VISTO con fechas nuevas) → "Nuevas fechas" en negrita y
    "Ya anunciadas" con las anteriores en plano. Sin fechas nuevas → solo
    "Ya anunciadas".
    Lista vacía = None.

    "Ya anunciadas" lleva un TECHO DURO (MAX_KNOWN): se muestran las
    primeras N en orden de agenda y el resto va al pie "📅 … y N fechas
    más (ver link)". Doble contención: este techo y el presupuesto de
    unidades (head+fechas+pie+tail ≤ CAPTION_TOTAL); el recuento del pie
    suma las ocultas por techo Y las recortadas por presupuesto, para no
    mentir nunca en el "N".

    Aire: línea en blanco tras el título, tras el bloque de localización y
    ENTRE las secciones de fechas (tras la última fecha nueva, antes del
    rótulo "Ya anunciadas").
    La calle sobra: la localización es SOLO la sala, y su nombre es el
    link a Maps (`[sala](url)`). Sin sala pero con coordenadas, el link
    usa la dirección como texto (caso raro).
    """
    title_raw = _oneline(ev.get("title", "?"))
    # El título va en negrita nativa de Telegram (*...* en Markdown) para que
    # los acentos (Á, É, Í, Ó, Ú, Ñ…) se rendericen correctamente: los glifos
    # Unicode bold no tienen variantes acentuadas y el acento combinado se
    # desplazaba. Los caracteres especiales de Markdown se escapan para no
    # romper el parseo.
    title_md = title_raw.replace("\\", "\\\\").replace("*", "\\*").replace(
        "_", "\\_"
    ).replace("`", "\\`").replace("[", "\\[").replace("]", "\\]")
    head = [f"🎭 *{title_md}*", ""]
    loc = []
    price = ev.get("price")
    if isinstance(price, bool):
        pass  # bool es int en Python: True no es un precio
    elif isinstance(price, int) and not isinstance(price, bool):
        # Un int es finito por definición; math.isfinite(10**400) lanzaría
        # OverflowError y tumbaría el bloque (cola corrupta).
        try:
            float(price)  # representable como precio
        except (OverflowError, ValueError):
            pass
        else:
            loc.append(f"🎟️ Precio: {price:g}€")
    elif isinstance(price, float) and math.isfinite(price):
        loc.append(f"🎟️ Precio: {price:g}€")
    venue_raw = _oneline(ev.get("venue") or "")
    venue_clean = _GPS_COORD.sub("", venue_raw).strip()  # por si la sala trajera coords
    addr, maps = _maps_link(_oneline(ev.get("address") or ""), venue_raw)
    if not maps:
        # Las coords a veces vienen en la sala y no en la dirección.
        _, maps = _maps_link(venue_raw)
    if venue_clean and maps:
        loc.append(f"📍 [{_link_text(venue_clean)}]({maps})")
    elif venue_clean:
        loc.append(f"📍 {venue_clean}")
    elif maps:
        loc.append(f"📍 [{_link_text(addr) or 'Ver mapa'}]({maps})")
    raw_types = ev.get("types")
    if isinstance(raw_types, str):
        raw_types = [raw_types]
    event_types = [_oneline(t) for t in (raw_types or []) if isinstance(t, str)]
    event_types = [t for t in event_types if t]
    if event_types:
        loc.append("🏷️ " + ", ".join(event_types))
    if loc:
        head += loc + [""]
    tail = []
    url = re.sub(r"\s+", "", _oneline(ev.get("url")))
    if url:
        # URL CRUDA en su propia línea, SIN etiqueta de Markdown: al
        # copiar/reenviar a WhatsApp los enlaces de Telegram no salen del
        # chat, pero la URL en texto sí (y WhatsApp la detecta). En
        # Telegram un texto crudo con URL también queda clicable. La sala
        # mantiene su Markdown: el Maps es un extra, su nombre es lo
        # informativo.
        tail += ["", "🛒 Comprar entradas:", url]
    if isinstance(new_dates, str):
        new_dates = [new_dates]  # tolera un string suelto en la cola manual
    try:
        new_set = {_oneline(x) for x in (new_dates or []) if isinstance(x, str)}
    except TypeError:
        new_set = set()
    new_set.discard("")  # una fecha en blanco no destaca nada
    raw_dates = ev.get("dates")
    if isinstance(raw_dates, str):
        raw_dates = [raw_dates]  # tolera una sola fecha en la cola manual
    if not isinstance(raw_dates, list):
        raw_dates = []
    raw_dates = [_oneline(d) for d in raw_dates if isinstance(d, str)]
    raw_dates = list(dict.fromkeys(d for d in raw_dates if d))  # sin duplicados
    if not raw_dates:
        # Si el calendario no cubrió el mes (o el título es ambiguo), al
        # menos mostramos la fecha de inicio del evento; nunca inventamos
        # funciones que la API no ha dado.
        start = _oneline(ev.get("start_display") or "")
        if start:
            raw_dates = [start]
    # Un evento nuevo (sin `new_dates`) no tiene fechas "ya anunciadas":
    # todas las conocidas son nuevas. Un evento ya visto sin fechas nuevas
    # solo muestra las ya anunciadas.
    is_new_event = not new_set
    if is_new_event:
        dates_new = [f"📅 *{_with_weekday(d)}*" for d in raw_dates]
        dates_old = []
    else:
        dates_new = [f"📅 *{_with_weekday(d)}*" for d in raw_dates if d in new_set]
        dates_old = [f"📅 {_with_weekday(d)}" for d in raw_dates if d not in new_set]
        if new_set and not dates_new:
            # Pedían destacar fechas que no están: no inventar secciones.
            dates_new = []
            dates_old = [f"📅 {_with_weekday(d)}" for d in raw_dates]
    # Techo DURO de "Ya anunciadas", ANTES del presupuesto: primeras
    # MAX_KNOWN en orden de agenda; las demás van al recuento del pie.
    hidden_old = max(0, len(dates_old) - MAX_KNOWN)
    if hidden_old:
        dates_old = dates_old[:MAX_KNOWN]
    if dates_new and dates_old:
        date_lines = [LBL_NEW] + dates_new + [""] + [LBL_KNOWN] + dates_old
    elif dates_new:
        date_lines = [LBL_NEW] + dates_new
    elif dates_old:
        date_lines = [LBL_KNOWN] + dates_old
    else:
        date_lines = ["📅 Fechas no disponibles"]
    # Presupuesto O(n): prefijos de unidades (el bucle viejo re-codificaba
    # todo el mensaje por cada fecha candidata).
    budget = head + date_lines
    prefix = [0]
    for _ln in budget:
        prefix.append(prefix[-1] + _utf16_units(_ln))
    tail_sum = sum(_utf16_units(t) for t in tail)
    tail_n = len(tail)
    n_head, n_dates = len(head), len(date_lines)

    def _fits(i: int) -> bool:
        tot_hidden = (n_dates - i) + hidden_old  # recortadas + techo
        total = prefix[n_head + i] + tail_sum
        nlines = n_head + i + tail_n
        if tot_hidden:
            total += _utf16_units(FOOTER_DATES.format(tot_hidden))
            nlines += 1
        if nlines > 1:
            total += nlines - 1  # los \n de unión (una sola vez)
        return total <= CAPTION_TOTAL

    kept = 0
    for i in range(n_dates + 1):
        if _fits(i):
            kept = i
        else:
            break
    dropped = n_dates - kept
    dropped_total = dropped + hidden_old  # el pie informa del SUMO, sin mentir
    if dropped == n_dates and kept == 0 and not _fits(0):
        # Extremo: ni cabecera+URL caben. Se recorta el TÍTULO (nunca el
        # tail: la URL de compra manda) hasta que quepa, en unidades UTF-16.
        # Terminación garantizada: cada vuelta acorta t, y con 1 char o
        # menos se rinde a "🎭 …".
        t = title_raw
        first = f"🎭 {bold(t)}"
        while t:
            if _utf16_units("\n".join([first] + head[1:] + tail)) <= CAPTION_TOTAL:
                break
            if len(t) <= 1:
                t = ""
                first = "🎭 …"
                break
            t = t[: (len(t) * 3) // 4].rstrip()
            first = f"🎭 {bold(t)}".rstrip() + "…"
        lines = [first] + head[1:] + tail
        if dropped_total:
            _foot = FOOTER_DATES.format(dropped_total)
            if (
                _utf16_units("\n".join([first] + head[1:] + [_foot] + tail))
                <= CAPTION_TOTAL
            ):
                lines = [first] + head[1:] + [_foot] + tail
    else:
        lines = head + date_lines[:kept]
        if dropped_total:
            lines.append(FOOTER_DATES.format(dropped_total))
        lines += tail
    msg = "\n".join(lines)
    if url and _utf16_units(msg) > CAPTION_TOTAL:
        # Última red (inalcanzable en teoría): recorta cabecera, la URL manda.
        # Nota: si la URL sola supera el presupuesto, sale igual (documentado).
        tail_text = "\n".join(tail)
        allow = CAPTION_TOTAL - _utf16_units(tail_text) - 1
        msg = (
            _truncate_text("\n".join(lines[: len(lines) - tail_n]), max(allow, 0))
            + "\n"
            + tail_text
        )
    return msg


def format_one(ev: dict) -> tuple[str, str]:
    """Formatea UN bloque (texto + ruta de cartel o "") por evento. Si trae
    `new_dates` (evento ya visto con fechas nuevas), el caption lo maqueta
    en secciones."""
    text = caption(ev, ev.get("new_dates"))
    photo = ev.get("photo")
    if not isinstance(photo, (str, Path)) or not str(photo):
        photo = None  # cola corrupta: sin foto válida, aviso como texto
    # La cola guarda rutas relativas a var/data (portables).
    photo_path = None
    if photo:
        # Con ruta absoluta, pathlib la devuelve tal cual. Se expanden ~
        # y variables por si la cola se editó a mano.
        photo_path = DATA / Path(os.path.expandvars(os.path.expanduser(str(photo))))
    if photo_path:
        try:
            ok = photo_path.is_file() and photo_path.stat().st_size > 0
        except OSError:
            ok = False
        if not ok:
            photo_path = None  # fail-soft: sin cartel, aviso como texto
    # Reintento en un pase posterior (cola persistida sin media/): intenta
    # redescargar el cartel desde la URL cacheada en el evento.
    if photo_path is None:
        photos = ev.get("photos")
        if isinstance(photos, list) and photos:
            ev["photo"] = _relative_photo(
                _download_poster(ev, False) or ""
            )
            new_photo = ev.get("photo")
            if new_photo:
                candidate = DATA / Path(
                    os.path.expandvars(os.path.expanduser(str(new_photo)))
                )
                try:
                    if candidate.is_file() and candidate.stat().st_size > 0:
                        photo_path = candidate
                except OSError:
                    photo_path = None
    return text, str(photo_path) if photo_path else ""


def _quarantine(source: Path) -> None:
    """Aparta la cola corrupta a .bad sin perder evidencia (replace
    sobrescribe en Windows, rename no)."""
    try:
        source.replace(source.with_suffix(".bad"))
    except OSError:
        with contextlib.suppress(OSError):
            source.unlink(missing_ok=True)


def _write_queue_atomic(queue: list) -> None:
    """Reescribe la cola sin dejar un JSON truncado si el proceso muere."""
    QUEUE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = QUEUE_FILE.with_name(f"{QUEUE_FILE.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(
            json.dumps(queue, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        os.replace(tmp, QUEUE_FILE)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def _acquire_delivery_lock():
    """Lock exclusivo de entrega (fcntl POSIX / msvcrt Windows).

    Evita que dos procesos entreguen la misma cola a la vez. Si otro proceso
    ya está entregando, se devuelve None y el segundo sale en silencio (rc 0).
    """
    DATA.mkdir(parents=True, exist_ok=True)
    fd = DELIVERY_LOCK.open("a+b")
    try:
        fd.seek(0)  # el byte bloqueado debe ser el MISMO en todos los procesos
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


def _read_queue() -> list | None:
    """Lee la cola en disco sin reclamarla (solo se recorta lo confirmado).

    Devuelve la lista o None si está corrupta (se cuarentena).
    """
    source = QUEUE_FILE
    if not source.exists():
        return []
    try:
        # utf-8-sig: una cola editada a mano con Bloc de notas/PowerShell
        # puede llevar BOM; no debe cuarentenarse por eso.
        queue = json.loads(source.read_text(encoding="utf-8-sig"))
    except Exception as e:
        print(
            f"ERROR: cola de novedades ilegible: {e} (se cuarentena)", file=sys.stderr
        )
        _quarantine(source)
        return None
    if not isinstance(queue, list):
        print(
            "ERROR: cola corrupta (no es una lista): se cuarentena sin enviar",
            file=sys.stderr,
        )
        _quarantine(source)
        return None
    if not queue:
        source.unlink(missing_ok=True)
        return []
    return queue


def _save_pending(pending: list) -> None:
    """Guarda lo que aún no se ha entregado; si no queda nada, borra la cola."""
    if pending:
        _write_queue_atomic(pending)
    else:
        QUEUE_FILE.unlink(missing_ok=True)


def _telegram_credentials(
    token: str | None = None, chat_id: str | None = None
) -> tuple[str, str]:
    """Credenciales Telegram: argumento > ABONO_TELEGRAM_* > TELEGRAM_*."""
    tok = (
        token
        or os.environ.get("ABONO_TELEGRAM_BOT_TOKEN")
        or os.environ.get("TELEGRAM_BOT_TOKEN")
        or ""
    ).strip()
    chat = (
        chat_id
        or os.environ.get("ABONO_TELEGRAM_CHAT_ID")
        or os.environ.get("TELEGRAM_CHAT_ID")
        or ""
    ).strip()
    return tok, chat


def _telegram_post(url: str, *, data: dict, files: dict | None = None):
    """POST a la Bot API (aislado para poder testear sin red).

    curl_cffi no acepta `files=`: hay que armar un `CurlMime` y pasarlo como
    `multipart=`. Los campos de `data` los añade curl_cffi automáticamente
    (ver utils.py: multipart.addpart por cada clave de data).
    """
    from curl_cffi import requests as crequests
    from curl_cffi import CurlMime

    if files:
        mime = CurlMime()
        try:
            for name, spec in files.items():
                # spec: (filename, content, mime) o dict
                if isinstance(spec, dict):
                    filename = spec.get("filename") or spec.get("name") or name
                    content = spec.get("content") or spec.get("data")
                    ctype = spec.get("content_type") or spec.get("mime")
                else:
                    filename, content, ctype = spec[0], spec[1], spec[2] if len(spec) > 2 else None
                mime.addpart(
                    name=name,
                    data=content if isinstance(content, (bytes, bytearray)) else bytes(content),
                    filename=filename,
                    content_type=ctype,
                )
            return crequests.post(url, data=data, multipart=mime, timeout=30)
        finally:
            # curl_cffi no cierra el mime automáticamente; liberar.
            with contextlib.suppress(Exception):
                mime.close()
    return crequests.post(url, data=data, timeout=30)




def _chat_data(chat_id, field, msg, parse_mode):
    data = {"chat_id": chat_id, field: msg}
    if parse_mode:
        data["parse_mode"] = parse_mode
    return data


def _send_telegram(
    text: str, photo: str, token: str, chat_id: str, parse_mode: str = "Markdown"
) -> tuple[bool, str]:
    """Envía UN aviso por la Bot API: foto+caption o solo texto.

    Nunca incluye el token en los mensajes de error (el token va en la URL).
    """
    if not token or not chat_id:
        return False, "faltan TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID"
    msg = (text or "").rstrip()
    try:
        if photo:
            p = Path(photo)
            try:
                size = p.stat().st_size if p.is_file() else 0
            except OSError:
                size = 0
            if size <= 0:
                photo = ""
            elif size > TELEGRAM_PHOTO_MAX_BYTES:
                return False, "cartel demasiado grande para Telegram (>10 MB)"
            else:
                ext = p.suffix.lower().lstrip(".")
                mime = {
                    "png": "image/png",
                    "webp": "image/webp",
                    "gif": "image/gif",
                }.get(ext, "image/jpeg")
                r = _telegram_post(
                    f"{TELEGRAM_API}/bot{token}/sendPhoto",
                    data=_chat_data(chat_id, "caption", msg, parse_mode),
                    files={"photo": (p.name, p.read_bytes(), mime)},
                )
                return _telegram_result(r)
        r = _telegram_post(
            f"{TELEGRAM_API}/bot{token}/sendMessage",
            data=_chat_data(chat_id, "text", msg, parse_mode),
        )
        return _telegram_result(r)
    except Exception as e:
        detail = str(e)
        if token:
            detail = detail.replace(token, "***")
        return False, f"telegram: {_oneline(detail)[:300]}"


def _telegram_result(r) -> tuple[bool, str]:
    """Interpreta la respuesta JSON de la Bot API (`ok: true` = enviado)."""
    try:
        payload = r.json()
    except Exception:
        payload = {}
    status = getattr(r, "status_code", 0)
    if status == 200 and isinstance(payload, dict) and payload.get("ok") is True:
        return True, ""
    desc = ""
    if isinstance(payload, dict):
        desc = payload.get("description") or payload.get("error") or ""
    if not desc:
        try:
            desc = (r.text or "")[:200]
        except Exception:
            desc = ""
    return False, _oneline(f"telegram: HTTP {status} {desc}".strip())[:300]


def _deliver_remote(send_fn, label: str) -> int:
    """Entrega la cola con un emisor push (Telegram), conservando lo que no
    se confirme (at-least-once)."""
    queue = _read_queue()
    if queue is None:
        return 1
    if not queue:
        return 0
    pending = list(queue)
    sent = skipped = failed = 0
    while pending:
        ev = pending[0]
        if not isinstance(ev, dict) or not ev.get("title"):
            pending.pop(0)
            skipped += 1
            try:
                _save_pending(pending)
            except OSError as e:
                print(f"ERROR guardando la cola: {e}", file=sys.stderr)
                return 1
            continue
        try:
            text, photo = format_one(ev)
        except Exception as e:
            # Un evento venenoso no bloquea la cola: se descarta con aviso.
            pending.pop(0)
            failed += 1
            title = _oneline(str(ev.get("title", "?")))[:80]
            print(
                f"ERROR formateando «{title}»: {type(e).__name__}: {e}", file=sys.stderr
            )
            try:
                _save_pending(pending)
            except OSError as e2:
                print(f"ERROR guardando la cola: {e2}", file=sys.stderr)
                return 1
            continue
        if not photo:
            # Es normal: el evento no tiene foto o la descarga falló. No se
            # genera ni se inventa un cartel; el aviso sale como texto.
            title = _oneline(str(ev.get("title", "?")))[:80]
            print(
                f"[{label}] «{title}» sin cartel (no hay foto válida); "
                "envío solo texto.",
                file=sys.stderr,
            )
        ok, err = send_fn(text, photo)
        if not ok:
            failed += 1
            title = _oneline(str(ev.get("title", "?")))[:80]
            print(f"ERROR entregando «{title}»: {err}", file=sys.stderr)
            # El evento actual y los siguientes quedan pendientes. Un fallo
            # de red/Telegram no debe machacar la API en este mismo pase.
            try:
                _save_pending(pending)
            except OSError as e:
                print(f"ERROR guardando la cola: {e}", file=sys.stderr)
            break
        pending.pop(0)
        sent += 1
        try:
            _save_pending(pending)
        except OSError as e:
            # El aviso ya salió; si no se pudo recortar la cola, el siguiente
            # pase podría duplicarlo. Preferible a perderlo en silencio.
            print(
                f"ERROR guardando la cola tras enviar «{_oneline(str(ev.get('title', '?')))[:80]}»: "
                f"{e}",
                file=sys.stderr,
            )
            return 1
    if skipped:
        print(
            f"AVISO: {skipped} eventos sin título dropeados (cola corrupta).",
            file=sys.stderr,
        )
    if sent or failed:
        print(
            f"[{label}] enviados={sent} fallidos={failed} descartados={skipped}",
            file=sys.stderr,
        )
    return 1 if failed else 0


def _deliver_telegram(token: str, chat_id: str) -> int:
    """Entrega la cola por la Bot API de Telegram (at-least-once)."""
    return _deliver_remote(
        lambda text, photo: _send_telegram(text, photo, token, chat_id),
        "telegram",
    )


def main(
    telegram_token: str | None = None,
    telegram_chat_id: str | None = None,
) -> int:
    """Punto de entrada; ``scrape.py`` lo llama al terminar el pase."""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    try:
        fd = _acquire_delivery_lock()
    except OSError as e:
        print(f"ERROR: no se puede abrir el lock de entrega: {e}", file=sys.stderr)
        return 1
    if fd is None:
        return 0  # otro proceso está entregando: solape benigno
    try:
        token, chat_id = _telegram_credentials(telegram_token, telegram_chat_id)
        if not token or not chat_id:
            print(
                "ERROR: faltan TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID",
                file=sys.stderr,
            )
            return 1
        return _deliver_telegram(token, chat_id)
    finally:
        fd.close()
