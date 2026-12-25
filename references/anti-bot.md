# Anti-detección — el porqué de cada medida

Modelo de amenaza: WAF + heurísticas conductuales que distinguen
"abonado con Chrome en Madrid" de "scraper". Cada login o request
extrae una señal; la defensa es **minimizar huella + maximizar
humanidad**, no spoofear más.

## 1. TLS antes que JS

El handshake TLS delata al cliente aunque el UA sea perfecto
(JA3 de Python ≠ JA3 de Chrome). Nada de `requests`/`urllib`/`httpx`;
solo `curl_cffi impersonate="chrome131"` para la API (`_pace()` de
`HumanSession` añade la cadencia), y navegador real para la única
pestaña de login.

## 2. Navegador (solo para el login)

- Chrome real si está disponible (`channel="chrome"`,
  `launch_persistent_context`); si no, **Chromium completo con
  `channel="chromium"` (nuevo headless)**, no el `chromium_headless_shell`.
  Headless por defecto (invisible): el login es esporádico (~1 cada 12 h
  como mucho; normalmente 1 al día) y el Chromium moderno rinde igual en
  headless (mismo motor, mismo render). El parche `STEALTH_INIT_SCRIPT`
  (`webdriver:false`, plugins, idiomas) aplica igual sin ventana.
  `--headed` solo para depurar a mano (necesita display o Xvfb).
- `ignore_default_args=["--enable-automation"]` +
  `--disable-blink-features=AutomationControlled` (elimina el cartel
  "Chrome is being controlled..." a nivel protocolo).
- Perfil persistente (`var/profile/chrome`) + `storage_state.json`: la
  huella (UA, viewport, locale, TZ) se mantiene IGUAL entre logins.
- Parche JS **mínimo** (`STEALTH_INIT_SCRIPT` en `scripts/human.py`):
  `webdriver`, `plugins`, `languages`, `hardwareConcurrency`,
  `chrome.runtime`. Spoofers agresivos de canvas/WebGL con ruido
  aleatorio son MÁS detectables en 2026 (rompen la consistencia
  entre runs).
- **Client hints pineados** (`_client_hints` en `human.py`): la UA dice
  Chrome/131 y las cabeceras `Sec-CH-UA` se pinean a esa misma versión.
  Si no, la petición se contradice a sí misma (UA 131 vs pistas de la
  versión real del binario): una incoherencia interna delata más que
  no pinearlas. Toggle: `ABONO_PIN_CLIENT_HINTS=0`.

## 2-bis. Login desatendido: por qué NO es "un bot que entra solo"

La sesión del sitio tiene dos relojes: la **cookie** dura ~30 días, pero el
**accessToken que va dentro caduca a las 24 h exactas** y **no hay
endpoint de renovación** (verificado 2026-10-18/20 y re-verificado
2026-10-23: `/api/auth/session` devuelve siempre el token del login,
con `exp = iat + 24,0 h`; no emite uno nuevo por llamar). La web, por
tanto, **obliga a reloguear cada ~24 h** a cualquier suscriptor humano.

⇒ Un relogin diario **no es la señal anómala**: es lo que la web hace con
todos. La señal anómala sería el *mecanismo* (muchas IPs, bucles de login)
o la *frecuencia* (varios logins por hora). De ahí las guardas duras del
login desatendido:

- **Headless invisible** (el login es esporádico; `--headed` solo depura),
  perfil persistente, huella constante.
- **Misma IP** que el resto del tráfico de la cuenta (la IP pesa más que
  el fingerprint: no mezcles un login desde casa con scrapes desde un
  datacenter).
- Ritmo humano real: home → pausa de lectura → página de login → tecleo
  con jitter → click con hover.
- **Máx 1 login por run**, cooldown 12 h, ventana horaria ES 7–22, y
  **jamás** tras captcha/429/bloqueo (eso lo para y avisa).
- Solo los intentos REALES sellan el cooldown: un no-intento (cooldown
  activo, rc=10 de `auth_login.py`) no lo renueva; si no, cada pase
  alargaría el castigo 12 h y el relogin automático nunca llegaría.
- Ante captcha: PARAR (rc=3/5). Un humano resuelve el challenge; un
  script que insiste es el patrón más evidente de bot.

## 3. Consistencia de fingerprint

Fijos con la misma cuenta: UA, viewport, locale `es-ES`, timezone
`Europe/Madrid`, IP. **Nunca** rotar UA/viewport/proxies con cookies ya
establecidas — rotar es la vía rápida al ban. Headers siempre de navegador
(`Accept-Language: es-ES`, `Sec-Fetch-*`, `Referer`) — los inyecta
también `api_client.py`.
- Cookies con su **dominio/path originales**: la cookie de sesión es
  host-only de `www.abonoteatro.com` y no se reenvía a
  `api.abonoteatro.com` (la API va con Bearer). No ensanchar a
  `.abonoteatro.com`.

Tres coherencias que se rompen solas si no se vigilar (y que un WAF nota
antes que el fingerprint):

1. **Plataforma**: la UA, las client hints `Sec-CH-UA-Platform` y
   `navigator.platform` tienen que decir lo mismo, y ese "lo mismo" debe
   ser la plataforma REAL del host (Linux en un contenedor). La UA por
   defecto se deriva de ella (`app_config.default_ua()`) y la usa **el
   navegador y la API** (misma fuente): si el login dice una cosa y la API
   otra, el sitio correlaciona la sesión y ve dos dispositivos distintos.
2. **Versión**: la UA dice Chrome/131 y las client hints se pinean a 131
   (`_client_hints`), aunque el binario real sea más nuevo.
3. **Entre superficies**: el mismo `user_agent` en el login y en la API.

Un override manual (`ABONO_UA` / `user_agent`) es válido, pero entonces
tiene que ser coherente con la plataforma y con las client hints.

## 4. Conducta (lo que miden las heurísticas)

| Señal bot | Contromedida en `human.py` |
|---|---|
| Click instantáneo | `reading_pause()` 3–9 s; hover 250–900 ms antes del click |
| Ratón en línea recta | `human_mouse_move()`: curva Bézier + easing, 18–40 pasos |
| Tecleo uniforme | `human_type()`: 55–190 ms/tecla + pausas de "pensar" |
| Scroll brusco | scroll por ruedas + `reading_pause()` (sin helper dedicado) |
| Ritmo metrónomo | `human_sleep()` / `_pace()`: jitter uniforme 4–11 s |
| Sesión 2 min a las 4am ES | horario diurno ES + pocas requests/run (2-3 por pase) |

## 5. Rate-limit y cortafuegos conductuales

- Pausa 4–11 s entre requests (`_pace()`); nunca < 2 s.
- 429 → backoff exponencial (60 s → 2 min → … máx 30 min). **Dos 429
  seguidos = parar el run**, no reintentar.
- 401 = sesión muerta, 403/redirect a `/auth/login` = posible flag/WAF
  (no reloguear a ciegas ante 403 sin bloqueo):
  se comprueba el estado de sesión, y como máximo **1 relogin** (reactivo
  en `scrape.py` → `scripts/auth_login.py`, o el login manual de una
  persona). Nada de bucles de login.
- Keywords de paro (`captcha`, `bloquead`, `suspendid`, `too many`,
  `rate limit`, `429`): cualquier script aborta y lo registra en `run_log.jsonl`.
- Tope de requests por pase: 2 en día estable (calendarios actual y
  siguiente) y +1 cuando toca barrido diario o título desconocido; hasta
  ~17 API + carteles con muchas novedades/búsquedas. 1 backoff de 60–90 s
  ante el primer 429, el 2º consecutivo es STOP inmediato. La frecuencia
  la fija el workflow de GitHub Actions (L–V 08:07–18:37, cada 30 min).

## 6. Los 7 errores que banean

1. Login visible o headless sin parchear en la cuenta real (aquí: headless
   con parches mínimos verificados + logins esporádicos, no rutina).
2. `playwright-stealth` desactualizado o spoofers agresivos de canvas/audio.
3. Paralelismo (dos contexts, dos IPs, dos logins a la vez).
4. Scrapear a ritmo fijo o de madrugada (hora ES).
5. Reintentar login/429 en bucle.
6. Screenshots o `page.content()` cada segundo (patrón de polling).
7. Commitear `var/` o credenciales (contraseña, cookies de sesión).
