"""Directorio de navegadores Playwright del proyecto.

Por defecto se usa ``var/ms-playwright`` (junto a la raíz del repo).
``ABONO_PLAYWRIGHT_BROWSERS_PATH`` permite apuntar a otra ruta; no se
hereda el valor genérico ``PLAYWRIGHT_BROWSERS_PATH`` del entorno.
"""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT = ROOT / "var" / "ms-playwright"


def default_path() -> Path:
    """Ruta por defecto: var/ms-playwright del repo."""
    return DEFAULT


def browsers_path() -> Path:
    """Ruta final de navegadores, relativa al repo si no es absoluta."""
    raw = (os.environ.get("ABONO_PLAYWRIGHT_BROWSERS_PATH") or "").strip()
    path = Path(os.path.expandvars(os.path.expanduser(raw))) if raw else default_path()
    return path if path.is_absolute() else ROOT / path


def configure() -> Path:
    """Crea la ruta y exporta ``PLAYWRIGHT_BROWSERS_PATH`` para este proceso."""
    path = browsers_path()
    path.mkdir(parents=True, exist_ok=True)
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(path)
    return path
