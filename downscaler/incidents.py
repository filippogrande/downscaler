"""Snapshot dell'incidente: log dei container, metriche, summary e report.

Un incidente produce UNA cartella `incidents/<data_ora>/` (data dell'inizio):

  <container>.log   log del container CON TIMESTAMP (UTC, formato docker):
                    la coda degli ultimi `pre_incident_min` minuti precedenti
                    piu' le righe prodotte fino alla chiusura
  metrics.json      lista dei campioni (inizio e fine) di iowait/load
  summary.txt       riepilogo leggibile

La cattura parte dopo il primo stop (`collect_incident_snapshot(..., "pre")`),
continua a ogni giro del loop (`capture_incident_logs`) e si ferma alla chiusura.
Fermare PRIMA e catturare DOPO e' voluto: in emergenza il primo stop non deve
aspettare il dump dei log, e i log restano perche' i servizi si fermano con
`docker compose stop` (non `down`).

Il marker e' **per container**: ogni file riparte esattamente dalla riga
successiva a quella scritta, quindi un giro lento o fallito non fa perdere
righe. Se un container scrive piu' di `log_max_lines` righe in un giro, si
tengono le PRIME N (la coda arriva al giro successivo) e il marker si sposta
sull'ultima riga scritta: niente buchi, al massimo qualche riga ripetuta.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from downscaler import config as config_mod
from downscaler.monitoring import get_glances_metrics
from downscaler.state import send_telegram

log = config_mod.log

DEFAULT_INCIDENTS_DIR = "/app/incidents"
DOCKER_TIMEOUT_SEC = 30


def _stamp(when: datetime) -> str:
    """Nome della cartella: `YYYY-MM-DD_HH-MM-SS` (ordinabile, senza ':')."""
    return when.strftime("%Y-%m-%d_%H-%M-%S")


def _parse_iso(raw: str | None, fallback: datetime) -> datetime:
    """Data ISO dallo stato, o `fallback` se manca o e' illeggibile."""
    if not raw:
        return fallback
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        log.error(f"Data illeggibile ({raw!r}): uso l'ora attuale")
        return fallback


def incident_dir(config: dict, start: datetime) -> Path:
    """Cartella dell'incidente: nome canonico, con la data d'inizio."""
    root = (config.get("incidents") or {}).get("dir", DEFAULT_INCIDENTS_DIR)
    return Path(root) / _stamp(start)


def _ensure_unique(directory: Path) -> Path:
    """Nome libero per la cartella.

    Al ritorno all'ora solare due incidenti distinti producono lo stesso stamp:
    il secondo aggiunge `_2` invece di sovrascrivere i log del primo.
    """
    candidato, contatore = directory, 2
    while candidato.exists():
        candidato = directory.with_name(f"{directory.name}_{contatore}")
        contatore += 1
    return candidato


def _containers(services: list[dict]) -> list[str]:
    """Container dei servizi gestiti, senza duplicati e senza gli one-shot."""
    return sorted({name for service in services if not service.get("one_shot") for name in service["service_names"]})


def _ensure_dir(directory: Path) -> bool:
    """Crea la cartella dell'incidente. False (con errore in log) se non riesce."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        log.error(f"Impossibile creare la cartella incidenti {directory}: {e} - snapshot saltato")
        return False
    return True


def _write(path: Path, text: str) -> None:
    """Scrive un file dell'incidente; un errore non deve far morire il loop."""
    try:
        path.write_text(text, encoding="utf-8")
    except OSError as e:
        log.error(f"Cattura log: impossibile scrivere {path}: {e}")


def _append(path: Path, text: str) -> None:
    """Appende al file dell'incidente; un errore non deve far morire il loop."""
    try:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(text)
    except OSError as e:
        log.error(f"Cattura log: impossibile appendere a {path}: {e}")


def _docker_logs(
    container: str,
    since: str | None = None,
    until: datetime | None = None,
    tail: int | None = None,
) -> tuple[str, bool]:
    """Output di `docker logs` con timestamp; `(testo, riuscita)`.

    `errors="replace"` perche' un byte non UTF-8 in un log non deve far
    esplodere il giro: il carattere diventa un segnaposto e la riga si legge.
    """
    cmd = ["docker", "logs", "--timestamps"]
    if since is not None:
        cmd += ["--since", since]
    if until is not None:
        cmd += ["--until", until.isoformat()]
    if tail is not None:
        cmd += ["--tail", str(tail)]
    cmd.append(container)
    try:
        result = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=DOCKER_TIMEOUT_SEC,
        )
    except (subprocess.TimeoutExpired, OSError, ValueError) as e:
        return f"[cattura fallita: {e}]\n", False
    if result.returncode != 0:
        return f"[cattura fallita: {result.stderr.strip()}]\n", False
    return result.stdout, True


def _line_timestamp(line: str) -> str | None:
    """Timestamp docker in testa alla riga (`--timestamps`), o None."""
    token = line.split(" ", 1)[0]
    if "T" in token and (token.endswith("Z") or "+" in token):
        return token
    return None


def _config_incidents(config: dict) -> dict:
    """Sezione `incidents`, tollerante a `incidents:` vuoto (None)."""
    return config.get("incidents") or {}


def _capture_initial(config: dict, services: list[dict], directory: Path, now: datetime) -> None:
    """Scrive la finestra pre-incidente: le ULTIME `log_max_lines` righe."""
    incidents_config = _config_incidents(config)
    minutes = incidents_config.get("pre_incident_min", 10)
    max_lines = incidents_config.get("log_max_lines", 2000)
    coda = incidents_config.get("pre_incident_lines", 10)
    window_start = now - timedelta(minutes=minutes)
    for container in _containers(services):
        text, riuscita = _docker_logs(container, since=window_start.isoformat(), until=now)
        righe = text.splitlines()
        if riuscita and not righe:
            # Container silenzioso nella finestra: almeno l'ultimo stato noto.
            text, riuscita = _docker_logs(container, tail=coda)
            righe = text.splitlines()
        if not riuscita:
            _write(directory / f"{container}.log", text)
            continue
        scartate = max(0, len(righe) - max_lines)
        if scartate:
            righe = righe[-max_lines:]
            righe.insert(0, f"[... {scartate} righe precedenti non salvate: tetto di {max_lines} righe]")
        _write(directory / f"{container}.log", "\n".join(righe) + "\n")


def _note_failure(state: dict, directory: Path, container: str, text: str) -> None:
    """Un container che non risponde si segnala una volta sola, non a ogni giro."""
    log.error(f"Cattura {container}: {text.strip()}")
    falliti = state.setdefault("log_capture_failed", [])
    if container in falliti:
        return
    falliti.append(container)
    _append(directory / f"{container}.log", text)


def capture_incident_logs(
    config: dict,
    services: list[dict],
    state: dict,
    now: datetime,
    directory: Path | None = None,
) -> None:
    """Appende a ogni container le righe nuove dal suo marker, senza buchi."""
    incidents_config = _config_incidents(config)
    if not incidents_config.get("enabled", True) or config_mod.DRY_RUN:
        return
    if not state.get("incident_start"):
        return
    target = directory or Path(state.get("incident_dir") or incident_dir(config, now))
    if not target.is_dir():
        log.error(f"Cattura log: cartella {target} assente, salto il giro")
        return
    max_lines = incidents_config.get("log_max_lines", 2000)
    markers = state.setdefault("log_capture", {})
    for container in _containers(services):
        since = markers.get(container) or state["incident_start"]
        text, riuscita = _docker_logs(container, since=since, until=now)
        if not riuscita:
            _note_failure(state, target, container, text)
            continue
        righe = text.splitlines(keepends=True)
        troncato = len(righe) > max_lines
        if troncato:
            righe = righe[:max_lines]
            log.warning(f"Cattura {container}: {len(righe)} righe in questo giro, il resto al prossimo")
        ultimo = _line_timestamp(righe[-1]) if righe else None
        if righe:
            _append(target / f"{container}.log", "".join(righe))
        # Marker sull'ultima riga scritta (o su `now` se non c'e' nulla di nuovo):
        # cosi' il giro successivo riparte esattamente da li'.
        markers[container] = ultimo or now.isoformat()
    state["log_capture"] = markers


def _write_summary(
    directory: Path,
    state: dict,
    services: list[dict],
    start: datetime,
    now: datetime,
    phase: str,
) -> None:
    """Riepilogo leggibile: finestra catturata, durata e servizi fermati."""
    minutes = max(0.0, (now - start).total_seconds() / 60)
    fermati = ", ".join(sorted(set(state.get("incident_services", [])))) or "nessuno"
    lines = [
        f"Incidente {phase}",
        f"Inizio: {start.isoformat()}",
        f"Aggiornato: {now.isoformat()}",
        f"Durata: {minutes:.0f} minuti",
        f"Servizi fermati: {fermati}",
        f"Container catturati: {len(_containers(services))}",
        "Log: per ogni container dalla finestra pre-incidente fino alla chiusura.",
    ]
    _write(directory / "summary.txt", "\n".join(lines) + "\n")


def _read_samples(path: Path) -> list:
    """Campioni gia' scritti in `metrics.json`, o lista vuota se il file manca."""
    if not path.exists():
        return []
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        log.error(f"metrics.json illeggibile ({path}): {e} - lo riscrivo da zero")
        return []
    return loaded if isinstance(loaded, list) else [loaded]


def _write_metrics(directory: Path, metrics: tuple, state: dict, now: datetime, phase: str) -> None:
    """Aggiunge un campione a `metrics.json` (inizio e fine restano entrambi)."""
    iowait_val, load_val = metrics
    path = directory / "metrics.json"
    samples = _read_samples(path)
    samples.append(
        {
            "timestamp": now.isoformat(),
            "phase": phase,
            "iowait": iowait_val,
            "load": load_val,
            "stopped_services": list(state.get("incident_services", [])),
        }
    )
    _write(path, json.dumps(samples, indent=2))


def collect_incident_snapshot(
    config: dict,
    services: list[dict],
    state: dict,
    now: datetime,
    phase: str,
    metrics_fn: Callable[[dict], tuple[float | None, float | None]] | None = None,
) -> Path | None:
    """Apre l'incidente ('start'), cattura la finestra ('pre') o chiude ('end').

    Ritorna il path della cartella, o None se gli incidenti sono disabilitati
    o siamo in dry-run. `metrics_fn` e' iniettato: i test patchano quel nome a
    livello di modulo di emergency-stop, non questa funzione.
    """
    if not _config_incidents(config).get("enabled", True):
        return None
    if config_mod.DRY_RUN:
        log.info("[dry-run] snapshot incidente non scritto")
        return None
    start = _parse_iso(state.get("incident_start"), now)
    directory = Path(state.get("incident_dir") or incident_dir(config, start))
    if phase == "start":
        directory = _ensure_unique(directory)
        state["incident_dir"] = str(directory)
    if not _ensure_dir(directory):
        return None
    if phase == "pre":
        _capture_initial(config, services, directory, now)
        return directory
    if phase == "end":
        capture_incident_logs(config, services, state, now, directory)
    read_metrics = metrics_fn or get_glances_metrics
    _write_metrics(directory, read_metrics(config), state, now, phase)
    _write_summary(directory, state, services, start, now, phase)
    log.info(f"Snapshot incidente ({phase}) in {directory}")
    return directory


def send_incident_report(
    snapshot_dir: Path,
    state: dict,
    config: dict,
    notify_fn: Callable[[str, dict], None] | None = None,
) -> None:
    """Invia report Telegram con riepilogo e path dei log."""
    notify = notify_fn or send_telegram
    if not _config_incidents(config).get("telegram_report", True):
        return
    duration_min = max(
        0.0,
        (datetime.now() - datetime.fromisoformat(state["incident_start"])).total_seconds() / 60,
    )
    fermati = sorted(set(state.get("incident_services", [])))
    message = (
        f"✅ Incidente risolto - {duration_min:.0f} minuti\n"
        f"Servizi fermati: {len(fermati)} ({', '.join(fermati)})\n"
        f"Log: {snapshot_dir}"
    )
    notify(message, config)
