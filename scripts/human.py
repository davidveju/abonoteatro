"""Utilidades de emulación humana + fábrica de navegador anti-detección.

Técnicas 2026 aplicadas:
- Navegador persistente: Chrome real si existe; si no, Chromium completo
  con `channel="chromium"` (nuevo headless, sin el `headless_shell`), y solo
  como último recurso el bundled. Login en headless por defecto (invisible):
  el login es esporádico (~1 cada 12 h como mucho, normalmente 1 al día) y
  el headless moderno rinde igual (mismo render). `--headed` lo muestra para
  depurar.
- Fingerprint consistente: mismo locale (es-ES), timezone (Europe/Madrid),
  viewport humano, geolocalización Madrid, mismos headers Sec-CH-UA.
- Parche mínimo de huellas de automatización (webdriver, plugins, languages,
  chrome.runtime) vía add_init_script (IIFE: el string se evalúa tal cual,
  una function-expression suelta nunca se invocaría).
  OJO: no sobre-spoofear (hardware real, canvas/WebGL intactos); con Chrome
  real basta un parche ligero.
- Biometría conductual: ratón en curvas Bézier, tecleo con jitter por tecla,
  scroll rápido al elemento + hover antes de click, pausas de "lectura".
- Cadencia con jitter: nunca intervalos fijos (metrónomo = bot).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from app_config import CFG, default_ua

STEALTH_INIT_SCRIPT = r"""
(() => {
  // 0. IIFE: add_init_script EVALÚA el string como script tal cual; una
  //    function-expression suelta nunca se invocaría (webdriver seguiría true).
  // 1. Oculta el flag clásico de automatización (en Chrome real es false).
  try { Object.defineProperty(navigator, 'webdriver', { get: () => false, configurable: true }); } catch (e) {}
  // 2. chrome.runtime realista (en headless no existe)
  try {
    if (!window.chrome || !window.chrome.runtime) {
      window.chrome = { runtime: {}, loadTimes: function(){}, csi: function(){}, app: {} };
    }
  } catch (e) {}
  // 3. Plugins: solo parchear si vienen vacíos (Chromium bundled). En
  //    Chrome real navigator.plugins YA es creíble y tocarlo delata.
  //    El array se cachea en window (un getter nuevo por acceso delata)
  //    y lleva item/namedItem/length como un PluginArray de verdad.
  try {
    if (!navigator.plugins || navigator.plugins.length === 0) {
      window.__abPlugins = window.__abPlugins || (() => {
        const items = [1, 2, 3, 4, 5].map((n) => ({
          name: 'Chrome PDF Plugin',
          description: 'Portable Document Format',
          filename: 'internal-pdf-viewer',
        }));
        items.item = (i) => items[i] || null;
        items.namedItem = (n) => items.find((p) => p.name === n) || null;
        try { Object.defineProperty(items, 'length', { value: items.length, configurable: true }); } catch (e2) {}
        return items;
      })();
      Object.defineProperty(navigator, 'plugins',
        { get: () => window.__abPlugins, configurable: true });
    }
  } catch (e) {}
  // 4. Idiomas coherentes con es-ES (el locale del contexto ya fija es-ES;
  //    esto solo refuerza si el navegador lo permite)
  try { Object.defineProperty(navigator, 'languages', { get: () => ['es-ES', 'es', 'en-US', 'en'], configurable: true }); } catch (e) {}
  // 5. Hardware: NO spoofear. El valor real de la máquina es estable entre
  //    runs y cualquier override aleatorio rompería la consistencia.
  // 6. Coherencia de plataforma: si la UA dice Windows/macOS en un host
  //    Linux, navigator.platform / userAgentData.platform deben decir lo
  //    mismo (incluida la vía async getHighEntropyValues).
  try {
    const _ua = navigator.userAgent || '';
    const _plat = navigator.platform || '';
    let _wantPlat = null, _wantUAD = null;
    if (/Windows NT/.test(_ua) && !/Win/.test(_plat)) {
      _wantPlat = 'Win32'; _wantUAD = 'Windows';
    } else if ((/Macintosh/.test(_ua) || /Mac OS X/.test(_ua)) && !/Mac/.test(_plat)) {
      _wantPlat = 'MacIntel'; _wantUAD = 'macOS';
    }
    if (_wantPlat) {
      Object.defineProperty(navigator, 'platform', { get: () => _wantPlat, configurable: true });
      if (navigator.userAgentData) {
        window.__abUAD = window.__abUAD || new Proxy(navigator.userAgentData, {
          get: (t, p) => {
            if (p === 'platform') return _wantUAD;
            if (p === 'getHighEntropyValues') {
              return (hints) => t.getHighEntropyValues(hints).then((v) => Object.assign({}, v, { platform: _wantUAD }));
            }
            const v = Reflect.get(t, p);
            return (typeof v === 'function') ? v.bind(t) : v;
          }
        });
        Object.defineProperty(navigator, 'userAgentData',
          { get: () => window.__abUAD, configurable: true });
      }
    }
  } catch (e) {}
})();
"""

# Args que eliminan los delatores más comunes de Playwright/Chromium.
BROWSER_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--disable-infobars",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-dev-shm-usage",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
]


async def human_sleep(a: float = 1.0, b: float = 2.5) -> None:
    """Pausa con jitter uniforme. Nunca usar sleep() fijo en este proyecto."""
    lo, hi = sorted((max(0.0, a), max(0.0, b)))
    await asyncio.sleep(random.uniform(lo, hi))


async def reading_pause(short: bool = False) -> None:
    """Pausa de 'lectura' entre páginas: 3-9s (corta 1.5-4s)."""
    await human_sleep(1.5, 4.0) if short else await human_sleep(3.0, 9.0)


def pick_viewport() -> dict:
    """Elige el viewport a usar para el navegador.

    Usa configuración o variable de entorno ABONO_VIEWPORT si es válida,
    de lo contrario usa un valor estable por defecto.

    Returns:
        Diccionario con 'width' y 'height'.
    """
    # ESTABLE por defecto: cambiar de resolución en cada run con las mismas
    # cookies es señal de bot. Solo varía vía config (viewport) o entorno.
    override = (CFG.get("viewport") or os.getenv("ABONO_VIEWPORT", "") or "").strip()
    if override:
        m = re.fullmatch(r"(\d{1,4})x(\d{1,4})", override.lower().replace(" ", ""))
        if m and 800 <= int(m.group(1)) <= 2560 and 500 <= int(m.group(2)) <= 1440:
            return {"width": int(m.group(1)), "height": int(m.group(2))}
        print(f"ABONO_VIEWPORT='{override}' no válido, uso fijo.", file=sys.stderr)
    return {"width": 1536, "height": 864}


def pick_ua() -> str:
    """Elige el User-Agent a usar para el navegador.

    Prioriza configuración, variable de entorno ABONO_UA o el valor por defecto.

    Returns:
        Cadena User-Agent.
    """
    # Intencionadamente estable: config, entorno o el fijado por defecto.
    return CFG.get("user_agent") or os.getenv("ABONO_UA") or default_ua()


def _client_hints(ua: str) -> dict:
    """Cabeceras Sec-CH-UA coherentes con la UA fijada.

    Si fijamos la UA a Chrome/131 pero dejamos las pistas que genera el
    binario real (p. ej. Chrome/14x), la propia peticion se delata por
    contradiccion (UA vs client hints). Se pinean a la misma version; el
    fingerprint TLS (chrome131 en curl_cffi) ya va en esa linea.
    Toggle: ABONO_PIN_CLIENT_HINTS=0 (o "pin_client_hints": false).
    """
    raw = os.getenv("ABONO_PIN_CLIENT_HINTS", "")
    if raw:
        enabled = raw.strip().lower() in ("1", "true", "yes", "on")
    else:
        enabled = bool(CFG.get("pin_client_hints", True))
    if not enabled:
        return {}
    m = re.search(r"Chrome/(\d+)", ua or "")
    if not m:
        return {}
    major = m.group(1)
    return {
        "Sec-CH-UA": f'"Not_A Brand";v="8", "Chromium";v="{major}", "Google Chrome";v="{major}"',
        "Sec-CH-UA-Mobile": "?0",
        "Sec-CH-UA-Platform": _platform_of(ua),
    }


def _platform_of(ua: str) -> str:
    """Plataforma declarada en las client hints (coherente con la UA)."""
    if "Linux" in ua or "X11" in ua:
        return '"Linux"'
    if "Macintosh" in ua or "Mac OS X" in ua:
        return '"macOS"'
    return '"Windows"'


def context_options() -> dict:
    """Genera opciones de contexto para Playwright con huella coherente.

    Returns:
        Diccionario con user_agent, viewport, locale, timezone, geolocalización,
        headers y flags de dispositivo.
    """
    vp = pick_viewport()
    ua = pick_ua()
    headers = {
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
        "Upgrade-Insecure-Requests": "1",
    }
    headers.update(_client_hints(ua))
    return {
        "user_agent": ua,
        "viewport": vp,
        "screen": {"width": vp["width"], "height": vp["height"]},
        "locale": "es-ES",
        "timezone_id": "Europe/Madrid",
        "geolocation": {"longitude": -3.7038, "latitude": 40.4168},  # Madrid
        "color_scheme": "light",
        "device_scale_factor": 1,
        "has_touch": False,
        "is_mobile": False,
        "extra_http_headers": headers,
    }


def _is_root() -> bool:
    try:
        return os.geteuid() == 0  # Linux; en Windows lanza AttributeError
    except AttributeError:
        return False


def _is_missing_browser_error(msg: str) -> bool:
    """¿El error es que falta el binario del navegador (no otro fallo)?"""
    msg = (msg or "").lower()
    return (
        "has not been found" in msg
        or "executable doesn't exist" in msg
        or "is not found" in msg
        or "not installed" in msg
    )


def _is_sandbox_error(msg: str) -> bool:
    msg = (msg or "").lower()
    return "sandbox" in msg or "zygote" in msg


def _resolve_channel() -> str | None:
    """Chrome real si existe; si no, Chromium completo (nuevo headless).

    ABONO_BROWSER_CHANNEL=chrome|chromium|bundled para forzar.
    Playwright 1.49+ acepta ``channel="chromium"``: usa el Chromium completo
    en el nuevo headless, sin depender del ``chromium_headless_shell``.
    ``bundled``/``chromium`` se mapean a ese canal; el llamador todavía puede
    caer a ``None`` (headless shell) si el Chromium completo no está.
    """
    forced = (
        (
            os.getenv("ABONO_BROWSER_CHANNEL", "").strip()
            or CFG.get("browser_channel")
            or "chrome"
        )
        .strip()
        .lower()
    )
    if forced in ("chromium", "bundled"):
        return "chromium"
    if forced not in ("chrome",) and not forced.startswith(("chrome-", "msedge")):
        print(f"ABONO_BROWSER_CHANNEL='{forced}' no válido, uso auto.", file=sys.stderr)
        return "chrome"
    return forced  # "chrome" (o canal explícito): el llamador cae a Chromium si falta


async def launch_human_browser(
    pw, *, headless: bool = True, profile_dir: str | None = None
):
    """Lanza navegador persistente con la máxima indetectabilidad disponible.

    Devuelve (context, channel_efectivo): si hubo fallback a bundled,
    el canal efectivo es None (no el pedido).
    Headless por defecto (invisible): el login es esporádico y el Chromium
    moderno rinde igual en headless (mismo motor, mismo render). `--headed`
    lo muestra para depurar; en un host sin display, headed necesita X
    (xvfb-run) y falla con error claro.
    - Si no hay Chrome, fallback a Chromium completo (`channel="chromium"`)
      con los mismos parches + perfil persistente; si tampoco está, al
      bundled/headless shell.
    - Como root añade --no-sandbox (obligatorio en contenedores); como
      no-root lo omite porque es detectable.
    """
    if (
        not headless
        and sys.platform not in ("win32", "darwin")
        and not display_available()
    ):
        raise RuntimeError(
            "sin display para el navegador headed: instala xvfb "
            "(apt-get install -y xvfb) o arranca Xvfb :99 con "
            "DISPLAY=:99"
        )
    if profile_dir is None:
        profile_dir = str(
            Path(__file__).resolve().parent.parent / "var" / "profile" / "chrome"
        )
    os.makedirs(profile_dir, exist_ok=True)
    opts = context_options()
    args = list(BROWSER_ARGS)
    if _is_root() and "--no-sandbox" not in args:
        args.append("--no-sandbox")  # solo corriendo como root (contenedores)
    channel = _resolve_channel()
    # Continuidad de huella: si este perfil ya logueó con otra UA (p. ej.
    # cookies creadas en Windows reutilizadas en un contenedor Linux),
    # avisar: cambiar de UA bajo las mismas cookies es señal.
    with contextlib.suppress(Exception):
        _warn_ua_drift(opts.get("user_agent", ""))

    async def _launch(channel_name: str | None):
        return await pw.chromium.launch_persistent_context(
            user_data_dir=profile_dir,
            channel=channel_name,
            headless=headless,
            args=args,
            ignore_default_args=["--enable-automation"],
            **opts,
        )

    # Orden de preferencia:
    #   1. el canal pedido (Chrome real por defecto)
    #   2. Chromium completo con channel="chromium" (nuevo headless,
    #      NO usa chromium_headless_shell)
    #   3. bundled/headless shell (None), solo si el completo no está
    # El fallback anterior iba directo de Chrome a None y, en contenedores
    # con Chromium completo pero sin shell, volvía a fallar.
    if channel is None:
        attempts = ["chromium", None]
    else:
        attempts = [channel]
        if channel != "chromium":
            attempts.append("chromium")
        attempts.append(None)
    context = None
    effective = channel
    last_missing = None
    for candidate in attempts:
        for retry_sandbox in (False, True):
            try:
                context = await _launch(candidate)
            except Exception as e:
                msg = str(e)
                if _is_missing_browser_error(msg):
                    last_missing = e
                    break  # siguiente canal
                if (
                    not retry_sandbox
                    and _is_sandbox_error(msg)
                    and "--no-sandbox" not in args
                ):
                    # Contenedor no-root sin userns: reintentar sin sandbox.
                    print(
                        "Sandbox del navegador bloqueado (¿contenedor "
                        "no-root?): reintento con --no-sandbox.",
                        file=sys.stderr,
                    )
                    args.append("--no-sandbox")
                    continue
                raise
            else:
                effective = candidate
                break
        if context is not None:
            break
    if context is None:
        raise RuntimeError(
            "No hay navegador Playwright utilizable. Instala el Chromium "
            "completo con `python3 -m playwright install chromium`."
        ) from last_missing
    if effective != channel:
        print(
            f"Sin el navegador preferido '{channel or 'bundled'}' "
            f"({last_missing}); uso '{effective or 'bundled'}'.",
            file=sys.stderr,
        )
    channel = effective
    await context.add_init_script(STEALTH_INIT_SCRIPT)
    # sin permiso concedido la geolocalización fijada negaría
    with contextlib.suppress(Exception):
        await context.grant_permissions(["geolocation"])
    # Nota: la primera página (about:blank) ya existe y nunca llama a casa;
    # el parche aplica desde el primer goto() real.
    return context, channel


# ---------------------------------------------------------------- conductual


# ─────────────────────────── display virtual (login desatendido) ─────────
def display_available() -> bool:
    """¿Hay display (real o virtual) para abrir un navegador headed?

    Windows/macOS con GUI: sesión propia del SO (aunque macOS no use X11,
    el navegador headed funciona) → siempre sí... salvo macOS por SSH sin
    GUI (ahí no hay pantalla que valga). Linux: DISPLAY/Wayland o xvfb."""
    if os.name == "nt":
        return True
    if sys.platform == "darwin":
        # SSH sin reenvío gráfico ni sesión GUI: el Chrome headed falla opaco.
        return not (os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_CLIENT"))
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        return True
    return bool(shutil.which("xvfb-run") or shutil.which("Xvfb"))


def run_with_display(
    cmd: list[str],
    env: dict | None = None,
    timeout: int = 900,
    needs_display: bool = True,
) -> tuple[int, str]:
    """Ejecuta `cmd` con lo que haga falta para tener display (si lo necesita).

    - needs_display=False (p. ej. navegador headless): tal cual, sin pedir X.
    - DISPLAY ya definido (X virtual persistente): tal cual.
    - macOS: tal cual (el SO gestiona la sesión gráfica; sin X11).
    - xvfb-run disponible: lo envuelve (levanta y apaga su propio X).
    - solo Xvfb: arrancamos Xvfb :99 nosotros y lo paramos al terminar.
    - nada: error claro (sin display no hay navegador con ventana).

    Es lo que hace posible el login 100% autónomo en cualquier host sin
    escritorio.
    """
    env = dict(env if env is not None else os.environ)
    if (
        needs_display
        and os.name != "nt"
        and sys.platform != "darwin"
        and not env.get("DISPLAY")
    ):
        vp = pick_viewport()
        screen = f"{vp['width'] + 40}x{vp['height'] + 100}x24"
        if shutil.which("xvfb-run"):
            cmd = ["xvfb-run", "-a", "-s", f"-screen 0 {screen}"] + cmd
        elif shutil.which("Xvfb"):
            popen_kw = {
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "start_new_session": True,
            }  # esta rama ya excluyó nt/darwin
            for n in range(99, 111):
                display = f":{n}"
                try:
                    xvfb = subprocess.Popen(
                        ["Xvfb", display, "-screen", "0", screen, "-nolisten", "tcp"],
                        **popen_kw,
                    )
                except OSError:
                    continue
                if _wait_xvfb(xvfb, display):
                    break
                _kill_xvfb(xvfb)
            else:
                return 1, (
                    "sin display X libre (:99-:110 ocupados o Xvfb roto): "
                    "arranca Xvfb en otro display y export DISPLAY"
                )
            env["DISPLAY"] = display
            try:
                r = subprocess.run(
                    cmd, capture_output=True, text=True, env=env, timeout=timeout
                )
                return r.returncode, (r.stdout or "") + (r.stderr or "")
            except subprocess.TimeoutExpired as e:
                return 124, _timeout_out(e)
            finally:
                _kill_xvfb(xvfb)
        else:
            return 1, (
                "sin display: instala xvfb (apt-get install -y xvfb) "
                "o arranca Xvfb :99 y export DISPLAY=:99"
            )
    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True, env=env, timeout=timeout
        )
    except subprocess.TimeoutExpired as e:
        return 124, _timeout_out(e)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def _timeout_out(e: subprocess.TimeoutExpired) -> str:
    """Salida parcial capturada hasta el timeout (str en text=True)."""
    out = (e.stdout or "") + (e.stderr or "")
    if isinstance(out, bytes):
        out = out.decode("utf-8", "replace")
    return out


def _wait_xvfb(xvfb, display: str, secs: float = 2.0) -> bool:
    """Espera a que el X acepte conexiones (socket listo y proceso vivo)."""
    sock = Path(f"/tmp/.X11-unix/X{display[1:]}")
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if xvfb.poll() is not None:
            return False  # murió al arrancar (display ocupado de verdad)
        if sock.exists():
            time.sleep(0.3)  # socket creado: deja que acepte
            return xvfb.poll() is None
        time.sleep(0.2)
    # Timeout sin socket: NO está listo (declararlo listo fallaba opaco).
    return sock.exists() and xvfb.poll() is None


def _kill_xvfb(xvfb) -> None:
    try:
        xvfb.terminate()
        try:
            xvfb.wait(timeout=5)
        except Exception:
            xvfb.kill()
            with contextlib.suppress(Exception):
                xvfb.wait(timeout=5)
    except Exception:
        pass


def _warn_ua_drift(ua: str) -> None:
    """Avisa si la UA actual difiere de la del último login guardado
    (var/data/browser_info.json). No bloquea: en un despliegue fresco no
    hay ficha previa y es normal."""
    try:
        info = json.loads(
            (
                Path(__file__).resolve().parent.parent
                / "var"
                / "data"
                / "browser_info.json"
            ).read_text(encoding="utf-8")
        )
    except Exception:
        return
    prev = info.get("ua") or ""
    if prev and prev != ua:
        print(
            "AVISO huella: la UA cambió desde el último login "
            f"({prev[:60]}… → {ua[:60]}…). Si migraste de host, considera "
            "fijar user_agent o reloguear limpio.",
            file=sys.stderr,
        )


def _bezier(p0, p1, p2, t: float):
    x = (1 - t) ** 2 * p0[0] + 2 * (1 - t) * t * p1[0] + t * t * p2[0]
    y = (1 - t) ** 2 * p0[1] + 2 * (1 - t) * t * p1[1] + t * t * p2[1]
    return x, y


async def human_mouse_move(page, x: int, y: int, steps: int | None = None) -> None:
    """Mueve el ratón en curva (no en línea recta de bot)."""
    steps = max(8, steps or random.randint(18, 40))
    # punto de control aleatorio para curvar la trayectoria
    cx = random.uniform(-120, 120)
    cy = random.uniform(-120, 120)
    # Origen: última posición conocida del ratón (la guardamos en cada move).
    x0, y0 = 640, 360
    try:
        # posición real del ratón si el navegador la expone vía último evento
        pos = await page.evaluate(
            "() => [window.__ab_mx || 640, window.__ab_my || 360]"
        )
        x0, y0 = float(pos[0]), float(pos[1])
    except Exception:
        pass
    try:
        vp = page.viewport_size or {"width": 1536, "height": 864}
        max_x, max_y = vp["width"] - 1, vp["height"] - 1
    except Exception:
        max_x, max_y = 1535, 863
    mx, my = (x0 + x) / 2 + cx, (y0 + y) / 2 + cy
    for i in range(1, steps + 1):
        t = i / steps
        # easing: rápido al inicio, preciso al final (como mano humana)
        t = 1 - math.pow(1 - t, 2)
        px, py = _bezier((x0, y0), (mx, my), (x, y), t)
        # clamp a pantalla: coords fuera lanzan en Playwright
        await page.mouse.move(min(max(0, px), max_x), min(max(0, py), max_y))
        await page.wait_for_timeout(random.randint(8, 28))
    await page.evaluate(f"() => {{ window.__ab_mx = {x}; window.__ab_my = {y}; }}")


async def first_visible(page, selector: str, timeout: int = 15000):
    """Primer match VISIBLE (un honeypot oculto no puede provocar un timeout
    falso aunque exista el campo real más abajo). Acotado a 25 candidatos:
    cientos de matches ocultos serían cientos de round-trips.

    Se sondea desde el principio (sin esperar a que el PRIMER match sea
    visible): si el honeypot oculto es el primero, esperar su visibilidad
    agotaba el timeout y declaraba "campo no encontrado" aunque el real
    estuviera visible dos nodos más abajo.
    """
    loc = page.locator(selector)
    end = time.monotonic() + timeout / 1000
    while time.monotonic() < end:
        try:
            total = await loc.count()
        except Exception:
            total = 0
        for i in range(min(total, 25)):
            try:
                cand = loc.nth(i)
                if await cand.is_visible():
                    return cand
            except Exception:
                continue
        await asyncio.sleep(0.25)  # hidratación React: reintenta sin prisa
    return loc.first


async def _wait_editable(el, timeout_ms: int = 8000) -> None:
    """Espera a que el campo sea editable (hidratación React): sin esto un
    tecleo temprano falla aunque el campo ya sea visible."""
    end = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < end:
        try:
            if await el.is_editable():
                return
            await asyncio.sleep(0.2)
        except Exception:
            pass
    raise RuntimeError("campo no editable tras la espera (¿hidratación?)")


async def human_click(page, selector: str, *, timeout: int = 15000) -> None:
    """Hover + micro-pausa + click. Como un humano que apunta antes de pulsar."""
    el = await first_visible(page, selector, timeout)
    try:
        await el.scroll_into_view_if_needed(timeout=5000)
        box = await el.bounding_box()
    except Exception:
        try:
            # Re-resolver fresco: el locator viejo puede estar detached.
            el = await first_visible(page, selector, timeout=5000)
            box = await el.bounding_box()
        except Exception:
            box = None
    if box:
        x = box["x"] + box["width"] * random.uniform(0.35, 0.65)
        y = box["y"] + box["height"] * random.uniform(0.35, 0.65)
        await human_mouse_move(page, int(x), int(y))
        await page.wait_for_timeout(random.randint(250, 900))  # hover humano
        with contextlib.suppress(Exception):
            await el.hover(timeout=5000)
        await page.wait_for_timeout(random.randint(120, 450))
        try:
            # re-resolver tras el hover: un layout-shift de Next.js deja
            # la primera caja obsoleta y el click caería fuera/detached.
            box2 = await el.bounding_box()
        except Exception:
            box2 = None
        if box2:
            x = box2["x"] + box2["width"] * random.uniform(0.35, 0.65)
            y = box2["y"] + box2["height"] * random.uniform(0.35, 0.65)
            # position es RELATIVA al elemento, no absoluta de página.
            await el.click(
                timeout=timeout,
                position={"x": int(x - box2["x"]), "y": int(y - box2["y"])},
                delay=random.randint(40, 120),
            )
            await page.wait_for_timeout(random.randint(400, 1200))
            return
    await el.click(timeout=timeout, delay=random.randint(40, 120))
    await page.wait_for_timeout(random.randint(400, 1200))


async def human_type(page, selector: str, text: str) -> None:
    """Tecleo con jitter por tecla y alguna pausa de 'pensar'."""
    el = await first_visible(page, selector)
    await _wait_editable(el)
    await el.click(delay=random.randint(40, 120))
    await page.wait_for_timeout(random.randint(200, 600))
    # limpiar lo que haya (autofill/perfil persistente duplicaría el texto)
    try:
        if await el.input_value() != "":
            await page.keyboard.press("ControlOrMeta+A")
            await page.wait_for_timeout(random.randint(100, 300))
            await page.keyboard.press("Backspace")
            await page.wait_for_timeout(random.randint(100, 300))
            if await el.input_value() != "":
                await el.fill("")  # último recurso antes de teclear
    except Exception:
        pass
    for i, ch in enumerate(text):
        await page.keyboard.type(ch, delay=random.randint(55, 190))
        if random.random() < 0.04:  # pausa de pensar
            await page.wait_for_timeout(random.randint(400, 1100))
        if i > 0 and i % 17 == 0 and random.random() < 0.5:
            await page.wait_for_timeout(random.randint(250, 700))
    await page.wait_for_timeout(random.randint(300, 800))


async def visible_text(page, limit: int = 20000) -> str:
    """Texto VISIBLE de la página (sin HTML/scripts/JSON embebido).

    Imprescindible para detectar bloqueos: page.content() incluye el
    __NEXT_DATA__ con todas las traducciones ("pueden ser bloqueados" en
    ayuda de pagos => falso positivo de "bloquead").
    """
    try:
        text = await page.evaluate("() => document.body ? document.body.innerText : ''")
    except Exception:
        return ""
    return (text or "")[:limit]
