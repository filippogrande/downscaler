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

# --- Path ------------------------------------------------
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

# --- Default di configurazione -----------------------------
#
# Un config vecchio (manca una chiave aggiunta dopo) non deve far crashare
# il container: le chiavi assenti prendono questi valori.
# Fonte dell'errore che questo risolve: KeyError: 'load_stop_threshold'
# e KeyError: 'stopped_services' (stato parziale scritto in dry-run).
DEFAULTS = {
    "monitor": {
        "metric": "iowait",
        "sample_interval_sec": 30,
        "window_sec": 120,
        "stop_threshold": 80.0,
        "restart_threshold": 60.0,
        "load_stop_threshold": 6.0,
        "load_restart_threshold": 4.0,
        # Super-stop: sopra queste soglie l'emergency stop ferma 2 servizi.
        "load_super_threshold": 11.0,
        "iowait_super_threshold": 95.0,
        "check_interval_sec": 60,
    },
    "recovery": {
        "calm_duration_sec": 300,
        "restart_delay_sec": 300,
    },
    "telegram": {
        "enabled": False,
        "bot_token": "",
        "chat_id": "",
    },
    # Uptime Kuma: quando il downscaler ferma un servizio apre una finestra di
    # manutenzione sui SOLI monitor elencati in `kuma_monitors` del file di
    # servizio. `enabled: false` = nessuna connessione, nessuna finestra.
    # `password` vuota = si legge da KUMA_PASSWORD (env): il file di config del
    # server non e' nel repo, ma un segreto in un file e' comunque peggio di
    # una variabile d'ambiente.
    "kuma": {
        "enabled": False,
        "url": "",
        "username": "",
        "password": "",
        "timeout_sec": 10,
        # Attesa fra `compose start` e la riapertura dei monitor: il servizio
        # deve avere il tempo di passare l'health check del monitor.
        "resume_delay_sec": 60,
    },
    "glances": {
        "url": "",
    },
    "incidents": {
        "enabled": True,
        "dir": "/mnt/applicazioni/yml/docker/emergency-stop/incidents",
        "telegram_report": True,
        # Cattura dei log: gli ultimi `pre_incident_min` minuti prima
        # dell'inizio (se in quella finestra il container non ha scritto
        # nulla, le ultime `pre_incident_lines` righe) e poi tutte le righe
        # nuove fino alla fine dell'incidente.
        "pre_incident_min": 10,
        "pre_incident_lines": 10,
        # Tetto per container a ogni giro di cattura: un servizio in loop di
        # errori non deve far crescere il file senza controllo.
        "log_max_lines": 2000,
    },
    "retention": {
        "enabled": True,
        "log_days": 30,
        "incident_days": 30,
        # Tetto complessivo (log del downscaler + cartelle incidente). Nessun tetto con 0.
        "max_total_mb": 2048,
    },
}

# Chiavi dello stato con il loro valore iniziale: uno stato parziale
# (es. scritto in dry-run prima di questa regola) viene completato.
STATE_DEFAULTS = {
    "mode": "monitor",
    "stopped_services": [],
    "last_alarm_time": None,
    "recovery_started_at": None,
    "incident_start": None,
    "incident_services": [],
    "failed_stops": [],
    "metric_window": [],
    "metric_window_load": [],
    # Marker di cattura PER CONTAINER dell'incidente in corso: la cattura
    # appende solo le righe successive, quindi i marker devono sopravvivere al
    # processo (il loop di entrypoint.sh lancia un python nuovo a ogni giro).
    "log_capture": {},
    # Container per cui la cattura e' gia' stata segnalata come fallita (una
    # riga per incidente, non una a ogni giro).
    "log_capture_failed": [],
    # Cartella dell'incidente scelta all'apertura: al ritorno all'ora solare due
    # incidenti hanno lo stesso stamp e la seconda prende un suffisso.
    "incident_dir": None,
    # La finestra pre-incidente si cattura una volta sola, dopo il primo stop.
    "pre_captured": False,
    # Finestra di manutenzione Uptime Kuma aperta da NOI (l'id sta qui, non in
    # Kuma: la riconciliazione chiude solo quello che abbiamo aperto noi).
    #   maintenance_id -> id della finestra in Kuma, None se non ce n'e'
    #   pending        -> servizio -> {monitors, monitor_ids, resume_at, released}
    #                     `resume_at` e' la scadenza della riapertura dei monitor
    #                     (ISO) e sostituisce lo `sleep` fra un giro e l'altro;
    #                     `released` marca un servizio la cui riapertura Kuma ha
    #                     rifiutato, da ritentare anche se e' ancora fermo.
    "kuma": {
        "maintenance_id": None,
        "pending": {},
    },
}

# Eccezioni del parsing YAML: safe_load alza queste (o una sottoclasse).
# Catturarle esplicitamente invece di 'except Exception' evita di ingoiare
# errori che non sono di parsing (es. un PermissionError sul file).
YAML_ERRORS = (
    yaml.YAMLError,
    UnicodeDecodeError,
    OSError,
)

# Eccezioni della lettura/scrittura JSON di stato.
JSON_ERRORS = (
    json.JSONDecodeError,
    OSError,
)

# Eccezioni di rete: ConnectionError/OSError coprono la stragrande
# maggior parte dei casi (timeout, DNS, socket chiuso).
NETWORK_ERRORS = (
    requests.RequestException,
    OSError,
)


def _merge_defaults(config: dict) -> dict:
    """Rende il config tollerante alle chiavi mancanti (unione con DEFAULTS).

    Una sezione scritta ma vuota (`monitor:` senza valori) NON sostituisce il
    default: diventerebbe `None` e ogni accesso successivo solleva TypeError,
    cioe' il container va in restart loop proprio per un config incompleto.
    """
    merged = {section: dict(values) for section, values in DEFAULTS.items()}
    for section, values in (config or {}).items():
        if section in merged:
            if isinstance(values, dict):
                merged[section].update(values)
            else:
                log.warning(f"Config: la sezione {section!r} non e' un mapping, uso i default")
            continue
        merged[section] = values
    return merged


def _normalize_state(state: dict) -> dict:
    """Completa uno stato parziale con le chiavi mancanti (STATE_DEFAULTS).

    I default sono copiati in profondita': contengono liste, e un
    `dict(STATE_DEFAULTS)` le condividerebbe con lo stato caricato. Un
    append su `state["stopped_services"]` scriverebbe allora sui default
    del modulo, contaminando ogni stato caricato dopo.
    """
    normalized = copy.deepcopy(STATE_DEFAULTS)
    for key, value in state.items():
        if isinstance(value, dict) and isinstance(normalized.get(key), dict):
            # Sezioni annidate (es. `kuma`): un update superficiale
            # sostituirebbe il default per intero e perderebbe le chiavi
            # mancanti nel file salvato.
            merged = copy.deepcopy(normalized[key])
            merged.update(value)
            normalized[key] = merged
        else:
            normalized[key] = value
    return normalized


# --- Logging ----------------------------------------------

def _setup_logging() -> None:
    """Configura il logging su file del giorno e su stdout.

    Il file e' `emergency-stop-YYYY-MM-DD.log` in `LOG_DIR`: la data nel nome e'
    cio' che permette alla retention di cancellare per eta' senza toccare il
    file attivo (che e' sempre di oggi).

    Il log e' un dettaglio secondario: se la directory non e' scrivibile (es.
    l'utente root in CI, dove /app non esiste) si logga su stdout e basta,
    invece di far fallire l'import del modulo.
    """
    log_path = daily_log_path()
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(f"ATTENZIONE: impossibile creare la directory di log {LOG_DIR}: {e}", file=sys.stderr)

    handlers = [logging.StreamHandler(sys.stdout)]
    try:
        handlers.append(logging.FileHandler(log_path, encoding="utf-8"))
    except OSError as e:
        # Meglio loggare su stdout che non partire affatto: il container
        # ripartirebbe in loop con un traceback, come e' successo.
        print(f"ATTENZIONE: impossibile scrivere il log su {log_path}: {e}", file=sys.stderr)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=handlers,
    )


_setup_logging()
log = logging.getLogger("emergency-stop")

# --dry-run si puo' attivare da env (DRY_RUN=true nel compose). I flag
# --dry-run/--no-dry-run lo aggiornano a runtime: i moduli lo rileggono da qui.
DRY_RUN = os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes", "on")
