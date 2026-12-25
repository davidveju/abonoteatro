"""Login humano en abonoteatro.com (relogin automático del pase si no hay sesión).

Seguridad anti-baneo:
- Una sola ventana (invisible por defecto: headless), perfil persistente.
- Ritmo humano: landing -> pausa lectura -> ir a login -> teclear despacio.
- Guarda storage_state para no volver a loguearse (cada login extra es señal).
- Detecta señales de baneo/bloqueo y PARA en vez de reintentar.

`--headed` muestra el navegador (solo para depurar a mano).

rc: 0 login OK/sesión ya válida · 2 sin credenciales · 3 bloqueo ·
4 web cambiada (email/password no encontrado) · 5 bloqueo tras login ·
6 login sin redirección/perfil ocupado/navegador ausente · 7 verificación fallida ·
8 sin display · 9 timeout · 10 cooldown activo, NO se intentó login.
Solo los intentos reales sellan `last_relogin`; el rc 10 no lo renueva.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import browser_env  # noqa: E402
from app_config import CFG, resolve  # noqa: E402

try:
    browser_env.configure()
except OSError as e:
    print(
        f"AVISO: no puedo preparar el directorio de navegadores "
        f"({e}); define ABONO_PLAYWRIGHT_BROWSERS_PATH.",
        file=sys.stderr,
    )

# Importar Playwright DESPUÉS de fijar PLAYWRIGHT_BROWSERS_PATH.
from human import (  # noqa: E402
    display_available,
    first_visible,
    human_click,
    human_sleep,
    human_type,
    launch_human_browser,
    reading_pause,
    visible_text,
)
from playwright.async_api import async_playwright  # noqa: E402

BASE = "https://www.abonoteatro.com"
LOGIN_URL = f"{BASE}/auth/login"

BAN_KEYWORDS = [
    "bloquead",
    "suspendid",
    "demasiados intentos",
    "too many",
    "captcha",
    "verifica que eres humano",
    "are you a robot",
]


async def _looks_banned(page) -> str | None:
    # Solo texto visible: el HTML crudo incluye traducciones JSON con
    # falsos positivos ("pueden ser bloqueados" en ayuda de pagos).
    text = (await visible_text(page)).lower()
    for kw in BAN_KEYWORDS:
        if kw in text:
            return kw
    return None


async def _safe_shot(page, path) -> None:
    """Screenshot best-effort: si falla (disco/permisos), no tumba el login
    ni se come el cooldown."""
    with contextlib.suppress(Exception):
        await page.screenshot(path=str(path))


async def _storage_state_bytes(ctx) -> bytes:
    """El storage_state como bytes (para escritura atómica tmp+rename)."""
    state = await ctx.storage_state()
    return json.dumps(state, ensure_ascii=False, indent=1).encode("utf-8")


def _atomic_write_bytes(path_str: str, data: bytes, mode: int = 0o600) -> None:
    """Escribe bytes de forma atómica (crash a mitad no deja JSON truncado).
    En POSIX aplica el modo (secretos: solo lectura del dueño). Tmp único
    por proceso: dos writers concurrentes no se pisan.
    """
    p = Path(path_str)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(tmp, mode)
    try:
        os.replace(tmp, p)
    except PermissionError:
        # Windows: destino abierto por otro proceso (antivirus/visor).
        time.sleep(1)
        try:
            os.replace(tmp, p)
        except OSError:
            _drop_tmp(tmp)
            raise
    except OSError:
        _drop_tmp(tmp)
        raise


def _drop_tmp(tmp: Path) -> None:
    """Borra un tmp huérfano sin hacer ruido."""
    with contextlib.suppress(OSError):
        tmp.unlink(missing_ok=True)


def _stamp_cooldown() -> None:
    """Sella last_relogin: hubo intento (o bloqueo). Máx 1 intento / 12h."""
    with contextlib.suppress(Exception):
        _atomic_write_bytes(
            str(
                Path(__file__).resolve().parent.parent / "var" / "data" / "last_relogin"
            ),
            str(time.time()).encode("utf-8"),
        )


def _prune_screenshots(root: Path, max_days: int = 30) -> None:
    """Poda screenshots de diagnóstico viejos (`login_*.png`). Son evidencia
    puntual, no memoria: sin esto se acumulan sin límite en var/data."""
    try:
        cutoff = time.time() - max_days * 86400
        for p in (root / "var" / "data").glob("login_*.png"):
            try:
                if p.is_file() and p.stat().st_mtime < cutoff:
                    p.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


async def _quick_alive(storage: str) -> bool | None:
    """Wrapper async de api_client.quick_alive (red síncrona y con stub
    en tests: sin Playwright)."""
    from api_client import quick_alive  # noqa: E402

    return quick_alive(storage)


def _cooldown_active() -> bool:
    """¿El último relogin fue hace menos de relogin_cooldown_h?"""
    try:
        stamp = float(
            (Path(__file__).resolve().parent.parent / "var" / "data" / "last_relogin")
            .read_text()
            .strip()
        )
        if stamp > time.time():
            return True  # salto NTP hacia adelante: no desactiva el cooldown
    except Exception:
        # Si no podemos leer last_relogin, no asumimos cooldown activo.
        return False
    try:
        hours = float(CFG.get("relogin_cooldown_h", 12))
    except (TypeError, ValueError):
        hours = 12.0
    return (time.time() - stamp) < hours * 3600


async def main(argv: list[str] | None = None) -> int:
    """Punto de entrada del login humano.

    Args:
        argv: Lista de argumentos opcional para testing.

    Returns:
        Código de salida (0 OK, 2 sin credenciales, 3 bloqueo, etc.).
    """
    ap = argparse.ArgumentParser(
        description="Login humano (perfil persistente, invisible por defecto)"
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="loguea aunque el cooldown esté activo y la sesión valga",
    )
    ap.add_argument(
        "--headed",
        action="store_true",
        help="muestra el navegador (solo para depurar; necesita display)",
    )
    args = ap.parse_args(argv)
    ROOT = Path(__file__).resolve().parent.parent
    email = os.environ.get("ABONO_EMAIL", "")
    password = os.environ.get("ABONO_PASSWORD", "")
    storage = resolve(CFG.get("storage_state", "var/profile/storage_state.json"))
    profile = resolve(CFG.get("profile_dir", "var/profile/chrome"))
    if not email or not password:
        print(
            "Falta credenciales: define ABONO_EMAIL y ABONO_PASSWORD en "
            "el entorno (secretos del repo en GitHub Actions).",
            file=sys.stderr,
        )
        return 2
    if args.headed and not display_available():
        # Con ventana sí hace falta X: re-ejecuta bajo X virtual y sigue
        # igual (argv intacto, incluido --headed/--force). Sin xvfb, error claro.
        if shutil.which("xvfb-run"):
            vp = "1536x864x24"
            try:
                from human import pick_viewport  # noqa: E402

                _vp = pick_viewport()
                vp = f"{_vp['width'] + 40}x{_vp['height'] + 100}x24"
            except Exception:
                # Usar viewport por defecto si no se puede calcular.
                pass
            try:
                os.execvp(
                    "xvfb-run",
                    [
                        "xvfb-run",
                        "-a",
                        "-s",
                        f"-screen 0 {vp}",
                        sys.executable,
                        __file__,
                        *(argv or sys.argv[1:]),
                    ],
                )
            except OSError as e:
                print(
                    f"Sin display y xvfb-run falló ({e}): instala xvfb "
                    "(apt-get install -y xvfb).",
                    file=sys.stderr,
                )
                return 8
        print(
            "El modo --headed necesita display: instala xvfb "
            "(apt-get install -y xvfb) o arranca Xvfb :99 con DISPLAY=:99.",
            file=sys.stderr,
        )
        return 8
    if not args.force:
        alive = await _quick_alive(storage)
        if alive is True:
            print("Sesión válida: no quemo un login (usa --force para forzar).")
            return 0
        if alive is None:
            print(
                "Sesión no determinable (¿429, red o bloqueo?): no quemo un "
                "login a ciegas (usa --force para forzar)."
            )
            return 2
        # alive is False: sesión muerta confirmada → login, salvo cooldown.
        if _cooldown_active():
            try:
                _cd = float(CFG.get("relogin_cooldown_h", 12))
            except (TypeError, ValueError):
                _cd = 12.0
            print(
                f"Sesión muerta pero cooldown de relogin activo (<{_cd:g}h desde "
                "el último intento): no reintento hoy."
            )
            return 10  # no hubo intento: el llamador NO debe sellar cooldown
    (ROOT / "var" / "data").mkdir(parents=True, exist_ok=True)
    _prune_screenshots(ROOT)

    async with async_playwright() as pw:
        try:
            ctx, channel_used = await launch_human_browser(
                pw, headless=not args.headed, profile_dir=profile
            )
        except Exception as e:
            # Fallo al lanzar navegador/ctx: tratamos de distinguir errores locales.
            msg = str(e).lower()
            if "no hay navegador playwright" in msg:
                # No hubo intento remoto: no quemar 12 h de cooldown por un
                # problema local de instalación. rc=6 no sella last_relogin.
                print(
                    "STOP: no hay navegador Playwright utilizable "
                    f"({e}). Instala el Chromium completo con "
                    "`python3 -m playwright install chromium`; no se "
                    "estampa cooldown.",
                    file=sys.stderr,
                )
                return 6
            if (
                "singleton" in msg
                or "already in use" in msg
                or ("profile" in msg and "lock" in msg)
            ):
                # Lock LOCAL (otro Chrome con el mismo perfil): no hubo intento
                # remoto, así que NO se estampa cooldown (no quemar 12 h por
                # un problema de escritorio). Solo aviso para reintentar.
                print(
                    f"STOP: perfil de Chrome bloqueado ({e}). ¿Otro Chrome "
                    "abierto con el mismo perfil? Ciérralo y reintenta.",
                    file=sys.stderr,
                )
                return 6
            raise
        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()

            # El perfil persistente conserva la sesión VIEJA (token caducado).
            # El frontend puede considerar al usuario "dentro" y redirigir
            # /auth/login al home ("Mi cuenta"), con lo que el formulario no
            # aparece nunca (rc=4 falso). Borrar SOLO las cookies NextAuth:
            # el resto del perfil (fingerprint, consentimiento, WAF) se queda.
            try:
                for _c in await ctx.cookies():
                    _name = _c.get("name") or ""
                    if "next-auth" in str(_name).lower():
                        await ctx.clear_cookies(name=_name)
            except Exception:
                pass

            # 1. Entrada humana: home primero, no directo al login como un bot.
            await page.goto(BASE, wait_until="domcontentloaded", timeout=60000)
            await human_sleep(1.2, 2.4)
            await reading_pause()
            if await _looks_banned(page):
                print(
                    "STOP: posible bloqueo en home. No reintentar hoy.", file=sys.stderr
                )
                _stamp_cooldown()
                return 3

            # 2. Navegar al login como humano (link o URL con pausa).
            await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
            await human_sleep(1.5, 2.8)

            # 3. Localizar campos (selectores tolerantes a cambios de Next.js).
            email_sel = (
                "input[autocomplete='username'], input[type='email'], "
                "input[name='email'], input[id*='email' i], "
                "input[placeholder*='mail' i], input[placeholder*='correo' i]"
            )
            pass_sel = (
                "input[autocomplete='current-password'], "
                "input[type='password'], input[name='password'], "
                "input[id*='pass' i], input[placeholder*='contrase' i], "
                "input[placeholder*='password' i]"
            )
            try:
                # first_visible: si el primer match es un honeypot oculto,
                # busca el campo real visible; loc.first.wait_for fallaba.
                _email_el = await first_visible(page, email_sel, timeout=15000)
                if not await _email_el.is_visible():
                    raise RuntimeError("campo email no visible")
            except Exception:
                # Sin campo email puede ser challenge (captcha) o cambio web:
                # distinguir antes de declarar un 4 genérico.
                hit = await _looks_banned(page)
                await _safe_shot(
                    page, ROOT / "var" / "data" / f"login_error_{int(time.time())}.png"
                )
                if hit:
                    print(
                        f"STOP: bloqueo en el login ({hit}). No reintentar hoy.",
                        file=sys.stderr,
                    )
                    _stamp_cooldown()
                    return 3
                print("No se encontró el campo email. ¿Cambió la web?", file=sys.stderr)
                return 4

            # 3-bis. ¿Hay challenge/captcha ANTES de teclear? No malgastar el
            # intento ni escribir la contraseña en una página de verificación.
            if await _looks_banned(page):
                print(
                    "STOP: challenge/bloqueo en el login. No reintentar hoy.",
                    file=sys.stderr,
                )
                await _safe_shot(
                    page,
                    ROOT / "var" / "data" / f"login_challenge_{int(time.time())}.png",
                )
                _stamp_cooldown()
                return 3

            # 4. Tecleo humano (lento, con jitter). Ver human.py.
            await human_type(page, email_sel, email)
            await human_sleep(0.6, 1.6)
            try:
                await human_type(page, pass_sel, password)
            except Exception:
                # Email sí pero password no: la web cambió a mitad (mismo
                # caso que el email ausente → rc 4, sin stamp: no hubo intento).
                await _safe_shot(
                    page, ROOT / "var" / "data" / f"login_error_{int(time.time())}.png"
                )
                print(
                    "No se encontró el campo password. ¿Cambió la web?", file=sys.stderr
                )
                return 4
            await human_sleep(0.8, 2.0)
            # Los inputs controlados de React a veces no fijan el valor:
            # comprobar y reintentar una vez con fill antes de enviar.
            for _sel, _want in ((email_sel, email), (pass_sel, password)):
                try:
                    _el = await first_visible(page, _sel, timeout=5000)
                    if not await _el.is_visible():
                        continue
                    if await _el.input_value(timeout=8000) != _want:
                        await _el.fill(_want, timeout=8000)
                        await human_sleep(0.3, 0.7)
                except Exception:
                    pass  # si no se puede leer, el servidor decide

            # 5. Click humano en submit, con fallback a Enter (como mucha
            # gente envía un login con teclado: no depende de overlays o
            # banners que intercepten el puntero).
            submit_sel = (
                "input[type='submit'], button[type='submit'], "
                "button:has-text('Acceder'), button:has-text('Iniciar'), "
                "button:has-text('Entrar'), button:has-text('Sign in'), "
                "button:has-text('Log in')"
            )
            try:
                await human_click(page, submit_sel, timeout=8000)
            except Exception:
                print(
                    "Click en submit bloqueado (¿overlay?): envío con Enter.",
                    file=sys.stderr,
                )
                # Sin click previo: el foco ya está en el password tras
                # teclear; un click aquí podría lanzar igual que el submit.
                await human_sleep(0.3, 0.7)
                await page.keyboard.press("Enter")

            # 6. Veredicto: NextAuth redirige fuera de /auth/login si fue bien.
            # Espera activa (hasta ~25 s): el login bueno navega, el malo se queda.
            # El chequeo de bloqueo (innerText) es barato pero se espacia a ~2 s.
            url = page.url
            for i in range(50):
                await page.wait_for_timeout(500)
                url = page.url
                if "/auth/login" not in url:
                    break
                if i % 4 == 3 and await _looks_banned(page):
                    break

            hit = await _looks_banned(page)
            if hit:
                print(
                    f"STOP: señal de bloqueo tras login ({hit}). Cierra y espera.",
                    file=sys.stderr,
                )
                await _safe_shot(
                    page,
                    ROOT / "var" / "data" / f"login_blocked_{int(time.time())}.png",
                )
                _stamp_cooldown()
                return 5

            if "/auth/login" in url:
                # La URL no navegó: persistir ANTES de verificar (si no, la
                # verificación leería el fichero viejo y daría falso éxito).
                # Cerrar primero: la verificación es red pura, no necesita el
                # navegador abierto.
                Path(storage).parent.mkdir(parents=True, exist_ok=True)
                try:
                    _atomic_write_bytes(storage, await _storage_state_bytes(ctx))
                except Exception:
                    _stamp_cooldown()  # el intento existió aunque no se guardara
                    raise
                print("Sin redirección: verifico la sesión recién guardada…")
                with contextlib.suppress(Exception):
                    await ctx.close()
                return await asyncio.to_thread(_verify_and_stamp, storage)

            Path(storage).parent.mkdir(parents=True, exist_ok=True)
            try:
                _atomic_write_bytes(storage, await _storage_state_bytes(ctx))
            except Exception:
                _stamp_cooldown()  # el intento existió aunque no se guardara
                raise
            print(f"Login correcto. Sesión guardada en {storage}. URL: {url}")

            # Volcado mínimo de cookies para el cliente API (sin secretos).
            cookies = await ctx.cookies()
            print(f"Cookies guardadas: {len(cookies)}")

            # Ficha del navegador: qué binario y qué UA se usaron en este login
            # (diagnóstico de deriva de huella; no contiene secretos). Se
            # registra el canal EFECTIVO (tras fallback a bundled si lo hubo):
            # si cambia entre logins con las mismas cookies, la huella deriva.
            try:
                info = await page.evaluate(
                    "() => ({ua: navigator.userAgent, lang: navigator.language,"
                    " tz: Intl.DateTimeFormat().resolvedOptions().timeZone,"
                    " ver: navigator.appVersion})"
                )
                version = info.get("ver") or "?"
            except Exception:
                info, version = {}, "?"
            try:
                prev = json.loads(
                    (ROOT / "var" / "data" / "browser_info.json").read_text(
                        encoding="utf-8"
                    )
                )
            except Exception:
                prev = {}
            if prev.get("channel") not in (None, channel_used):
                print(
                    f"AVISO huella: canal de navegador cambió "
                    f"({prev.get('channel')} → {channel_used}): si migraste "
                    "de host, revisa que la UA siga siendo coherente.",
                    file=sys.stderr,
                )
            with contextlib.suppress(Exception):
                _atomic_write_bytes(
                    str(ROOT / "var" / "data" / "browser_info.json"),
                    json.dumps(
                        {
                            "date": datetime.now(timezone.utc).isoformat(
                                timespec="seconds"
                            ),
                            "version": version,
                            "channel": channel_used,
                            **info,
                        },
                        ensure_ascii=False,
                        indent=1,
                    ).encode("utf-8"),
                    mode=0o644,
                )

            # Verificación REAL de la sesión con la API (1 request): que la
            # cookie guardada produzca accessToken + user para el Bearer. Sin
            # esto el pase podría enganchar un relogin "falso éxito".
        finally:
            with contextlib.suppress(Exception):
                await ctx.close()
        # to_thread: la verificación es I/O bloqueante y no debe atascar
        # el loop (el timeout global solo interrumpe en awaits).
        return await asyncio.to_thread(_verify_and_stamp, storage)


def _verify_and_stamp(storage: str) -> int:
    """1 request a /api/auth/session con la sesión recién guardada.

    rc=0  → accessToken válido (sesión viva).
    rc=7  → la verificación falla: NO fiarse de este login.
    Siempre estampa el cooldown: el intento existió (máx 1 / 12h).
    """
    try:
        from api_client import BASE, HumanSession, token_expired  # noqa: E402

        hs = HumanSession(storage=storage)
        r = hs.get(f"{BASE}/api/auth/session", headers={"Accept": "application/json"})
        sess = (r.json() or {}) if r.status_code == 200 else {}
        user = sess.get("user")
        if not isinstance(user, dict):
            user = {}
        token = sess.get("accessToken")
        if not (token and user.get("userMarketId")):
            print(
                f"Verificación post-login fallida (HTTP {r.status_code}). "
                "Sesión guardada pero NO validada.",
                file=sys.stderr,
            )
            return 7
        if token_expired(token):
            # El endpoint devuelve el token viejo aunque esté caducado: si
            # tras el login sigue caducado, el login NO creó sesión nueva.
            print(
                "Verificación post-login: accessToken caducado; el login "
                "no creó una sesión nueva.",
                file=sys.stderr,
            )
            return 7
        print("Verificación post-login correcta (accessToken válido).")
        return 0
    except Exception as e:
        print(f"Verificación post-login falló: {str(e)[:200]}", file=sys.stderr)
        return 7
    finally:
        _stamp_cooldown()
        print("Cooldown de relogin estampado (var/data/last_relogin).")


if __name__ == "__main__":
    # Nota: el timeout cancela main() a mitad (el __aexit__ de Playwright y
    # el close del finally pueden quedar a medias y el Chrome hijo vivo
    # hasta el próximo run, que cae en la rama singleton-lock rc=6,
    # controlada). Sin fix trivial mejor que este.
    try:
        raise SystemExit(asyncio.run(asyncio.wait_for(main(), 300)))
    except asyncio.TimeoutError:
        print("Login: timeout global 5 min sin completar.", file=sys.stderr)
        _stamp_cooldown()  # el intento existió aunque no terminara
        raise SystemExit(9) from None
