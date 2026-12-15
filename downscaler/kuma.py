"""Finestre di manutenzione Uptime Kuma per i servizi fermati dal downscaler.

Perche' una finestra di manutenzione e non la pausa del monitor: la pausa la
mette anche l'utente a mano, e il downscaler non puo' distinguere le due. La
finestra invece la crea il downscaler e il suo id sta in `state.json`: la
riconciliazione chiude solo quello che ha aperto lui, e non tocca mai la pausa
manuale di un monitor (qui `pause_monitor` / `resume_monitor` non si chiamano
proprio).

Una finestra per incidente: contiene i monitor di tutti i servizi fermati e si
restringe man mano che i servizi tornano su: i monitor che escono vengono
toltati dalla finestra. Quando non resta nessun monitor la finestra viene messa
in pausa e cancellata.

Chi non ha `kuma_monitors` nel file di servizio non viene mai toccato: la
mappatura e' esplicita di proposito, perche' indovinare il servizio dal nome del
monitor silenzierebbe quello sbagliato.
"""

from __future__ import annotations

import copy
import os
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from socketio.exceptions import SocketIOError
from uptime_kuma_api import MaintenanceStrategy, UptimeKumaApi, UptimeKumaException
from uptime_kuma_api.exceptions import Timeout as KumaTimeout

from downscaler import config as config_mod

if TYPE_CHECKING:
    from collections.abc import Callable

log = config_mod.log

# Messaggio di errore: una costante, non una stringa dentro il `raise` (EM101).
# Nome senza "password" nel nome: bandit lo leggerebbe come segreto hardcoded.
CREDENZIALI_ASSENTI = "credenziali mancanti (kuma.username/password o KUMA_USERNAME/KUMA_PASSWORD)"

# Come Kuma puo' mancare: connessione/login falliti (UptimeKumaException),
# chiamata in timeout, socket caduto, rete. In quel caso il giro prosegue senza
# aprire ne' chiudere niente: il caso peggiore e' il rumore di oggi, mai il
# silenzio di un alert.
KUMA_ERRORS = (UptimeKumaException, KumaTimeout, SocketIOError, OSError)


def connect_kuma(config: dict) -> UptimeKumaApi:
    """Client autenticato su Kuma. Solleva uno di `KUMA_ERRORS` se non ci parla.

    La API key del UI non serve qui: l'API di scrittura e' socket.io e vuole
    utente + password (quella chiave vale solo per `/metrics`).
    Nome utente e password si leggono dal config o, se vuote, da `KUMA_USERNAME`
    e `KUMA_PASSWORD`: nessuna credenziale va in un file che si committa.
    """
    kuma = config["kuma"]
    username = kuma.get("username") or os.environ.get("KUMA_USERNAME", "")
    password = kuma.get("password") or os.environ.get("KUMA_PASSWORD", "")
    if not username or not password:
        raise UptimeKumaException(CREDENZIALI_ASSENTI)
    # `or 10`: un `timeout_sec:` vuoto nel config arriva come None, e `float(None)`
    # e' un TypeError che non e' in KUMA_ERRORS: ucciderebbe il giro.
    api = UptimeKumaApi(kuma["url"], timeout=float(kuma.get("timeout_sec") or 10))
    try:
        api.login(username, password)
    except KUMA_ERRORS:
        api.disconnect()
        raise
    return api


def _window(state: dict) -> dict:
    """La sezione `kuma` dello stato, completata e ripulita dai tipi sbagliati.

    Uno stato scritto da una versione precedente non ha questa sezione, e uno
    scritto a mano puo' avere `pending: null` o mancare di `maintenance_id`:
    senza questo controllo il primo accesso farebbe morire il giro.
    """
    defaults = config_mod.STATE_DEFAULTS["kuma"]
    window = state.get("kuma")
    if not isinstance(window, dict):
        window = copy.deepcopy(defaults)
        state["kuma"] = window
        return window
    for key, value in defaults.items():
        if key not in window:
            # La chiave mancante va creata: uno stato con `kuma: {pending: {}}`
            # faceva KeyError su `maintenance_id` e uccideva il giro.
            window[key] = copy.deepcopy(value)
            continue
        # I default a `None` (l'id della finestra) non si toccano: li scrive Kuma.
        if value is None:
            continue
        if not isinstance(window[key], type(value)):
            window[key] = copy.deepcopy(value)
    _sanitize_pending(window)
    return window


def _sanitize_pending(window: dict) -> None:
    """Scarta le voci di `pending` inutilizzabili e completa le chiavi.

    Uno stato manomesso (`{"example-media": null}`, `monitor_ids` assente o con un
    `None` dentro) faceva AttributeError/TypeError a meta' riconciliazione, e
    il giro moriva a ogni esecuzione perche' lo stato non veniva mai riscritto
    pulito. Scartare una voce riapre quei monitor: il verso sicuro, perche' un
    alert in piu' e' meglio di un monitor muto per sempre.
    """
    for name, entry in list(window["pending"].items()):
        ids = entry.get("monitor_ids") if isinstance(entry, dict) else None
        if not isinstance(ids, list):
            log.error(f"Kuma: voce di pending illeggibile ({name}), la scarto")
            window["pending"].pop(name)
            continue
        # Gli id devono essere interi: con un `None` o una stringa nella lista,
        # `sorted()` in _silenced_ids solleva TypeError e il giro muore.
        validi = [monitor_id for monitor_id in ids if isinstance(monitor_id, int)]
        if len(validi) != len(ids):
            log.error(f"Kuma: id di monitor illeggibili per {name}, li scarto")
            entry["monitor_ids"] = validi
        entry.setdefault("resume_at", None)
        entry.setdefault("monitors", [])


def _monitor_index(monitors: list[dict]) -> dict[str, list[int]]:
    """Indice nome -> id dei monitor. Un nome duplicato resta duplicato."""
    index: dict[str, list[int]] = {}
    for monitor in monitors:
        index.setdefault(monitor.get("name"), []).append(monitor.get("id"))
    return index


def _silenced_ids(pending: dict) -> list[int]:
    """Gli id dei monitor da TENERE silenziati, senza duplicati.

    Le voci marcate `released` sono escluse: significano "questo servizio va
    riaperto, Kuma non ha ancora accettato". Rimetterle nella finestra
    all'apertura di un altro servizio risilenzierebbe per un giro un servizio
    che e' acceso (e se cade proprio in quel giro l'alert non parte).
    """
    return sorted(
        {
            monitor_id
            for entry in pending.values()
            if not entry.get("released")
            for monitor_id in entry["monitor_ids"]
        }
    )


class KumaWindow:
    """La finestra di manutenzione del downscaler: apre, restringe, chiude.

    Il client si costruisce alla prima chiamata che serve davvero: un giro
    senza servizi da silenziare non apre nessuna connessione a Kuma.
    """

    def __init__(
        self, config: dict, state: dict, connect: Callable[[dict], UptimeKumaApi] | None = None
    ) -> None:
        """`connect(config) -> client` e' iniettabile: i test usano un finto."""
        self.config = config
        self.state = state
        self._connect = connect or connect_kuma
        self._api = None
        self._unreachable = False

    # -- connessione ----------------------------------------------------
    def enabled(self) -> bool:
        """True se la feature e' attiva in config e c'e' un URL."""
        kuma = self.config.get("kuma") or {}
        return bool(kuma.get("enabled")) and bool(kuma.get("url"))

    def _client(self) -> UptimeKumaApi | None:
        """Il client, o None se Kuma non e' configurato o non risponde.

        Dopo il primo errore non si ritenta nello stesso giro: ogni tentativo
        costa il timeout intero e il giro ha altro da fare.
        """
        if self._unreachable or not self.enabled():
            return None
        if self._api is not None:
            return self._api
        try:
            self._api = self._connect(self.config)
        except KUMA_ERRORS as exc:
            log.error(f"Uptime Kuma non raggiungibile: {exc} - proseguo senza finestre di manutenzione")
            self._unreachable = True
            return None
        return self._api

    def close(self) -> None:
        """Chiude la connessione: la libreria la tiene viva, e il processo esce."""
        if self._api is None:
            return
        try:
            self._api.disconnect()
        except KUMA_ERRORS as exc:
            log.warning(f"Kuma: errore chiudendo la connessione: {exc}")
        self._api = None

    # -- apertura -------------------------------------------------------
    def open_for_service(self, service: dict, now: datetime) -> None:
        """Silenzia i monitor del servizio. Va chiamata PRIMA dello stop.

        Aperta dopo, il monitor puo' accorgersi del down nel mezzo e notificare
        un guasto che il downscaler sta gestendo di proposito.
        """
        names = list(service.get("kuma_monitors") or [])
        if not names:
            return
        if config_mod.DRY_RUN:
            log.info(f"[dry-run] Kuma: aprirei la manutenzione per {service['name']} ({', '.join(names)})")
            return
        if not self.enabled():
            log.warning(f"Kuma non configurato: {service['name']} viene fermato senza finestra di manutenzione")
            return
        api = self._client()
        if api is None:
            return
        ids = self._resolve(api, service["name"], names)
        if not ids:
            return
        window = _window(self.state)
        if self._ensure_window(api, window, now, service["name"]) is None:
            return
        previous = window["pending"].get(service["name"]) or {}
        pending = dict(window["pending"])
        pending[service["name"]] = {
            "monitors": sorted({*names, *(previous.get("monitors") or [])}),
            "monitor_ids": sorted({*ids, *(previous.get("monitor_ids") or [])}),
            "resume_at": None,
        }
        if not self._sync(api, window, f"apertura su {service['name']}", pending):
            # Kuma non ha applicato il silenzio: l'intento resta nello stato e la
            # riconciliazione lo riprova. Non registrarlo lascerebbe il monitor
            # attivo su uno stop pianificato (alert falso per tutto il fermo) e
            # la finestra verrebbe cancellata vuota al giro dopo.
            window["pending"] = pending
            log.warning(f"Kuma: silenzio di {service['name']} non applicato, riprovo al prossimo giro")

    def _resolve(self, api: UptimeKumaApi, service_name: str, names: list[str]) -> list[int]:
        """Nomi dei monitor -> id, senza indovinare: nome assente = errore nel log."""
        try:
            index = _monitor_index(api.get_monitors())
        except KUMA_ERRORS as exc:
            log.error(f"Kuma: impossibile leggere i monitor ({exc}): {service_name} resta non silenziato")
            return []
        ids: list[int] = []
        for name in names:
            found = index.get(name) or []
            if len(found) == 1:
                ids.append(found[0])
            elif not found:
                log.error(
                    f"Kuma: il monitor {name!r} di {service_name} non esiste - "
                    "correggi kuma_monitors nel file di servizio"
                )
            else:
                log.error(f"Kuma: {len(found)} monitor si chiamano {name!r}: non silenzio nessuno dei due")
        return ids

    def _ensure_window(
        self, api: UptimeKumaApi, window: dict, now: datetime, service_label: str = "il servizio"
    ) -> int | None:
        """Id della finestra aperta, creandola se non c'e'. None se Kuma non collabora."""
        if window["maintenance_id"] is not None:
            return window["maintenance_id"]
        try:
            result = api.add_maintenance(
                title=f"downscaler {now:%Y-%m-%d %H:%M}",
                description=(
                    "Finestra aperta da Emergency Stop: i servizi di questa finestra sono spenti "
                    "per carico sul server. Si chiude da sola quando tornano su."
                ),
                strategy=MaintenanceStrategy.MANUAL,
                active=True,
            )
        except KUMA_ERRORS as exc:
            # Senza questa cattura un timeout usciva da handle_monitor e, con
            # `set -e` nell'entrypoint, uccideva il loop del container proprio
            # durante l'emergenza. Il servizio si ferma lo stesso, senza
            # finestra: meglio il rumore di oggi che il downscaler morto.
            log.error(f"Kuma: finestra non creata ({exc}): {service_label} si ferma senza manutenzione")
            return None
        mid = result.get("maintenanceID") if isinstance(result, dict) else None
        if mid is None:
            log.error(f"Kuma: risposta inattesa ad addMaintenance: {result!r}")
            return None
        window["maintenance_id"] = mid
        log.info(f"Kuma: finestra di manutenzione #{mid} aperta")
        return mid

    # -- chiusura -------------------------------------------------------
    def schedule_resume(self, service_name: str, now: datetime) -> None:
        """Avvia il timer di riapertura dei monitor di un servizio riavviato.

        Non e' uno `sleep`: ogni giro del loop e' un processo nuovo, quindi la
        scadenza va nello stato (`resume_at`) e la chiusura la fa la
        riconciliazione del primo giro che la trova passata.
        """
        entry = _window(self.state)["pending"].get(service_name)
        if entry is None:
            return
        # `or 60` e non il default di `.get`: un `resume_delay_sec:` vuoto nel
        # config arriva come None, e `int(None)` ucciderebbe il giro DOPO lo
        # start riuscito ma PRIMA del salvataggio (stato incoerente, monitor
        # silenziato su un servizio acceso).
        delay = int(self.config["kuma"].get("resume_delay_sec") or 60)
        entry["resume_at"] = (now + timedelta(seconds=delay)).isoformat()
        log.info(f"Kuma: monitor di {service_name} restano silenziati per altri {delay}s")

    def release(self, service_name: str, reason: str) -> None:
        """Toglie i monitor di un servizio dalla finestra (chiude se resta vuota)."""
        window = _window(self.state)
        if service_name not in window["pending"]:
            return
        if config_mod.DRY_RUN:
            log.info(f"[dry-run] Kuma: chiuderei la manutenzione di {service_name} ({reason})")
            return
        # L'intento di riaprire si registra PRIMA di parlare con Kuma: se la
        # connessione fallisce (o la chiamata viene rifiutata) la marca resta
        # nello stato e la riconciliazione riprova, togliendo il servizio anche
        # se e' ancora in `stopped_services` (start fallito: il servizio e' giu'
        # e l'alert deve partire). Marchiare solo sul rifiuto della chiamata
        # lasciava il monitor muto quando a mancare era la connessione.
        window["pending"][service_name]["released"] = True
        api = self._client()
        if api is None:
            return
        pending = dict(window["pending"])
        pending.pop(service_name)
        if self._sync(api, window, reason, pending):
            log.info(f"Kuma: riapro i monitor di {service_name} ({reason})")

    def release_expired(self, now: datetime, reason: str = "fine incidente") -> None:
        """Riapre solo i monitor la cui attesa e' scaduta; gli altri restano muti.

        Alla fine dell'incidente `release_all` riaprirebbe anche il servizio
        riavviato pochi secondi prima, contro il `resume_delay_sec` promesso:
        con i default (60s contro lo sleep di 300s) non si vede, con
        `resume_delay_sec` piu' lungo di `restart_delay_sec` si. Il resto lo
        chiude la riconciliazione quando la scadenza arriva.
        """
        window = _window(self.state)
        if not window["pending"]:
            return
        if config_mod.DRY_RUN:
            log.info(f"[dry-run] Kuma: chiuderei la manutenzione ({reason})")
            return
        api = self._client()
        if api is None:
            return
        self._sync(api, window, reason, self._release_finished(now))

    def release_all(self, reason: str = "fine incidente") -> None:
        """Chiude la finestra intera: nessun monitor resta silenziato."""
        window = _window(self.state)
        if not window["pending"]:
            return
        if config_mod.DRY_RUN:
            log.info(f"[dry-run] Kuma: chiuderei la manutenzione dell'incidente ({reason})")
            return
        api = self._client()
        if api is None:
            return
        self._sync(api, window, reason, {})

    def _sync(self, api: UptimeKumaApi, window: dict, what: str, pending: dict | None = None) -> bool:
        """Applica a Kuma l'elenco dei monitor di `pending` (default: quello attuale).

        `add_monitor_maintenance` sul server Kuma SOSTITUISCE l'elenco dei
        monitor della finestra (l'handler fa DELETE + insert di quelli passati):
        passando il set rimasto, i monitor che escono tornano a notificare.

        Lo stato si tocca SOLO dopo una chiamata riuscita: se Kuma cade a meta',
        il giro successivo ritrova la finestra e riprova invece di dimenticarla.
        """
        proposed = window["pending"] if pending is None else pending
        mid = window["maintenance_id"]
        if mid is None:
            # Nessuna finestra aperta: niente da fare su Kuma, lo stato si allinea.
            window["pending"] = proposed
            return True
        ids = _silenced_ids(proposed)
        try:
            if ids:
                api.add_monitor_maintenance(mid, [{"id": monitor_id} for monitor_id in ids])
            else:
                api.pause_maintenance(mid)
                api.delete_maintenance(mid)
        except KUMA_ERRORS as exc:
            log.error(f"Kuma: {what} non applicato sulla finestra #{mid} ({exc}), riprovo al prossimo giro")
            return False
        window["pending"] = proposed
        if ids:
            return True
        window["maintenance_id"] = None
        log.info(f"Kuma: finestra di manutenzione #{mid} chiusa e cancellata ({what})")
        return True

    # -- riconciliazione ------------------------------------------------
    def reconcile(self, now: datetime) -> None:
        """Chiude quello che il downscaler ha aperto e non serve piu'.

        Regola unica: nessun monitor silenziato senza un servizio fermo dal
        downscaler. Una finestra che non e' nostra (`maintenance_id` assente
        dallo stato) non viene mai toccata.

        Si risincronizza a ogni giro in cui c'e' una finestra, anche se il
        pending non e' cambiato: lo stato non viene mai scritto senza la
        conferma di Kuma, quindi questa e' l'unica via per riprovare un
        `add_monitor_maintenance` fallito al giro prima.
        """
        window = _window(self.state)
        if window["maintenance_id"] is None and not window["pending"]:
            return
        if config_mod.DRY_RUN:
            log.info("[dry-run] Kuma: riconciliazione saltata")
            return
        api = self._client()
        if api is None:
            return
        if not self._still_in_kuma(api, window):
            return
        self._sync(api, window, "riconciliazione", self._release_finished(now))

    def _still_in_kuma(self, api: UptimeKumaApi, window: dict) -> bool:
        """True se la nostra finestra esiste ancora; se e' sparita la dimentico.

        Cancellarla a mano dalla UI e' legittimo: i monitor sono gia' tornati
        attivi, quindi basta smettere di credere di averla aperta.
        """
        mid = window["maintenance_id"]
        if mid is None:
            return True
        try:
            maintenances = api.get_maintenances()
        except KUMA_ERRORS as exc:
            log.error(f"Kuma: impossibile elencare le manutenzioni ({exc}), non tocco nulla")
            return False
        if any(item.get("id") == mid for item in maintenances):
            return True
        log.warning(f"Kuma: la finestra #{mid} non esiste piu' (cancellata a mano?): la dimentico")
        window["maintenance_id"] = None
        window["pending"].clear()
        return False

    def _release_finished(self, now: datetime) -> dict:
        """Il pending senza i servizi tornati su. Non tocca lo stato.

        Il `pop` lo fa `_sync` quando Kuma ha accettato il nuovo elenco: fatto
        qui, un errore transitorio (socket caduto, timeout) perderebbe il
        servizio e il suo monitor resterebbe silenziato per tutto il resto del
        fermo degli altri servizi.
        """
        window = _window(self.state)
        stopped = set(self.state.get("stopped_services") or [])
        pending = dict(window["pending"])
        for name, entry in window["pending"].items():
            if entry.get("released"):
                # Chiusura gia' chiesta e non ancora applicata: si riprova anche
                # se il servizio e' ancora in `stopped_services`.
                pending.pop(name)
                log.info(f"Kuma: {name} marcato da riaprire (chiusura rimandata), riprovo")
                continue
            if name in stopped:
                if entry["resume_at"] is not None:
                    # Tornato giu' dopo uno start riuscito: il timer non ha piu' senso.
                    pending[name] = {**entry, "resume_at": None}
                continue
            if not self._expired(entry, now):
                continue
            pending.pop(name)
            log.info(f"Kuma: {name} non e' piu' fermo dal downscaler, riapro i suoi monitor")
        return pending

    @staticmethod
    def _expired(entry: dict, now: datetime) -> bool:
        """True se il servizio puo' tornare a notificare.

        Senza `resume_at` il servizio non e' piu' fermo: si riapre subito. Una
        scadenza illeggibile o di tipo sbagliato (stato manomesso) vale come
        scaduta, altrimenti quel monitor resterebbe silenziato per sempre.
        """
        raw = entry.get("resume_at")
        if raw is None:
            return True
        try:
            return now >= datetime.fromisoformat(raw)
        except (TypeError, ValueError):
            log.error(f"Kuma: resume_at illeggibile ({raw!r}), riapro i monitor")
            return True
