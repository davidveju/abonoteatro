# Abonoteatro — mapa de la API (verificado 2026-10-14, sesión real)

Todo lo que el scraper extrae pasa por ESTA API, jamás por DOM. Una
sesión viva + cadencia humana = tráfico indistinguible de un abonado.

## TLS / auth — lo que no se puede improvisar

- Backend: Next.js (`Server: nginx`), API Platform JSON-LD
  (`Accept: application/ld+json` aceptado).
- **`requests`/`urllib`/`httpx` = JA3 de Python = WAF flag.** Único
  cliente permitido: `AbonoAPI` en `scripts/api_client.py`
  (`curl_cffi`, `impersonate="chrome131"`).
- Errores 401/403 NO traen CORS headers: en navegador aparecen como
  `net::ERR_FAILED`; en curl_cffi se ve el status real.

## Autenticación

1. Cookies de sesión: `var/profile/storage_state.json` (solo cookies
   NextAuth del dominio `www.abonoteatro.com`).
2. Token por run: `GET https://www.abonoteatro.com/api/auth/session`
   con las cookies →
   `{user: {id, userMarketId, ...}, accessToken, expires}`.
   Válida si trae `user + accessToken` y el `accessToken` no ha caducado.
3. Header interceptor (función `v(e)` de `_app-*.js`):
   - `Authorization: Bearer <accessToken>`
   - `X-MARKET: <userMarketId>` (obligatorio)
   - `X-USER-TYPE: SUBSCRIBER` · `X-LOCALE: es_ES`
   - `X-DEVICE: <deviceId>` (opcional)
   - Sin sesión: `X-API-KEY: <clave anónima>` — solo endpoints públicos.
4. Ante 401 en la API: refresh de sesión 1 vez; si persiste, el accessToken
   está caducado: sesión muerta a efectos prácticos → relogin con guardas.
   Un 403 sin keywords de bloqueo NO es sesión muerta: STOP sin relogin
   (no lo cura y gastaría el intento de 12 h).
5. **Anatomía de la sesión (verificado con sonda + análisis de los 27 chunks JS de la app):**
   dos tokens con vidas distintas. La cookie `session-token` es un JWE
   opaco (5 partes, sin claims legibles) que vive ~30 días y se rota con
   Set-Cookie en cada fetch de `/api/auth/session`; DENTRO encapsula un
   accessToken JWT de exp **24 h exactas** desde el login, sin tolerancia:
   caducado, la API lo rechaza. NO hay token de renovación ni re-emisión:
   pedir la sesión siempre devuelve el mismo accessToken incrustado,
   caducado o no, y no hay endpoint de renovación. El propio frontend no
   renueva nada: su interceptor axios ante 401 muestra toast "sessionExpired",
   resetea el usuario y redirige a `/auth/login?callbackUrl=...`
   (next-auth/react solo re-obtiene la sesión) — la web también obliga a
   reloguear; el relogin (por script o auto_relogin) replica el flujo
   oficial.
   Por eso el cliente NO se fía de que el token exista: `token_expired()`
   decodifica su `exp` (margen 60 s) y `quick_alive`,
   `_refresh_auth` y la verificación del login lo tratan como muerto si
   caducó. Un 200 de sesión con token viejo NO es una sesión válida.
   Consecuencia: relogin ~cada día (el primer pase que pilla el token
   caducado), nunca en bucle.
   Diagnóstico: decodifica el payload del accessToken (JWT de 3 partes)
   y compara iat/exp con ahora. Para comprobar en vivo: 1 GET a
   `/api/auth/session` con la cookie vigente.
   Al interpretar epochs, conviértelos SIEMPRE a ISO antes de fiarte:
   una sonda histórica con un `LOGIN_IAT` mal hardcodeado produjo un
   falso «RE-EMITE» (la sonda ya no está en el repo: mínimo).
   Descartado además (2026-10-20): POST `/api/auth/session` (flujo
   `update()` de next-auth) y GET con cabeceras full-browser devuelven
   el MISMO token — la web no tiene renovación silenciosa accesible.

## Endpoints (mapa `Hg` de `_app-*.js`, módulo 37603)

Base: `https://api.abonoteatro.com/api` (paths empiezan por `web/...`).

| Clave | Path | Uso |
|---|---|---|
| `EVENT_SESSIONS_CALENDAR` | `web/events_sessions_individuals/calendar/{Y}/{M}` | **1 request = mes entero** (~1500 sesiones, sin paginación) |
| `EVENTS` | `web/events` | Filtros: `page`, `itemsPerPage` (verificado 1000: catálogo ~554 en 1 pág, 2026-11-03), `search[typeId][]`, `multiName`, `sessionDate`, `isNew=true` (fuera de rutina: redundante) |
| `EVENTS_FEATURED` / `EVENTS_RECOMMENDED` / `EVENTS_PUBLIC` | `web/events/featured|recommended|public` | Destacados de `/programacion` |
| `events/{id}/event_sessions_individuals` | sub-path | **Detalle 1 evento**: payload clave `eventSessionsIndividuals` (cada sesión con `id`, `startAt` y zonas con `capacity/available`, precios `ticket`/`ticketSubscription`/`accompanyingTicketPrice`/`subscriberCosts`, `purchaseStatus`). Los ids de sesión son LOS MISMOS que trae el calendario mensual → 1 req/evento desambigua títulos homónimos por id (cruce exacto, no asigna al gemelo equivocado) |
| `EVENTS_SESSIONS_INDIVIDUALS_ZONES` | `web/events_sessions_individuals_zones` | Zonas/aforo |
| `events/{id}/assessments?approved=true` | sub-path | Valoraciones — no scrapear en rutina |
| `CURRENT_USER` | `web/users/me` | Verificación de auth — **NO en rutina: PII** |
| `MARKETS` | `web/markets` | Público con X-API-KEY (403 sin él) |
| `ORDERS` / `CHECKOUT*` | `web/orders`, `checkout...` | Compra — FUERA de alcance (acción con cargo) |
| `NEXT_TICKETS` | `web/next_tickets` | Próximas entradas del abonado |
| Incidencias | `https://incidencias.abonoteatro.com/api/tickets/statistics` + `X-AUTH-TOKEN` | Soporte — no scrapear |

Fotos: `https://api.abonoteatro.com/api/files/<photo_id>/raw` — PÚBLICAS,
sin sesión ni Bearer (verificado: GET anónimo → 200 `image/png` ~1 MB).
(la web las sirve vía `/api/image-proxy?url=...`; el directo responde igual).
Si el evento no trae `photos` o la descarga falla, el aviso va **sin cartel**
(solo texto). No se generan carteles con ffmpeg/Pillow.

## IDs de evento = UUIDv7 con fecha de creación

Todo `event_id` es UUIDv7: los 12 primeros hex son unix_ts_ms del ALTA de
la ficha. Decodificado (0 requests): `datetime.fromtimestamp(int(event_id
.replace("-", "")[:12], 16) / 1000, tz=UTC)` y conviértelo a Europe/Madrid.
Sirve para «¿cuándo se publicó X?» sin gastar API. La fecha del id es el
alta de la FICHA, no del espectáculo: un `start` de la ficha puede decir
un año anterior (dato podrido de la plataforma, no del id).
Cadencia de altas observada (otoño 2026): días laborables, con pico de
import a ~07:00 Madrid; altas de fin de semana existen pero son ~2 %.
Es observación histórica, no garantía del negocio.

## Frontend por si hay que loguear a mano

- Rutas ES reales (`_buildManifest.js`): `/programacion`,
  `/calendario`, `/evento/:id`, `/dashboard/datos|entradas|...`.
  `/dashboard` a secas = **404**.
- Login: `/auth/login` (NextAuth, providers `credentials` + `token`).
- Anti-falsos-positivos: el HTML carga `__NEXT_DATA__` con TODAS las
  traducciones ("pueden ser bloqueados" en la ayuda de pagos). Chequeos
  de bloqueo **solo con texto visible** (`document.body.innerText`),
  nunca `page.content()`.

## Filtros de aviso (`config/abonoteatro.json`)

Lo recomendado es `filters`: una **lista de reglas**. Un evento avisa si
cumple **cualquiera** de las reglas (OR); dentro de una regla se exigen
**todos** sus campos (AND). Cada regla admite:

- `price_above`: el precio máximo debe **superarlo**. Si el campo falta o
  es `null`, la regla no exige precio.
- `venues`: lista de salas; comparación por **subcadena normalizada** (sin
  tildes/mayúsculas), p. ej. `"Teatro Escondido"` casa con
  `"Teatro Escondido Gran Vía"`.
- `types`: lista de tipos; comparación por **componente exacto**
  normalizado: `"Teatro"` casa con `"Teatro / Teatro Musical"`, pero
  `"Música"` NO casa con `"Teatro Musical"`.

Ejemplo:

```json
"filters": [
  {"price_above": 15},
  {"venues": ["Sala X"]},
  {"types": ["Y"], "price_above": 20}
]
```

(avisa de lo que cueste >15, **o** sea de Sala X, **o** sea tipo Y y >20).
Una regla sin criterios se descarta.

Cambiar los filtros no re-avisa eventos ya vistos. Las subidas de precio
no generan aviso.

Tipos vistos en el catálogo (2026-10-24): Monólogo, Teatro / Teatro
Musical, Música, Visitas Guiadas / Talleres, Magia, Infantil / Familiar,
Cine, Circo / Cabaret, Conferencia, Parque Temático / Exposición,
Deporte, Danza, FOOD AND DRINKS.

## Volumen diseñado (pase de GitHub Actions, cada 30 min)

Cada pase estable baja solo los 2 calendarios (mes actual y siguiente) =
**2 requests**, con jitter 4–11 s. El catálogo (típica 1 página de 1000,
cortafuegos 6) se pide solo en el **barrido diario** (primer pase del día,
altas lejanas sin sesiones en los próximos 2 meses + refresco de metadata)
o cuando los calendarios traen un **título desconocido** (+1 req; si no está
en el listado se resuelve con search-link presupuestado o calendario
diario). El calendario actual+siguiente se baja SIEMPRE para detectar
funciones nuevas de eventos ya vistos; si hay novedades accionables se
añaden sus meses futuros (máx 2 extra) → las fechas van DENTRO del aviso.
Si un evento aún no tiene baseline de fechas, el primer pase que cubre su
mes la siembra sin avisar. La desambiguación de homónimos añade detalles
puntuales con sus propios presupuestos (`collide_budget_per_day`,
`daily_enrich_budget_*`). Búsqueda 1×título nuevo con memoria
(`title_search_tried`, ≤10/día, 0 en estable). `featured`/`isNew` fuera de
rutina (novedades = diff de catálogo). OJO: el listado por defecto filtra
eventos (ej. MAGALLANES existe por búsqueda pero no en la página del
catálogo); los títulos sin cruce se resuelven con search-link. Cruce:
por título exacto normalizado (sin fuzzy) → search-link (1 solo candidato
exacto). Memoria de novedades: `seen` en
`state.json` (una entrada por evento conocido, con `last_seen`; ausente
>180 días se olvida y si vuelve re-avisa) — el primer pase siembra y no
avisa de nada (nada de ráfaga de ~600 avisos). Las **subidas de precio no
avisan**. La metadata para filtrar/formatear sin catálogo se cachea en
`seen` (`venue`, `address`, `types`, `start`, `photos`) y `events_meta`
(títulos de eventos filtrados no sembrados, para no re-pedir catálogo).
`state["last_catalog_sweep"]` marca el día del último barrido.

### Búsqueda por título (search-link, 0..10/día)

Cuando las sesiones no se han podido enlazar al catálogo por nombre
exacto o por el calendario diario, se hace una búsqueda a la API
(`api.search(text=título)`, 1 req por título nuevo) para intentar asociarlas a
un evento real. Sólo se acepta si hay un **único candidato** (o uno con
el título exacto normalizado).
Los títulos ya intentados quedan en `state["title_search_tried"]`
(memoria persistente), así no se vuelve a gastar una petición en el mismo;
los que resultan inválidos se marcan como vacíos y no se reintengran. El
presupuesto diario (`title_search_budget_per_day`, default 10) se lleva en
`state["search_used"][today]`; si se agota, se reintenta en el siguiente
pase o día con cuota.
