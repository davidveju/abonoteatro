# abonoteatro-scraper

Vigila el **catálogo** de [abonoteatro.com](https://www.abonoteatro.com/)
(eventos, sesiones y precios) y entrega las **novedades por Telegram** desde
**GitHub Actions**. El diseño es anti-baneo: la cuenta puede ser baneada ante
bots, así que se minimiza el número de peticiones y se imita el ritmo de un
abonado humano.

La API real es `https://api.abonoteatro.com/api/web/*`. El navegador solo
entra en el login; la extracción es API pura (`curl_cffi`,
`impersonate="chrome131"`). Mínimos: Python ≥ 3.10 y red.

## Cómo funciona

El único modo de ejecución es el pase de vigilancia que lanza el workflow
`.github/workflows/abonoteatro.yml` (L–D 08:07–19:37 Europe/Madrid, cada
30 min):

- **Rutina** (2 requests): baja los calendarios del mes actual y el
  siguiente y hace diff de sesiones contra el estado. Las **fechas nuevas**
  de eventos ya vistos avisan con la metadata cacheada (sala, tipos,
  precio, cartel, fechas).
- **On-change** (+1 request): si aparece un **título desconocido** en los
  calendarios, ese mismo pase pide el catálogo y resuelve el evento nuevo;
  si no está en el listado, búsqueda puntual (presupuesto diario) o
  calendario diario para desambiguar.
- **Barrido diario de catálogo** (+1 request, primer pase del día):
  detecta **altas lejanas** (eventos sin sesiones en los próximos 2 meses)
  y refresca la metadata. **Las subidas de precio no avisan.**
- **Primer pase** con estado vacío siembra en silencio (sin ráfaga de
  avisos).
- **Novedades = diff** contra la memoria `seen`: cada evento avisa una vez
  (si desaparece 180 días y vuelve, se olvida y re-avisa).
- **Filtros**: `filters` (lista de reglas OR; dentro de cada regla AND:
  `price_above`, `venues`, `types`) y `exclude_filters` (lista negra con
  prioridad absoluta).
- **Relogin autónomo**: el token dura 24 h exactas sin renovación por API;
  el primer pase que lo pilla caducado reloguea solo (headless, ventana ES
  7–22, cooldown 12 h, máx 1 login/pase, jamás ante captcha/429).

Manual de endpoints en `references/abonoteatro.md`. Doctrina anti-bot en
`references/anti-bot.md`. Recetas de diagnóstico en
`references/diagnostico.md`.

## Estructura

```
abonoteatro-scraper/
├── .github/workflows/abonoteatro.yml  ← cron cada 30 min + estado cifrado
├── README.md
├── requirements.txt                   ← curl_cffi + playwright + tzdata
├── config/                            ← abonoteatro.example.json
├── scripts/                           ← scrape.py · api_client.py ·
│                                        app_config.py · human.py ·
│                                        browser_env.py · auth_login.py ·
│                                        notify_alerts.py · request_audit.py
├── references/                        ← abonoteatro.md · anti-bot.md ·
│                                        diagnostico.md
├── tests/                             ← tests offline
└── var/                               ← runtime (gitignored): data/, profile/, media/
```

## Configuración en GitHub Actions

El repo puede ser **público o privado**. El workflow ejecuta
`python3 scripts/scrape.py` y guarda el estado **cifrado** en la rama
`state` (un snapshot de un solo commit con `state.tar.gz.enc`).

1. **Secretos** del repositorio:
   - `ABONO_EMAIL`, `ABONO_PASSWORD`: credenciales de la cuenta.
   - `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`: bot y chat de destino.
   - `ABONO_STATE_KEY`: clave de cifrado del estado (p. ej.
     `openssl rand -base64 32`).
2. **Variable** opcional `ABONO_CONFIG_JSON` con el JSON de
   `config/abonoteatro.json` (filtros). Si no existe, se usa
   `config/abonoteatro.example.json` (avisa de todo). En repos públicos su
   contenido es visible.
3. Permiso `contents: write`: ya está en el workflow (lo usa para la rama
   `state`); no hay que crear la rama a mano.
4. Antes de activar el cron, lanza un **`workflow_dispatch` con
   `dry_run=true`** (hace las requests de solo lectura sin escribir estado
   ni entregar) para validar el login desde el runner. Después un run real
   manual y, si todo va bien, deja el cron.

Detalles de operación:

- **Estado cifrado**: la rama `state` solo contiene `state.tar.gz.enc`
  (AES-256-CBC + PBKDF2, 200.000 iteraciones) con `state.json`, cola,
  `access_token.json` y `storage_state.json`. La clave vive solo en el
  secreto `ABONO_STATE_KEY`. Sin la clave el workflow falla antes de tocar
  la API; si se pierde la clave, borra la rama `state` y el siguiente pase
  vuelve a sembrar en silencio.
- **Caché**: Playwright y pip (sin secretos). No se cachea el perfil de
  Chrome: cada pase arranca un perfil limpio y la sesión se restaura del
  estado cifrado (`storage_state.json`). Los carteles (`media/`) tampoco se
  persisten: si falla la entrega de un aviso, el reintento sale sin cartel
  (texto).
- **Entrega**: `notify_alerts.py` envía la cola por la Bot API
  (`sendPhoto` con caption o `sendMessage`). Solo quita de la cola lo que
  Telegram confirma; si falla, se reintenta en el siguiente pase
  (at-least-once). Los avisos de fallo también salen por Telegram con
  dedupe de 12 h.
- **Repo público**: los logs de Actions son públicos y no se suben
  artefactos. El workflow solo tiene `schedule` y `workflow_dispatch`: no
  añadas `pull_request` / `pull_request_target` que expongan secretos a
  forks. Un workflow separado (`.github/workflows/keepalive.yml`) hace un
  commit vacío cada domingo para que GitHub no desactive el cron a los
  60 días sin actividad. A cambio, los minutos de Actions son
  gratis/ilimitados.
- **Cron de GitHub**: puede retrasarse unos minutos (o perderse un pase
  bajo carga); el siguiente diff recupera el cambio.
- **Ante captcha/403/429**: el pase para y avisa; no insistir ni relanzar
  en bucle.

## Filtros

`ABONO_CONFIG_JSON` (variable del repo) o `config/abonoteatro.json` admite
dos listas con la misma sintaxis (`price_above`, `venues`, `types`; AND
dentro de la regla, OR entre reglas):

```json
{
  "filters": [
    { "price_above": 15 },
    { "venues": ["Sala X"], "types": ["Teatro"] }
  ],
  "exclude_filters": [
    { "venues": ["Teatro Muñoz Seca"] },
    { "types": ["Infantil"] }
  ]
}
```

- `filters`: si está vacío o no existe, se avisan todas las novedades.
- `exclude_filters`: lista negra; se evalúa primero y tiene prioridad.
- Coincidencia por subcadena normalizada, sin tildes/mayúsculas. `"Teatro"`
  incluye `"Teatro / Teatro Musical"`.

## Variables de entorno

El workflow inyecta las credenciales como variables de entorno
(`ABONO_EMAIL`, `ABONO_PASSWORD`, `TELEGRAM_BOT_TOKEN`,
`TELEGRAM_CHAT_ID`). Otras variables útiles (ver `scripts/app_config.py`):
`ABONO_PLAYWRIGHT_BROWSERS_PATH` (por defecto `var/ms-playwright`) y los
overrides de ritmo/presupuestos de `DEFAULTS` + `ENV_MAP`
(`ABONO_MIN_DELAY_S`, `ABONO_SEARCH_BUDGET`, etc.).

## Tests offline

```bash
python3 -m unittest discover -s tests -v
```

Cubren composición de avisos, cola que se conserva si falla el envío, BOM
en la cola, fallback de navegador, directorio local de navegadores,
vigilancia de fechas nuevas, filtros inversos, presupuesto del caption,
entrega por Telegram (éxito, fallo, credenciales) y el pase de vigilancia
(2 requests sin catálogo, resolución on-change, barrido diario de altas
lejanas y siembra silenciosa).

## Seguridad

- `config/abonoteatro.json` y `var/` **nunca** se commitean
  (ver `.gitignore`).
- `storage_state.json` equivale a CONTRASEÑA. En GitHub Actions solo viaja
  cifrado dentro de `state.tar.gz.enc`; la clave está en el secreto
  `ABONO_STATE_KEY`.
- Ante `429`/captcha/`403` sin señal de bloqueo: parar 30–60 min, nunca
  reintentar en bucle. Solo `401` = sesión muerta (relogin con guardas);
  un `403` NO se cura relogueando y no debe gastar el intento de 12 h.
