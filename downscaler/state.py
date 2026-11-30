"""Stato persistente (state.json) e notifiche Telegram."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path

import requests

from downscaler import config as config_mod
from downscaler.config import JSON_ERRORS, NETWORK_ERRORS, STATE_DEFAULTS

log = config_mod.log


def load_state(path: Path | None = None) -> dict:
    """Carica lo stato, completando le chiavi mancanti.

    Serve perche' uno stato scritto da una versione precedente (o in
    dry-run) puo' non avere tutte le chiavi: senza questo completamento
    il primo accesso solleva KeyError e il container va in loop.

    I default sono copiati in profondita': contengono liste, e un
    `dict(STATE_DEFAULTS)` le condividerebbe con lo stato caricato, quindi
    un append sullo stato scriverebbe sui default del modulo.
    """
    state_path = path or config_mod.STATE_PATH
    state = copy.deepcopy(STATE_DEFAULTS)
    if state_path.exists():
        try:
            loaded = json.loads(state_path.read_text())
            if isinstance(loaded, dict):
                state.update(loaded)
            else:
                log.error(f"Stato non e' un JSON object ({state_path}), riparto da zero")
        except JSON_ERRORS as e:
            log.error(f"Stato illeggibile ({state_path}: {e}), riparto da zero")
    return state


def save_state(state: dict, path: Path | None = None) -> bool:
    """Salva lo stato in modo atomico. False se la scrittura non e' riuscita.

    In dry-run NON viene scritto: l'obiettivo del dry-run e' non toccare
    nulla di persistente. La finestra delle metriche viene comunque
    accumulata in memoria durante il giro, quindi la media mobile non
    riparte da zero a ogni esecuzione.

    Si scrive su un file temporaneo e si rinomina: `write_text` sul file vero
    lascia, se il processo muore a meta' (OOM sotto carico, kill, corrente),
    uno `state.json` troncato. `load_state` lo tratterebbe come "riparto da
    zero" e la finestra di manutenzione di Kuma resterebbe aperta per sempre,
    perche' senza `kuma.maintenance_id` nessuno sa piu' di averla aperta.

    Un errore di scrittura (disco pieno, volume in sola lettura) non deve far
    morire il giro, ma NON e' un dettaglio: ritorna False, e chi sta per
    fermare un servizio lo usa per annullare lo stop. Proseguire come se lo
    stato fosse salvato lascerebbe una finestra di manutenzione orfana in Kuma
    (nessuno sa piu' di averla aperta) e un servizio spento senza traccia.
    """
    if config_mod.DRY_RUN:
        log.info("[dry-run] stato NON scritto")
        return True
    state_path = path or config_mod.STATE_PATH
    temporaneo = state_path.with_name(f"{state_path.name}.tmp")
    try:
        # Il `mkdir` sta DENTRO il try: se il volume e' montato in sola lettura
        # o `/app/state` e' un file, prima sollevava FileExistsError/EROFS e il
        # contratto "False se non ha scritto" saltava: _stop_one non annullava
        # lo stop e la finestra restava orfana in Kuma (successo davvero il
        # 23-24/10/26 con /mnt/applicazioni in `:ro`).
        state_path.parent.mkdir(parents=True, exist_ok=True)
        with temporaneo.open("w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporaneo, state_path)
    except OSError as e:
        log.error(f"Stato NON salvato ({state_path}: {e}): il giro prosegue senza stato aggiornato")
        try:
            temporaneo.unlink()
        except OSError:
            pass
        return False
    return True


def send_telegram(message: str, config: dict) -> None:
    """Invia notifica Telegram (mai in --dry-run)."""
    if config_mod.DRY_RUN:
        log.info(f"[dry-run] notifica Telegram non inviata: {message[:60]!r}")
        return
    tg = config.get("telegram", {})
    if not tg.get("enabled"):
        return
    token = tg.get("bot_token", "")
    chat_id = tg.get("chat_id", "")
    if not token or not chat_id or "INSERISCI" in token:
        log.warning("Telegram non configurato, salto notifica")
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        resp = requests.post(url, json={"chat_id": chat_id, "text": message}, timeout=10)
        resp.raise_for_status()
        log.info(f"Notifica Telegram inviata: {message[:50]}...")
    except NETWORK_ERRORS as e:
        # `str(e)` di requests contiene l'URL, e l'URL contiene il token del
        # bot: nel log (tenuto 30 giorni, montato sull'host) non deve finire.
        codice = getattr(getattr(e, "response", None), "status_code", "?")
        log.error(f"Errore invio Telegram: {e.__class__.__name__} (status {codice})")
