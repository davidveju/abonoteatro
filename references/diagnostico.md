# Diagnóstico del pase — recetas (0 requests salvo que se indique)

Ejecutar siempre desde la raíz del repo con el intérprete que tiene `curl_cffi`. Datos en var/data/: state.json, events_catalog.json, novelties.json, run_log.jsonl.

## «¿Por qué saltó este aviso?»

1. Filtros: importa scripts/scrape.py y aplica `scrape._event_matches(ev)` al evento de novelties.json → regla OR que cruzó (price_above / venues / types).
2. ¿Ya estaba en `seen`? Su `first_seen` en state.json dice si era novedad del pase o evento ya visto con fechas nuevas.
3. ¿Fecha antigua? Si `dates` del aviso trae solo `start_display` y es pasada, era un re-listado sin funciones futuras → el guard «novedad sin fecha futura» debió sembrar SIN avisar; si aún avisó, se quitó el guard o cambió el dato en la plataforma.
4. Homónimos: agrupa eventos por `scrape.norm_name(name)`; si hay ≥2 con la misma clave, el cruce por título NO los linka y sus fechas van por calendario diario o por detalle de evento. Un aviso de homónimo con fecha podrida casi siempre es esto.

## «¿Cuánto queda del backlog de homónimos?»

Grupos = títulos con ≥2 eventos; resuelto = grupo presente en `state["collide_map"]`. Pendiente REAL solo son los grupos que además tienen sesiones en los calendarios de los meses bajados sin asignar: un grupo no cacheado SIN sesiones este/próximo mes no cuesta ni bloquea nada (la vía diaria lo cubrirá cuando toque).

## «¿Cuántas peticiones lleva hoy?» / auditoría de gasto API

Clasifica `run_log.jsonl` (eventos `api_get` y `api_get_retry`) por día natural de Europe/Madrid y por FORMA de la URL — ojo, el calendario MENSUAL y el DIARIO acaban ambos en dígitos:

- `calendar/YYYY/MM$` → calendario mensual (se pide nov y dic en CADA pase).
- `calendar/YYYY/MM/DD$` → calendario diario de rescate (1 req por FECHA, no por pase).
- `web/events?…` → páginas de catálogo (1 por pase: 1×1000, cortafuegos 6).
- `…/{eid}/event_sessions_individuals` (un eventId en la URL) → detalle de evento (desambiguación de homónimos; tope `collide_budget_per_day` por día).
- Resto → auth/verificación de sesión.

Órdenes de magnitud sanos: 2 API por pase estable (los 2 calendarios; +1 si toca barrido diario o resolución de título desconocido). Para el desglose ya hecho, sin escribir código:

```bash
python3 scripts/request_audit.py --last 7
```

Si una MISMA fecha del rescate diario se repite en la mayoría de los pases del día, es fallo de caché, no demanda real: la caché por fecha (`state["daily_cache"]`, 30 días) debería cubrirla tras la primera. Audita primero el gasto; no bajes la frecuencia del cron por culpa de una caché rota.

## «¿Cuándo se publicó X?» / «¿publican el fin de semana?»

Decodifica el UUIDv7 de `event_id` (ver references/abonoteatro.md → «IDs de evento») e histograma por día de la semana en Europe/Madrid. Ojo: el id es el alta de la FICHA, no del espectáculo; y solo se han observado diffs L-V — nunca afirmar «no publican en fin de semana» sin pases de fin de semana que respalden.

## «¿Se ha ejecutado el cron?»

En GitHub Actions: `gh run list --workflow abonoteatro.yml --limit 10` (o la pestaña Actions). El estado vive en la rama `state` cifrado (`state.tar.gz.enc`); la cola de avisos es `novelty_queue.json`. El «novedades: N» del pase NO es el número de publicaciones nuevas: los filtrados jamás se siembran y ese número es estable entre pases.
