"""Configuración del proyecto: ajustes en config/abonoteatro.json y
variables de entorno (secretos y overrides).

Las credenciales (ABONO_EMAIL/ABONO_PASSWORD) y los tokens de Telegram se
leen de os.environ (en GitHub Actions, los secretos del repo). El JSON solo
lleva ajustes (ritmo, presupuestos, filtros): las claves DESCONOCIDAS se
ignoran (con aviso), los tipos se VALIDAN contra DEFAULTS (con aviso +
fallback) y las credenciales que pongas en el JSON se ignoran (con aviso).
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = ROOT / "config" / "abonoteatro.json"
# UA por defecto SEGÚN la plataforma REAL del host. Importa: en un contenedor
# Linux no hay que declararse Windows — la UA, las client hints (Sec-CH-UA-*)
# y navigator.platform tienen que decir LO MISMO, o la petición se
# contradice a sí misma (un solo detalle, pero gratis de arreglar).
# Fuente única para el navegador (human.py) y para la API (api_client.py):
# si el login dice una cosa y la API otra, el sitio correlaciona la sesión.
_UA_CHROME_131 = (
    "Mozilla/5.0 ({}; {}) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def default_ua() -> str:
    """UA estable y coherente con la plataforma del host."""
    if sys.platform.startswith("linux"):
        return _UA_CHROME_131.format("X11", "Linux x86_64")
    if sys.platform == "darwin":
        return _UA_CHROME_131.format("Macintosh", "Intel Mac OS X 10_15_7")
    return _UA_CHROME_131.format("Windows NT 10.0", "Win64; x64")


DEFAULTS: dict = {
    # (Credenciales: NUNCA aquí — van por variables de entorno/secretos.)
    # Ritmo humano: segundos entre peticiones (nunca fijo).
    "min_delay_s": 4.0,
    "max_delay_s": 11.0,
    # chrome (auto, con fallback) | chromium | bundled.
    "browser_channel": "chrome",
    # Viewport fijo "WWWxHHH" o null (1536x864). No rotar con mismas cookies.
    "viewport": None,
    # User-Agent fijo o null (= el de la plataforma real del host).
    # No rotar con mismas cookies.
    "user_agent": None,
    # Pinear las client hints (Sec-CH-UA) a la misma versión que la UA: si
    # no, la petición se contradice (UA 131 vs pistas de la versión real).
    "pin_client_hints": True,
    # Rutas (relativas a la raíz del repo).
    "profile_dir": "var/profile/chrome",
    "storage_state": "var/profile/storage_state.json",
    # Presupuestos anti-baneo (requests/día).
    "catalog_per_page": 1000,
    "catalog_max_pages": 6,
    "title_search_budget_per_day": 10,
    "collide_budget_per_day": 4,
    "daily_enrich_budget_per_day": 120,
    "daily_enrich_budget_per_pass": 20,
    # Lista de reglas independientes: el evento avisa si cumple
    # CUALQUIERA (OR). Dentro de una regla se exigen TODOS sus campos (AND):
    #   {"price_above": 15}
    #   {"venues": ["Sala X"]}
    #   {"types": ["Y"], "price_above": 20}
    # Una regla sin criterios se descarta (no un "todo" accidental).
    # Si `filters` está vacío o no existe, no hay filtros (se avisa todo).
    "filters": [],
    # Filtros inversos (lista negra): si el evento cumple CUALQUIERA de estas
    # reglas (OR), NO se avisa aunque pase `filters`. Misma sintaxis que `filters`.
    # Se evalúa primero y tiene prioridad.
    "exclude_filters": [],
    # Relogueo automático ante sesión muerta (STOP 401),
    # con guardas: máx 1 login/run, cooldown relogin_cooldown_h, ventana
    # horaria ES diurna auto_relogin_window, y JAMÁS ante captcha/429.
    # Sin credencial disponible queda en no-op con aviso (nunca bucle).
    "auto_relogin": True,
    "relogin_cooldown_h": 12,
    "auto_relogin_window": [7, 22],
}

# Variable de entorno por clave.
# Las credenciales NO van por aquí: solo se leen de os.environ directamente
# en auth_login.py y scrape.py.
ENV_MAP = {
    "min_delay_s": ("ABONO_MIN_DELAY_S", float),
    "max_delay_s": ("ABONO_MAX_DELAY_S", float),
    "browser_channel": ("ABONO_BROWSER_CHANNEL", str),
    "viewport": ("ABONO_VIEWPORT", str),
    "user_agent": ("ABONO_UA", str),
    "pin_client_hints": ("ABONO_PIN_CLIENT_HINTS", bool),
    "profile_dir": ("PROFILE_DIR", str),
    "storage_state": ("STORAGE_STATE", str),
    "catalog_per_page": ("ABONO_CATALOG_PER_PAGE", int),
    "catalog_max_pages": ("ABONO_CATALOG_MAX_PAGES", int),
    "title_search_budget_per_day": ("ABONO_SEARCH_BUDGET", int),
    "collide_budget_per_day": ("ABONO_COLLIDE_BUDGET", int),
    "daily_enrich_budget_per_day": ("ABONO_DAILY_ENRICH_BUDGET", int),
    "daily_enrich_budget_per_pass": ("ABONO_DAILY_ENRICH_BUDGET_PER_PASS", int),
    "exclude_filters": ("ABONO_EXCLUDE_FILTERS", str),
    "auto_relogin": ("ABONO_AUTO_RELOGIN", bool),
    "relogin_cooldown_h": ("ABONO_RELOGIN_COOLDOWN_H", int),
    "auto_relogin_window": ("ABONO_RELOGIN_WINDOW", str),
}


def _coerce(raw: str, typ):
    """Env (siempre str) al tipo pedido. Estricto: la basura lanza ValueError
    (el llamador avisa e ignora) en vez de desactivar silenciosamente."""
    if typ is bool:
        v = raw.strip().lower()
        if v in ("1", "true", "yes", "on"):
            return True
        if v in ("0", "false", "no", "off"):
            return False
        raise ValueError(f"bool no válido: {raw!r}")
    if typ is int:
        if re.fullmatch(r"[+-]?\d+", raw.strip()):
            return int(raw.strip())
        raise ValueError(f"int no válido: {raw!r}")
    if typ is float:
        v = float(raw)
        if not math.isfinite(v):
            raise ValueError(f"float no válido: {raw!r}")
        return v
    return raw


def _finite_float(value):
    """float finito o None (bool y enteros gigantes no cuentan)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        f = float(value)
    except (OverflowError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _valid_json(key, value):
    """(ok, valor) validando el JSON contra el tipo de DEFAULTS[key].

    Los bool no cuelan como int; los NaN/inf no cuelan como float; la ventana
    horaria tiene que ser [lo, hi] de 0-23. Si no encaja: aviso + default.
    """
    want = DEFAULTS[key]
    if key in ("filters", "exclude_filters"):
        # Lista de reglas. Cada regla: price_above / venues / types (todos los
        # campos presentes se exigen; AND). Las reglas se combinan con OR.
        if value is None:
            return True, []
        if not isinstance(value, list):
            return False, []
        rules = []
        for i, rule in enumerate(value):
            if not isinstance(rule, dict):
                print(
                    f"config: {key}[{i}] no es un objeto; se ignora.", file=sys.stderr
                )
                continue
            unknown = [
                k
                for k in rule
                if k not in ("price_above", "venues", "types")
                and not str(k).startswith("_")
            ]
            if unknown:
                print(
                    f"config: {key}[{i}] claves desconocidas {unknown}; se ignoran.",
                    file=sys.stderr,
                )
            out: dict = {}
            bad = False
            if "price_above" in rule:
                pv = rule["price_above"]
                if pv is None:
                    pass
                else:
                    fv = _finite_float(pv)
                    if fv is None:
                        print(
                            f"config: {key}[{i}].price_above no válido; "
                            "regla ignorada.",
                            file=sys.stderr,
                        )
                        bad = True
                    else:
                        out["price_above"] = fv
            if not bad:
                for field in ("venues", "types"):
                    if field not in rule:
                        continue
                    fv = rule[field]
                    if fv is None:
                        fv_list = []
                    elif isinstance(fv, str):
                        fv_list = [fv]
                    elif isinstance(fv, list):
                        fv_list = [
                            x.strip() for x in fv if isinstance(x, str) and x.strip()
                        ]
                    else:
                        print(
                            f"config: {key}[{i}].{field} no válido; regla ignorada.",
                            file=sys.stderr,
                        )
                        bad = True
                        break
                    if fv_list:
                        out[field] = fv_list
            if bad:
                continue
            if not out:
                print(f"config: {key}[{i}] sin criterios; se ignora.", file=sys.stderr)
                continue
            rules.append(out)
        return True, rules
    if key in ("viewport", "user_agent"):
        # None o str no vacío (viewport además con forma WWWWxHHH);
        # un 123 aquí rompería las cabeceras aguas abajo. Se guarda la
        # forma normalizada para que el consumidor no re-parsee.
        if value is None:
            return True, None
        if isinstance(value, str) and value.strip():
            if key == "viewport":
                norm = value.strip().lower().replace(" ", "")
                if not re.fullmatch(r"\d{1,4}x\d{1,4}", norm):
                    return False, want
                return True, norm
            return True, value
        return False, want
    if key == "auto_relogin_window":
        # list [lo, hi] o "lo-hi": la forma final la valida load() abajo.
        if isinstance(value, (list, tuple)):
            if len(value) == 2 and all(
                isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= 23
                for x in value
            ):
                return True, [int(value[0]), int(value[1])]
            return False, want
        if isinstance(value, str):
            return True, value
        return False, want
    if want is None:
        return True, value
    if isinstance(want, bool):
        if isinstance(value, bool):
            return True, value
        if isinstance(value, str):
            try:
                return True, _coerce(value, bool)
            except ValueError:
                return False, want
        return False, want
    if isinstance(want, int):
        if isinstance(value, bool):
            return False, want
        if isinstance(value, int):
            return True, value
        if isinstance(value, float) and value.is_integer():
            return True, int(value)
        return False, want
    if isinstance(want, float):
        f = _finite_float(value)
        return (True, f) if f is not None else (False, want)
    if isinstance(want, str):
        # Rutas y canal: "" o solo-espacios rompería resolve() aguas abajo
        # (ValueError) o el lanzamiento del navegador. Se rechaza y se usa
        # el default con aviso.
        if key in ("profile_dir", "storage_state", "browser_channel"):
            if isinstance(value, str) and value.strip():
                return True, value.strip() if key == "browser_channel" else value
            return False, want
        return (True, value) if isinstance(value, str) else (False, want)
    if isinstance(want, list):
        return (True, value) if isinstance(value, list) else (False, want)
    if isinstance(want, dict):
        return (True, value) if isinstance(value, dict) else (False, want)
    return False, want


def load() -> dict:
    cfg = dict(DEFAULTS)
    try:
        if CONFIG_FILE.exists():
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                for k in DEFAULTS:
                    if k in data:
                        ok, v = _valid_json(k, data[k])
                        if ok:
                            cfg[k] = v
                        else:
                            print(
                                f"config/abonoteatro.json: '{k}' no válido "
                                f"({data[k]!r}), uso default.",
                                file=sys.stderr,
                            )
                for k in data:
                    if k not in DEFAULTS and not str(k).startswith("_"):
                        print(
                            f"config/abonoteatro.json: clave desconocida '{k}' "
                            "(se ignora; ver config/abonoteatro.example.json).",
                            file=sys.stderr,
                        )
                    if str(k).upper() in (
                        "ABONO_EMAIL",
                        "ABONO_PASSWORD",
                        "EMAIL",
                        "PASSWORD",
                    ):
                        print(
                            f"config/abonoteatro.json: '{k}' parece credencial: "
                            "el JSON nunca lleva secretos (van por entorno); "
                            "se ignora.",
                            file=sys.stderr,
                        )
            else:
                print(
                    "config/abonoteatro.json no es un objeto JSON: uso "
                    "defaults + entorno.",
                    file=sys.stderr,
                )
    except Exception as e:
        print(
            f"config/abonoteatro.json ilegible ({e}), uso valores + entorno.",
            file=sys.stderr,
        )
    for key, (var, typ) in ENV_MAP.items():
        raw = os.getenv(var, "")
        if raw != "":
            # Rutas/canal con solo-espacios romperían resolve()/launch:
            # se ignoran con aviso en vez de dejar "".
            if (
                key
                in (
                    "profile_dir",
                    "storage_state",
                    "browser_channel",
                    "viewport",
                    "user_agent",
                )
                and not raw.strip()
            ):
                print(f"{var} vacío, ignoro (uso default).", file=sys.stderr)
                continue
            try:
                cfg[key] = _coerce(raw, typ)
            except ValueError:
                print(f"{var}='{raw}' no válido, ignoro.", file=sys.stderr)
    pass
    # ABONO_RELOGIN_WINDOW="7-22" (también "7,22"): a [lo, hi].
    # Sin soporte nocturno ([22,7]): el código no expresa wrap; se rechaza.
    hrs = cfg.get("auto_relogin_window")
    if isinstance(hrs, str):
        m = re.fullmatch(r"\s*(\d{1,2})\s*[-,]\s*(\d{1,2})\s*", hrs)
        if m and all(0 <= int(x) <= 23 for x in m.groups()):
            cfg["auto_relogin_window"] = [int(m.group(1)), int(m.group(2))]
        else:
            print(
                f"ventana de relogin '{hrs}' no válida (7-22), uso default.",
                file=sys.stderr,
            )
            cfg["auto_relogin_window"] = DEFAULTS["auto_relogin_window"]
    if not (
        isinstance(cfg.get("auto_relogin_window"), list)
        and len(cfg["auto_relogin_window"]) == 2
        and all(
            isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= 23
            for x in cfg["auto_relogin_window"]
        )
        and cfg["auto_relogin_window"][0] < cfg["auto_relogin_window"][1]
    ):
        if cfg.get("auto_relogin_window") != DEFAULTS["auto_relogin_window"]:
            print(
                f"ventana de relogin {cfg.get('auto_relogin_window')!r} no válida "
                "(exige [lo, hi] con lo<hi), uso default.",
                file=sys.stderr,
            )
        cfg["auto_relogin_window"] = DEFAULTS["auto_relogin_window"]
    # Rangos con sentido: fuera de rango = default + aviso. Los topes evitan
    # que un override convierta el pase en una ráfaga (per_page 10000, 100
    # páginas, 500 búsquedas) o desactive el cooldown de relogin.
    for _k, _lo, _hi in (
        ("catalog_per_page", 1, 1000),
        ("catalog_max_pages", 1, 10),
        ("title_search_budget_per_day", 0, 50),
        ("collide_budget_per_day", 0, 100),
        ("daily_enrich_budget_per_day", 1, 120),
        ("daily_enrich_budget_per_pass", 1, 120),
        ("relogin_cooldown_h", 1, 168),
    ):
        _v = cfg.get(_k)
        if (
            not isinstance(_v, bool)
            and isinstance(_v, (int, float))
            and _lo <= _v <= _hi
        ):
            if isinstance(_v, float) and _v.is_integer():
                cfg[_k] = int(_v)
        else:
            if _v != DEFAULTS[_k]:
                print(
                    f"config: '{_k}'={_v!r} fuera de rango "
                    f"({_lo}..{_hi}), uso default.",
                    file=sys.stderr,
                )
            cfg[_k] = DEFAULTS[_k]
    if cfg.get("min_delay_s", 0) > cfg.get("max_delay_s", 0):
        print("config: min_delay_s > max_delay_s, uso defaults.", file=sys.stderr)
        cfg["min_delay_s"] = DEFAULTS["min_delay_s"]
        cfg["max_delay_s"] = DEFAULTS["max_delay_s"]
    for _dk in ("min_delay_s", "max_delay_s"):
        # La doctrina anti-ban exige >=2 s entre requests; por encima de
        # 120 s el pase se vuelve inútil. Fuera de ahí, default.
        _v = cfg.get(_dk)
        if (
            isinstance(_v, bool)
            or not isinstance(_v, (int, float))
            or not (2.0 <= _v <= 120.0)
        ):
            if _v != DEFAULTS[_dk]:
                print(
                    f"config: '{_dk}'={_v!r} fuera de 2..120 s "
                    "(doctrina anti-ban), uso default.",
                    file=sys.stderr,
                )
            cfg[_dk] = DEFAULTS[_dk]
    # viewport/UA con espacios = la forma limpia (el viewport además ya viene
    # validado por _valid_json).
    if isinstance(cfg.get("viewport"), str):
        cfg["viewport"] = cfg["viewport"].strip()
    if isinstance(cfg.get("user_agent"), str):
        cfg["user_agent"] = cfg["user_agent"].strip()
    # viewport vacío = fijo por defecto
    v = cfg.get("viewport")
    if isinstance(v, str) and not v.strip():
        cfg["viewport"] = None
    # UA vacía = la de la plataforma real del host (navegador y API iguales)
    if not cfg.get("user_agent"):
        cfg["user_agent"] = default_ua()
    return cfg


CFG: dict = load()


def get(key: str, default: Any = None) -> Any:
    """Acceso a CFG con default."""
    return CFG.get(key, default)


def resolve(path_value: str) -> str:
    """Rutas relativas -> absolutas desde la raíz del repo."""
    if not isinstance(path_value, str) or not path_value.strip():
        raise ValueError(f"ruta no válida: {path_value!r}")
    # Un espacio de más al copiar (ABONO_STORAGE_STATE=" var/...") no debe
    # crear una ruta distinta que no existe.
    p = Path(os.path.expandvars(os.path.expanduser(path_value.strip())))
    return str(p if p.is_absolute() else ROOT / p)
