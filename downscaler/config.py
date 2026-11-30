"""Configurazione di emergency-stop: path, default e logging.

Modulo base del package: tutti gli altri moduli di `downscaler` importano da
qui, cosi' i default e i path restano in un unico posto.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import sys
from datetime import date
from pathlib import Path

import requests
import yaml

# --- Path -------------------------------------------------------------
#
# I path si leggono da env perche' _setup_logging() gira a import: i test
# impostano EMERGENCY_STOP_LOG_DIR prima di caricare questo modulo.
CONFIG_PATH = Path(os.environ.get("EMERGENCY_STOP_CONFIG", "/app/config.yaml"))
SERVICES_DIR = Path(os.environ.get("EMERGENCY_STOP_SERVICES", "/app/services"))
STATE_PATH = Path(os.environ.get("EMERGENCY_STOP_STATE", "/app/state/state.json"))

# Il log e' UN FILE PER GIORNO dentro questa directory: la data sta nel nome,
# cosi' la retention la legge dal nome (non dal mtime) e non c'e' nulla da
# ruotare. Il compose monta la DIRECTORY, mai il singolo file: rinominare un
# file bind-montato lo sgancia dal mount e le scritture successive finiscono
# dentro il container.
LOG_DIR = Path(os.environ.get("EMERGENCY_STOP_LOG_DIR", "/app/logs"))
LOG_PREFIX = "emergency-stop"

DEFAULT_COMPOSE_FILE = "docker-compose.yml"
DEFAULT_PRIORITY = 100


def daily_log_path(day: date | None = None) -> Path:
    """Path del log del giorno: `emergency-stop-YYYY-MM-DD.log`."""
    return LOG_DIR / f"{LOG_PREFIX}-{(day or date.today()).isoformat()}.log"
