"""Comandi docker: disponibilita' del CLI, stato dei container, stop e start."""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from downscaler import config as config_mod

log = config_mod.log


def _docker_available() -> bool:
    """True se il CLI docker e' raggiungibile.

    L'immagine deve installarlo (`apk add docker-cli`): senza il binario ogni
    chiamata solleva FileNotFoundError e il container riparte in loop.
    """
    return Path("/usr/bin/docker").exists() or _which("docker") is not None


def _which(program: str) -> str | None:
    """Percorso dell'eseguibile in PATH, o None se assente."""
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        candidate = Path(directory) / program
        if candidate.is_file():
            return str(candidate)
    return None


def ps_names() -> list[str] | None:
    """Nomi dei container in esecuzione, o **None** se lo stato e' ignoto.

    None non e' "nessun container": `docker ps` che non risponde (CLI assente,
    timeout, exit code) e' un'informazione mancante, e chi decide qualcosa
    (es. "il servizio e' fermo?") deve trattarla come tale invece di leggere
    una lista vuota come "tutto fermo".
    """
    try:
        ps = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}"],
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
        )
    except FileNotFoundError:
        log.error("CLI docker non trovata nel container: serve `apk add docker-cli`")
        return None
    except (subprocess.TimeoutExpired, OSError) as e:
        # `docker ps` che non risponde e' proprio il caso in cui il server e'
        # sotto stress: non deve far morire il giro.
        log.error(f"`docker ps` non ha risposto: {e}")
        return None
    if ps.returncode != 0:
        log.error(f"`docker ps` fallito: {ps.stderr.strip()}")
        return None
    return [line.strip() for line in ps.stdout.splitlines() if line.strip()]


def running_containers(service_names: list[str]) -> list[str]:
    """Container in esecuzione il cui nome e' in `service_names` (confronto esatto).

    Stato ignoto -> [] (l'health check non deve tentare restart a caso). Chi
    deve distinguere "fermo" da "non lo so" usa `ps_names()`, che ritorna None.
    """
    if not service_names:
        return []
    names = ps_names()
    if names is None:
        return []
    wanted = set(service_names)
    return [name for name in names if name in wanted]


def is_service_running(service: dict, running_check: Callable[[list[str]], list[str]] | None = None) -> bool:
    """True se almeno un container del servizio e' in esecuzione.

    `running_check` e' iniettato: i test patchano il nome a livello di modulo
    di emergency-stop, non questa funzione.
    """
    check = running_check or running_containers
    return bool(check(service["service_names"]))


def _compose_cmd(service: dict) -> list[str]:
    """Comando `docker compose -f <file>` per il servizio."""
    return ["docker", "compose", "-f", str(service["compose_dir"] / service["compose_file"])]


def stop_service(service: dict) -> bool:
    """Ferma un servizio con `docker compose stop` (mai in --dry-run).

    `stop` e NON `down`: `down` distrugge il container e con lui il suo log
    (json-file), quindi durante l'incidente i log del servizio non sarebbero
    piu' leggibili ne' catturabili. `stop` lascia il container al suo posto e
    `start` lo riaccende in un secondo, senza ricreare niente sotto carico.

    La verifica dopo lo stop usa `ps_names()` direttamente: se `docker ps`
    non risponde lo stato e' IGNOTO e lo stop va considerato fallito, non
    riuscito (running_containers() ritorna [] anche in quel caso).
    """
    cmd = _compose_cmd(service) + ["stop"]
    if config_mod.DRY_RUN:
        log.info(f"[dry-run] STOP: {service['name']} -> {' '.join(cmd)}")
        return True
    log.info(f"STOP: {service['name']} -> {' '.join(cmd)}")
    try:
        result = subprocess.run(
            cmd, check=False, capture_output=True, text=True, errors="replace", timeout=120
        )
    except subprocess.TimeoutExpired:
        # Il timeout puo' capitare DOPO che il container si e' fermato: lo stato
        # reale vale piu' dell'exit code. Se pero' nemmeno `docker ps` risponde,
        # lo stato e' IGNOTO: non e' uno stop riuscito.
        log.warning(f"STOP {service['name']}: docker compose non risponde entro 120s, verifico lo stato")
        names = ps_names()
        if names is None:
            log.error(f"STOP {service['name']}: stato ignoto dopo il timeout, lo considero fallito")
            return False
        if not set(service["service_names"]) & set(names):
            log.info(f"OK {service['name']} spento comunque")
            return True
        log.error(f"{service['name']} ancora attivo dopo il timeout")
        return False
    except OSError as e:
        log.error(f"Errore stop {service['name']}: {e}")
        return False
    if result.returncode != 0:
        log.error(f"Errore stop {service['name']}: {result.stderr}")
        return False
    time.sleep(5)
    names = ps_names()
    if names is None:
        log.error(f"STOP {service['name']}: `docker ps` non risponde, esito non determinabile: lo considero fallito")
        return False
    if set(service["service_names"]) & set(names):
        log.error(f"{service['name']} ancora attivo dopo stop!")
        return False
    log.info(f"OK {service['name']} spento correttamente")
    return True


def start_service(service: dict) -> bool:
    """Riaccende un servizio con `docker compose start` (mai in --dry-run).

    `start` riusa il container esistente: i log restano e non si ricrea nulla.
    Se il container non esiste piu' (rimosso a mano, `docker prune`) o
    l'immagine e' sparita, si ripiega su `up -d`: il container viene ricreato
    e il suo log riparte da zero, e lo si dice nel log.
    """
    cmd = _compose_cmd(service) + ["start"]
    if config_mod.DRY_RUN:
        log.info(f"[dry-run] START: {service['name']} -> {' '.join(cmd)}")
        return True
    log.info(f"START: {service['name']} -> {' '.join(cmd)}")
    try:
        result = subprocess.run(
            cmd, check=False, capture_output=True, text=True, errors="replace", timeout=120
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        log.error(f"Errore start {service['name']}: {e}")
        return False
    if result.returncode == 0:
        log.info(f"OK {service['name']} riavviato")
        return True
    log.warning(
        f"`compose start` fallito per {service['name']} ({result.stderr.strip()}): "
        f"provo `up -d` (container ricreato, log del container azzerati)"
    )
    return _recreate_service(service)


def _recreate_service(service: dict) -> bool:
    """Ripiego: ricrea il container con `docker compose up -d`."""
    cmd = _compose_cmd(service) + ["up", "-d"]
    try:
        result = subprocess.run(
            cmd, check=False, capture_output=True, text=True, errors="replace", timeout=120
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        log.error(f"Errore start {service['name']}: {e}")
        return False
    if result.returncode != 0:
        log.error(f"Errore start {service['name']}: {result.stderr}")
        return False
    log.info(f"OK {service['name']} riavviato (container ricreato)")
    return True
