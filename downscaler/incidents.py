"""Snapshot dell'incidente: log dei container, metriche, summary e report.

Un incidente produce UNA cartella `incidents/<data_ora>/` (data dell'inizio):

  <container>.log   log del container CON TIMESTAMP (UTC, formato docker):
                    la coda degli ultimi `pre_incident_min` minuti precedenti
                    piu' le righe prodotte fino alla chiusura
  metrics.json      lista dei campioni (inizio e fine) di iowait/load
  summary.txt       riepilogo leggibile

La cattura parte dopo il primo stop (`collect_incident_snapshot(..., "pre")`),
continua a ogni giro del loop (`capture_incident_logs`) e alla chiusura svuota
l'arretrato (`_drain`), poi si ferma. Fermare PRIMA e catturare DOPO e' voluto:
in emergenza il primo stop non deve aspettare il dump dei log, e i log restano
perche' i servizi si fermano con `docker compose stop` (non `down`).

Il marker e' **per container** ed e' una coppia `(timestamp, quante righe con
quel timestamp sono gia' state scritte)`: `docker logs --since` e' inclusivo,
quindi senza il contatore l'ultima riga verrebbe riscritta a ogni giro e - se
il confine del tetto cade dentro un blocco di righe con lo stesso timestamp -
la cattura non avanzerebbe piu'. Il contatore fa ripartire esattamente dopo le
righe scritte, senza duplicati e senza buchi.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from downscaler import config as config_mod
from downscaler.monitoring import get_glances_metrics
from downscaler.state import send_telegram

log = config_mod.log

# Stesso valore dei DEFAULTS di config.py: due default diversi per la stessa
# cartella significherebbero snapshot in un path effimero, senza alcun errore.
DEFAULT_INCIDENTS_DIR = "/mnt/applicazioni/yml/docker/emergency-stop/incidents"
DOCKER_TIMEOUT_SEC = 30
# Quanti giri di svuotamento alla chiusura (tetto di sicurezza: 20 x
# log_max_lines righe per container, poi l'eventuale resto resta dichiarato).
DRAIN_PASSES = 20

# Formato di `docker logs --timestamps`: RFC 3339 in UTC, con offset possibile.
_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")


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


def _config_incidents(config: dict) -> dict:
    """Sezione `incidents`, tollerante a `incidents:` vuoto (None)."""
    return config.get("incidents") or {}


def _int_option(incidents_config: dict, key: str, default: int, minimum: int = 1) -> int:
    """Intero da config, con default e minimo: un `null` o uno 0 non devono rompere."""
    try:
        numero = int(incidents_config.get(key))
    except (TypeError, ValueError):
        return default
    return max(minimum, numero)


def incident_dir(config: dict, start: datetime) -> Path:
    """Cartella dell'incidente: nome canonico, con la data d'inizio."""
    root = _config_incidents(config).get("dir") or DEFAULT_INCIDENTS_DIR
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


def _write(path: Path, text: str) -> bool:
    """Scrive un file dell'incidente. False se non ci riesce (il loop continua)."""
    try:
        path.write_text(text, encoding="utf-8")
    except OSError as e:
        log.error(f"Cattura log: impossibile scrivere {path}: {e}")
        return False
    return True


def _ends_with_newline(path: Path) -> bool:
    """True se il file esiste e termina con un a capo (o e' vuoto)."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            if handle.tell() == 0:
                return True
            handle.seek(-1, 2)
            return handle.read(1) == b"\n"
    except OSError:
        return True


def _append(path: Path, text: str) -> bool:
    """Appende al file dell'incidente. False se la scrittura fallisce.

    Il chiamante DEVE usare il valore di ritorno: se non si e' scritto nulla il
    marker non deve avanzare, altrimenti quel tratto di log e' perso in
    silenzio (disco pieno, filesystem in sola lettura).

    Una riga senza a capo finale (output bufferizzato) non deve incollarsi alla
    riga precedente: qui il blocco viene chiuso e, se serve, si apre una riga.
    """
    if not text:
        return True
    if not text.endswith("\n"):
        text += "\n"
    if not _ends_with_newline(path):
        text = "\n" + text
    try:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(text)
    except OSError as e:
        log.error(f"Cattura log: impossibile appendere a {path}: {e}")
        return False
    return True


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
    """Timestamp docker in testa alla riga (RFC 3339, con o senza offset)."""
    token = line.split(" ", 1)[0]
    return token if _TS_RE.match(token) else None


def _ts_key(timestamp: str | None) -> datetime | None:
    """Timestamp confrontabile in ora locale naive, o None se illeggibile.

    Due formati convivono: i marker dello stato sono `datetime.now().isoformat()`
    (locale, senza fuso) e i timestamp di `docker logs -t` sono UTC con la `Z`.
    Confrontarli cosi' come sono solleva `TypeError: can't compare offset-naive
    and offset-aware datetimes`, che durante un incidente fa morire il giro
    (e con `set -e` nell'entrypoint anche il container). Qui si normalizza
    tutto a ora locale naive.
    """
    if not timestamp:
        return None
    try:
        valore = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    if valore.tzinfo is not None:
        return valore.astimezone().replace(tzinfo=None)
    return valore


def _marker(state: dict, container: str, since: str) -> tuple[str, int]:
    """Marker del container: `(timestamp, righe con quel timestamp gia' scritte)`.

    Accetta anche il vecchio formato (una stringa), cosi' uno `state.json`
    scritto da una versione precedente non fa saltare la cattura.
    """
    raw = (state.get("log_capture") or {}).get(container)
    if isinstance(raw, dict):
        return raw.get("ts") or since, int(raw.get("skip") or 0)
    if isinstance(raw, str) and raw:
        return raw, 0
    return since, 0


def _drop_written(righe: list[str], since: str, skip: int) -> list[str]:
    """Toglie le righe gia' scritte: `--since` e' inclusivo e le ripeterebbe."""
    if skip <= 0:
        return righe
    viste = 0
    for indice, riga in enumerate(righe):
        if _line_timestamp(riga) != since:
            continue
        viste += 1
        if viste == skip:
            return righe[indice + 1 :]
    return []


def _count_ts(righe: list[str], timestamp: str | None) -> int:
    """Quante righe scritte hanno il timestamp del marker (da saltare al giro dopo)."""
    if timestamp is None:
        return 0
    return sum(1 for riga in righe if _line_timestamp(riga) == timestamp)


def _capture_initial(config: dict, services: list[dict], directory: Path, now: datetime) -> None:
    """Scrive la finestra pre-incidente: le ULTIME `log_max_lines` righe."""
    incidents_config = _config_incidents(config)
    minutes = _int_option(incidents_config, "pre_incident_min", 10, minimum=0)
    max_lines = _int_option(incidents_config, "log_max_lines", 2000)
    coda = _int_option(incidents_config, "pre_incident_lines", 10)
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
        if not righe:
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


def _target_dir(config: dict, state: dict, now: datetime) -> Path:
    """Cartella dell'incidente in corso.

    Il fallback usa l'ORARIO D'INIZIO, non `now`: con uno `state.json` di una
    versione precedente (senza `incident_dir`) la cartella ricostruita da `now`
    non esisterebbe mai e la cattura salterebbe ogni giro.
    """
    salvata = state.get("incident_dir")
    if salvata:
        return Path(salvata)
    return incident_dir(config, _parse_iso(state.get("incident_start"), now))


def capture_incident_logs(
    config: dict,
    services: list[dict],
    state: dict,
    now: datetime,
    directory: Path | None = None,
) -> int:
    """Appende a ogni container le righe nuove dal suo marker. Ritorna quante righe."""
    incidents_config = _config_incidents(config)
    if not incidents_config.get("enabled", True) or config_mod.DRY_RUN:
        return 0
    if not state.get("incident_start"):
        return 0
    target = directory or _target_dir(config, state, now)
    if not target.is_dir():
        log.error(f"Cattura log: cartella {target} assente, salto il giro")
        return 0
    max_lines = _int_option(incidents_config, "log_max_lines", 2000)
    markers = state.setdefault("log_capture", {})
    scritti = 0
    for container in _containers(services):
        since, skip = _marker(state, container, state["incident_start"])
        text, riuscita = _docker_logs(container, since=since, until=now)
        if not riuscita:
            _note_failure(state, target, container, text)
            continue
        righe = _drop_written(text.splitlines(keepends=True), since, skip)
        troncato = len(righe) > max_lines
        if troncato:
            righe = righe[:max_lines]
            log.warning(f"Cattura {container}: {len(righe)} righe in questo giro, il resto al prossimo")
        if not righe:
            # Niente di nuovo: il marker va a `now`, altrimenti ogni giro
            # riscansionerebbe lo stesso tratto del file di docker.
            markers[container] = {"ts": now.isoformat(), "skip": 0}
            continue
        ultimo = _line_timestamp(righe[-1])
        if not _append(target / f"{container}.log", "".join(righe)):
            continue  # marker invariato: al giro buono quelle righe si rileggono
        scritti += len(righe)
        nuovo = ultimo or now.isoformat()
        precedente = markers.get(container)
        precedente_ts = precedente.get("ts") if isinstance(precedente, dict) else None
        # Mai far regredire il marker (orologio che torna indietro): si
        # rileggerebbe tutto il tratto gia' scritto.
        vecchio = _ts_key(precedente_ts)
        if vecchio is not None and (_ts_key(nuovo) or vecchio) < vecchio:
            continue
        markers[container] = {"ts": nuovo, "skip": _count_ts(righe, ultimo)}
    state["log_capture"] = markers
    return scritti


def _drain(
    config: dict, services: list[dict], state: dict, now: datetime, directory: Path
) -> None:
    """Svuota l'arretrato alla chiusura: il "prossimo giro" qui non esiste.

    Senza questo, un container che scrive piu' di `log_max_lines` righe a giro
    lascerebbe fuori proprio la coda (gli ultimi minuti, la parte che serve).
    """
    for _ in range(DRAIN_PASSES):
        if capture_incident_logs(config, services, state, now, directory) == 0:
            return
    log.warning(
        f"Cattura: arretrato oltre {DRAIN_PASSES} giri di svuotamento, "
        "il resto resta non catturato (dichiarato qui)"
    )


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
    directory = _target_dir(config, state, now)
    if phase == "start":
        directory = _ensure_unique(directory)
        # `incident_dir` si salva SOLO se la cartella esiste: altrimenti la
        # cattura di ogni giro cercherebbe un path che non c'e'.
        if _ensure_dir(directory):
            state["incident_dir"] = str(directory)
        else:
            return None
    if not _ensure_dir(directory):
        return None
    if phase == "pre":
        _capture_initial(config, services, directory, now)
        return directory
    if phase == "end":
        _drain(config, services, state, now, directory)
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
        f"Incidente risolto - {duration_min:.0f} minuti\n"
        f"Servizi fermati: {len(fermati)} ({', '.join(fermati)})\n"
        f"Log: {snapshot_dir}"
    )
    notify(message, config)
