"""Configuración general de Modo Guerrero."""
import os
from pathlib import Path

APP_NAME = "Modo Guerrero"
VERSION = os.getenv("APP_VERSION", "dev")

DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "modo-guerrero.db"

# Clave para cifrar el token de Garmin. Si no se define, se genera un fichero en DATA_DIR.
APP_SECRET_KEY = os.getenv("APP_SECRET_KEY", "")

# Pausa entre llamadas a Garmin (segundos) para no provocar bloqueos.
GARMIN_PAUSE = float(os.getenv("GARMIN_PAUSE", "1.0"))

# Valores por defecto de los ajustes editables desde la web.
DEFAULT_SETTINGS = {
    "sync_interval_min": 60,
    "health_backfill_days": 180,
    "fit_per_run": 40,
    "hr_max": None,
    "hr_rest": None,
    "weekly_goal_km": 30,
    "monthly_goal_km": 120,
    "yearly_goal_km": 1200,
    "theme": "auto",
    # escala con la que se abre cada pestaña
    "default_views": {"salud": 30, "forma": 90, "stats": "month"},
    "accent": "#ff6b2c",
    "widgets": [
        {"id": "week", "visible": True, "wide": False, "cols": 4},
        {"id": "fitness", "visible": True, "wide": False, "cols": 4},
        {"id": "health", "visible": True, "wide": False, "cols": 4},
        {"id": "last", "visible": True, "wide": False, "cols": 4},
        {"id": "records", "visible": True, "wide": False, "cols": 4},
        {"id": "month", "visible": True, "wide": False, "cols": 4},
        {"id": "predictions", "visible": True, "wide": False, "cols": 4},
        {"id": "weeks_chart", "visible": True, "wide": True, "cols": 8},
        {"id": "year_progress", "visible": True, "wide": True, "cols": 8},
        {"id": "next_race", "visible": True, "wide": False, "cols": 4},
        {"id": "today_session", "visible": True, "wide": False, "cols": 4},
        {"id": "shoes", "visible": True, "wide": False, "cols": 4},
        {"id": "calendar", "visible": True, "wide": False, "cols": 4},
        {"id": "sleep_perf", "visible": True, "wide": False, "cols": 4},
    ],
}

# Duraciones de la curva de ritmo (segundos)
PACE_CURVE_DURATIONS = [30, 60, 120, 180, 300, 600, 900, 1200, 1800, 2700, 3600, 5400, 7200, 10800, 14400]

# Distancias para mejores esfuerzos / récords (metros, etiqueta)
RECORD_DISTANCES = [
    (400, "400 m"),
    (1000, "1 km"),
    (1609.344, "1 milla"),
    (5000, "5 km"),
    (10000, "10 km"),
    (15000, "15 km"),
    (21097.5, "Media maratón"),
    (42195, "Maratón"),
]
