"""Snapshot dell'incidente: log dei container, metriche, summary e report.

Un incidente produce UNA cartella `incidents/<data_ora>/` (data dell'inizio):

  <container>.log   log del container CON TIMESTAMP, dall'inizio dell'incidente
                    alla fine: la coda degli ultimi `pre_incident_min` minuti
                    precedenti (o le ultime `pre_incident_lines` righe, se in
                    quella finestra il container non ha scritto nulla) piu' le
                    righe prodotte fino alla chiusura
  metrics.json      lista dei campioni (inizio e fine) di iowait/load
  summary.txt       riepilogo leggibile

La cattura parte con l'allarme (`collect_incident_snapshot(..., "start")`),
continua a ogni giro del loop (`capture_incident_logs`) appendendo solo le righe
nuove, e si ferma alla chiusura.

Perche' solo la finestra dell'incidente e non tutto lo storico: un servizio in
loop di errori riempirebbe il disco. La finestra e' pero' piu' larga
dell'incidente, perche' la causa sta quasi sempre nei minuti subito prima.
La cattura durante l'incidente funziona perche' i servizi si fermano con
`docker compose stop` (non `down`): il container e il suo log non vengono
distrutti.

Una cattura fallita (docker che non risponde, container sparito) lascia nel file
la riga `[cattura fallita: ...]`: quel tratto non viene riletto al giro dopo, ma
il buco e' dichiarato nel file invece di passare in silenzio.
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
DOCKER_TIMEOUT_SEC = 60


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
        log.error(f"Data di cattura illeggibile ({raw!r}): uso l'ora attuale")
        return fallback


def incident_dir(config: dict, start: datetime) -> Path:
    """Cartella dell'incidente: una sola per incidente, con la data d'inizio."""
    root = config.get("incidents", {}).get("dir", DEFAULT_INCIDENTS_DIR)
    return Path(root) / _stamp(start)


def _containers(services: list[dict]) -> list[str]:
    """Container dei servizi gestiti, senza duplicati e senza gli one-shot.

    Gli one-shot (`one_shot: true`) sono batch da cron: non hanno un container
    residente, quindi `docker logs` risponderebbe sempre "No such container".
    """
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
    since: datetime | None = None,
    until: datetime | None = None,
    tail: int | None = None,
) -> tuple[str, bool]:
    """Output di `docker logs` con timestamp; `(testo, riuscita)`.

    `errors="replace"` perche' un byte non UTF-8 in un log non deve far
    esplodere il giro: il carattere diventa un segnaposto e la riga si legge.
    """
    cmd = ["docker", "logs", "--timestamps"]
    if since is not None:
        cmd += ["--since", since.isoformat()]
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


def _capture_initial(config: dict, services: list[dict], directory: Path, now: datetime) -> None:
    """Scrive per ogni container la finestra prima dell'incidente (file completo)."""
    incidents_config = config.get("incidents", {})
    minutes = incidents_config.get("pre_incident_min", 10)
    lines = incidents_config.get("pre_incident_lines", 10)
    window_start = now - timedelta(minutes=minutes)
    for container in _containers(services):
        text, riuscita = _docker_logs(container, since=window_start, until=now)
        if not riuscita or not text.strip():
            # Nessuna riga nella finestra (container silenzioso): meglio la coda
            # del log, che almeno mostra l'ultimo stato noto.
            text, _ = _docker_logs(container, tail=lines)
        _write(directory / f"{container}.log", text)


def capture_incident_logs(
    config: dict,
    services: list[dict],
    state: dict,
    now: datetime,
    directory: Path | None = None,
    advance: bool = True,
) -> None:
    """Appende ai file dell'incidente solo le righe nuove da dopo l'ultima cattura.

    `log_max_lines` limita le righe prese per container in un singolo giro: un
    servizio in loop di errori non deve far crescere il file senza controllo.
    """
    incidents_config = config.get("incidents", {})
    if not incidents_config.get("enabled", True) or config_mod.DRY_RUN:
        return
    if not state.get("incident_start"):
        return
    target = directory or incident_dir(config, _parse_iso(state.get("incident_start"), now))
    if not target.is_dir():
        log.error(f"Cattura log: cartella {target} assente, salto il giro")
        return
    max_lines = incidents_config.get("log_max_lines", 2000)
    since = _parse_iso(state.get("log_capture_since") or state.get("incident_start"), now)
    for container in _containers(services):
        text, riuscita = _docker_logs(container, since=since, until=now, tail=max_lines)
        if text.strip():
            _append(target / f"{container}.log", text)
        if riuscita and text.count("\n") >= max_lines:
            log.warning(f"Cattura {container}: troncata a {max_lines} righe in questo giro")
        if not riuscita:
            log.error(f"Cattura {container}: fallita, il file dice da quando manca")
    if advance:
        state["log_capture_since"] = now.isoformat()


def _write_summary(
    directory: Path,
    state: dict,
    services: list[dict],
    start: datetime,
    now: datetime,
    phase: str,
) -> None:
    """Riepilogo leggibile: finestra catturata, durata e servizi fermati."""
    minutes = (now - start).total_seconds() / 60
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
    """Apre (fase 'start') o chiude (fase 'end') la cartella dell'incidente.

    Ritorna il path della cartella, o None se gli incidenti sono disabilitati
    o siamo in dry-run. `metrics_fn` e' iniettato: i test patchano quel nome a
    livello di modulo di emergency-stop, non questa funzione.
    """
    if not config.get("incidents", {}).get("enabled", True):
        return None
    if config_mod.DRY_RUN:
        log.info("[dry-run] snapshot incidente non scritto")
        return None
    start = _parse_iso(state.get("incident_start"), now)
    directory = incident_dir(config, start)
    if not _ensure_dir(directory):
        return None
    if phase == "start":
        _capture_initial(config, services, directory, now)
        state["log_capture_since"] = now.isoformat()
    else:
        # Ultima passata senza spostare il marker: il marker viene azzerato
        # subito dopo dalla chiusura dell'incidente.
        capture_incident_logs(config, services, state, now, directory, advance=False)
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
    incidents_config = config.get("incidents", {})
    if not incidents_config.get("telegram_report", True):
        return
    duration_min = (datetime.now() - datetime.fromisoformat(state["incident_start"])).total_seconds() / 60
    fermati = sorted(set(state.get("incident_services", [])))
    message = (
        f"✅ Incidente risolto - {duration_min:.0f} minuti\n"
        f"Servizi fermati: {len(fermati)} ({', '.join(fermati)})\n"
        f"Log: {snapshot_dir}"
    )
    notify(message, config)
