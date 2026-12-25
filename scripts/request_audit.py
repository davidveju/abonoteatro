#!/usr/bin/env python3
"""Auditoría del gasto API de abonoteatro desde var/data/run_log.jsonl (0 requests).

Uso:
    python3 scripts/request_audit.py                # hoy (Europe/Madrid)
    python3 scripts/request_audit.py 2026-11-03     # un día concreto
    python3 scripts/request_audit.py --last 7       # últimos N días + total

Clasifica las requests del run_log (`api_get`, `api_get_retry`, `session_refresh`
y `get`, incluidos los reintentos) por tipo de endpoint. TRAMPA conocida:
el calendario MENSUAL (.../calendar/2026/11) y el DIARIO
(.../calendar/2026/11/05) acaban ambos en número y ambos contienen
'_individuals'; las regex van ancladas al final de la URL para no
confundirlos (el mensual se contaría como diario, y los detalles de evento
como calendarios).
"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

MAD = ZoneInfo("Europe/Madrid")
MENSUAL = re.compile(r"calendar/\d{4}/\d{2}$")
DIARIO = re.compile(r"calendar/\d{4}/\d{2}/\d{2}$")


def classify(url: str) -> str:
    if MENSUAL.search(url):
        return "calendario mensual (actual+siguiente)"
    if DIARIO.search(url):
        return "calendario diario (rescate fechas)"
    if "event_sessions_individuals" in url:
        return "detalle de evento (homónimos)"
    if "web/events" in url:
        return "catálogo / búsqueda"
    if "/auth/" in url or "users/me" in url:
        return "auth/verificación"
    return "auth/otro"


def main(argv: list[str]) -> int:
    log = Path(__file__).resolve().parent.parent / "var" / "data" / "run_log.jsonl"
    if not log.exists():
        print(f"sin run_log: {log}", file=sys.stderr)
        return 1
    # El run_log se sella en UTC; "hoy" debe ser el día natural de Madrid,
    # igual que el resto de cortes del proyecto (cron, presupuestos, caché).
    today_d = datetime.now(MAD).date()
    today = today_d.strftime("%Y-%m-%d")
    target = next((a for a in argv if re.fullmatch(r"\d{4}-\d{2}-\d{2}", a)), None)
    last = None
    if "--last" in argv:
        i = argv.index("--last")
        last = int(argv[i + 1]) if len(argv) > i + 1 else 7
        target = None
    if not target and not last:
        target = today

    start_iso = (today_d - timedelta(days=last - 1)).strftime("%Y-%m-%d") \
        if last else (target or today)
    per_day: dict[str, Counter] = defaultdict(Counter)
    with log.open(encoding="utf-8") as fh:
        for line in fh:
            try:
                d = json.loads(line)
            except Exception:
                continue
            # Un reintento también es una request real contra la API.
            if d.get("event") not in (
                "api_get",
                "api_get_retry",
                "session_refresh",
                "get",
            ):
                continue
            ts = d.get("ts")
            if not isinstance(ts, (int, float)):
                continue
            day = datetime.fromtimestamp(ts, MAD).strftime("%Y-%m-%d")
            if not (start_iso <= day <= (target or today)):
                continue
            ev = d.get("event")
            url = d.get("url")
            if ev == "session_refresh":
                bucket = "refresh de sesión (session_refresh)"
            else:
                bucket = classify(str(url or ""))
            per_day[day][bucket] += 1
    if not per_day:
        print(f"sin peticiones registradas ({start_iso}→{target or today})")
        return 0
    agg: Counter = Counter()
    for day in sorted(per_day):
        cnt = per_day[day]
        agg.update(cnt)
        print(f"— {day} —")
        for k, v in cnt.most_common():
            print(f"  {v:4d}  {k}")
        print(f"  TOTAL: {sum(cnt.values())}")
    if last:
        print(f"== total {last} días ==")
        for k, v in agg.most_common():
            print(f"  {v:4d}  {k}")
        print(f"  TOTAL: {sum(agg.values())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
