"""Metriche (Glances), health check e macchina a stati monitor/recovery.

Questo modulo non importa ne `emergency-stop.py` ne i test: i nomi che i test
patchano (running_containers, get_glances_metrics, send_telegram,
save_state...) arrivano qui come callables iniettate da emergency-stop.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

import requests

from downscaler import config as config_mod
from downscaler import docker_ops, services, state as state_mod

if TYPE_CHECKING:
    from downscaler.kuma import KumaWindow

log = config_mod.log


@dataclass(frozen=True)
class Actions:
    """Effetti collaterali del ciclo, iniettati da emergency-stop."""

    # `False` = scrittura fallita (None/True = ok): serve a _stop_one per non
    # fermare un servizio che poi nessuno saprebbe di aver fermato.
    save: Callable[[dict], bool | None]
    notify: Callable[[str, dict], None]
    stop: Callable[[dict], bool]
    start: Callable[[dict], bool]
    snapshot: Callable[..., object]
    report: Callable[..., None]
    sample: Callable[..., tuple]
    # Finestra di manutenzione Uptime Kuma del giro. None = integrazione spenta
    # (o disattivata in config): il ciclo funziona identico senza.
    kuma: KumaWindow | None = None


def _glances_get(base_url: str, path: str) -> dict | None:
    """GET /api/<ver>/<path> su Glances. Ritorna il dict, o None se non raggiungibile."""
    url = f"{base_url.rstrip('/')}{path}"
    try:
        resp = requests.get(url, timeout=5)
        resp.raise_for_status()
        return resp.json()
    except requests.HTTPError as e:
        status = e.response.status_code if e.response is not None else None
        if status == 404:
            # Sonda di versione API (es. /api/5 su Glances 4): il fallback
            # successivo e' il percorso atteso, non un warning.
            log.debug(f"Glances risponde 404 su {path} (provo la versione API precedente)")
        else:
            log.warning(f"Glances risponde {status} su {path}")
    except config_mod.NETWORK_ERRORS as e:
        log.warning(f"Glances non raggiungibile su {path}: {e}")
    return None


def _read_glances_field(base_url: str, api_path: str, field: str) -> float | None:
    """Legge un campo numerico dalla API Glances, dalla versione piu' recente alla piu' vecchia."""
    for api_version in ("5", "4", "3"):
        data = _glances_get(base_url, f"/api/{api_version}{api_path}")
        if data is None:
            continue
        if field not in data:
            log.error(f"Glances /api/{api_version}{api_path} non contiene il campo {field!r}")
            continue
        return float(data[field])
    return None


def get_glances_metrics(
    config: dict, sim_iowait: float | None = None, sim_load: float | None = None
) -> tuple[float | None, float | None]:
    """Legge iowait e load da Glances API. Ritorna (iowait, load), None se non leggibile.

    L'API Glances puo' essere /api/5/ (v5), /api/4/ (v4); la /api/3/ risponde 404:
    si prova dalla versione piu' recente alla piu' vecchia.
    I campi non stanno in `system`:
      - iowait -> /api/<ver>/cpu  (campo "iowait")
      - load   -> /api/<ver>/load (campo "min1")

    Se sim_iowait/sim_load sono forniti, li usa invece di Glances (simulazione).
    """
    base_url = config["glances"]["url"]
    iowait_val = float(sim_iowait) if sim_iowait is not None else _read_glances_field(base_url, "/cpu", "iowait")
    load_val = float(sim_load) if sim_load is not None else _read_glances_field(base_url, "/load", "min1")
    if iowait_val is not None:
        log.info(f"iowait={iowait_val:.1f}")
    if load_val is not None:
        log.info(f"load={load_val:.1f}")
    if iowait_val is None and load_val is None:
        log.error("Impossibile leggere nessuna metrica da Glances")
        return None, None
    return iowait_val, load_val


def update_window(window: deque, value: float, window_sec: int, sample_interval: int) -> float:
    """Aggiungi campione e calcola media mobile (finestra di window_sec secondi)."""
    window.append(value)
    # Almeno un campione: con window_sec < sample_interval_sec il rapporto e' 0,
    # la finestra si svuoterebbe e la media diventerebbe 0.0, cioe' "tutto ok"
    # (non si fermerebbe piu' niente, e in recovery si riaccenderebbe tutto).
    max_samples = max(1, window_sec // sample_interval)
    while len(window) > max_samples:
        window.popleft()
    return sum(window) / len(window) if window else 0.0


def fmt_metric(value: float | None) -> str:
    """Formatta una metrica per i log: 'N/A' se mancante.

    Non si puo' mettere la condizione dentro il format specifier di una
    f-string (`{v:.1f if v else 'N/A'}` solleva ValueError), e `if v` avrebbe
    trattato 0.0 come valore mancante.
    """
    return f"{value:.1f}" if value is not None else "N/A"


def health_check(
    services_list: list[dict],
    state: dict,
    running_check: Callable[[list[str]], list[str]] | None = None,
    start_fn: Callable[[dict], bool] | None = None,
) -> None:
    """Riavvia servizi down che non sono stati spenti dal sistema.

    Salta gli one-shot (batch da cron, non hanno un container residente)
    e quelli con can_restart: false.

    `running_check` si chiama UNA volta per tutto il giro con i nomi di tutti
    i candidati: una `docker ps` per servizio era il grosso del consumo CPU
    del container (~35 processi docker CLI a ogni giro da 60s).
    """
    check = running_check or docker_ops.running_containers
    start = start_fn or docker_ops.start_service
    candidati = services.restartable_services(services_list, state)
    if not candidati:
        return
    active = set(check([name for service in candidati for name in service["service_names"]]))
    for service in candidati:
        if not active.intersection(service["service_names"]):
            log.info(f"Health check: {service['name']} e' down, lo riavvio")
            start(service)


def sample_metrics(
    config: dict,
    state: dict,
    sim_iowait: float | None = None,
    sim_load: float | None = None,
) -> tuple[float | None, float | None, float | None, float | None] | None:
    """Legge le metriche e aggiorna le finestre dello stato.

    Ritorna (iowait, load, media_iowait, media_load), oppure None se Glances
    non e' leggibile: il chiamante non deve decidere nulla in quel caso.
    """
    monitor = config["monitor"]
    window_iowait = deque(state.get("metric_window", state_mod.STATE_DEFAULTS["metric_window"]))
    window_load = deque(state.get("metric_window_load", state_mod.STATE_DEFAULTS["metric_window_load"]))
    iowait_val, load_val = get_glances_metrics(config, sim_iowait, sim_load)
    if iowait_val is None and load_val is None:
        return None
    avg_iowait = (
        update_window(window_iowait, iowait_val, monitor["window_sec"], monitor["sample_interval_sec"])
        if iowait_val is not None
        else None
    )
    avg_load = (
        update_window(window_load, load_val, monitor["window_sec"], monitor["sample_interval_sec"])
        if load_val is not None
        else None
    )
    state["metric_window"] = list(window_iowait)
    state["metric_window_load"] = list(window_load)
    return iowait_val, load_val, avg_iowait, avg_load


def _above_stop(
    avg_iowait: float | None, avg_load: float | None, iowait_threshold: float, load_threshold: float
) -> bool:
    """True se UNA delle due metriche e' sopra (o uguale) la soglia di stop."""
    return (avg_iowait is not None and avg_iowait >= iowait_threshold) or (
        avg_load is not None and avg_load >= load_threshold
    )


def _below_stop(
    avg_iowait: float | None, avg_load: float | None, iowait_threshold: float, load_threshold: float
) -> bool:
    """True se ENTRAMBE le metriche sono sotto la soglia di stop."""
    return (avg_iowait is None or avg_iowait < iowait_threshold) and (
        avg_load is None or avg_load < load_threshold
    )


def _windowed_average(state: dict, key: str, value: float | None, monitor: dict) -> float | None:
    """Aggiorna la finestra `key` dello stato e ritorna la nuova media."""
    if value is None:
        return None
    window = deque(state.get(key, []))
    average = update_window(window, value, monitor["window_sec"], monitor["sample_interval_sec"])
    state[key] = list(window)
    return average


def handle_recovery(
    config: dict,
    services_list: list[dict],
    state: dict,
    avg_iowait: float | None,
    avg_load: float | None,
    now: datetime,
    actions: Actions,
) -> None:
    """Un passo della modalita' recovery: riavvia un servizio alla volta."""
    monitor = config["monitor"]
    # La soglia si controlla PRIMA dell'attesa di calma: un picco durante i 5
    # minuti deve riportare in monitor mode subito, altrimenti il downscaler
    # ignora l'emergenza per tutto il resto dell'attesa.
    if _above_stop(avg_iowait, avg_load, monitor["stop_threshold"], monitor["load_stop_threshold"]):
        log.warning(
            f"Recovery: ancora sopra soglia (iowait_media={fmt_metric(avg_iowait)}, "
            f"load_media={fmt_metric(avg_load)}), torno in monitor mode"
        )
        state["mode"] = "monitor"
        actions.save(state)
        return
    elapsed = (now - datetime.fromisoformat(state["recovery_started_at"])).total_seconds()
    if elapsed < config["recovery"]["calm_duration_sec"]:
        remaining = config["recovery"]["calm_duration_sec"] - elapsed
        log.info(f"Recovery: ancora {remaining / 60:.0f} min prima del prossimo riavvio")
        return
    iowait_ok = avg_iowait is None or avg_iowait < monitor["restart_threshold"]
    load_ok = avg_load is None or avg_load < monitor["load_restart_threshold"]
    if not (iowait_ok and load_ok):
        log.info(
            f"Recovery: ancora sopra soglia (iowait_media={fmt_metric(avg_iowait)}, "
            f"load_media={fmt_metric(avg_load)}), attendo"
        )
        return
    if state["stopped_services"]:
        _restart_next_service(config, services_list, state, actions, now)
    else:
        _close_incident(config, services_list, state, now, actions)


def _restart_next_service(
    config: dict, services_list: list[dict], state: dict, actions: Actions, now: datetime
) -> None:
    """Riavvia il prossimo servizio fermato, rispettando can_restart."""
    service_name = state["stopped_services"][-1]
    service = next((s for s in services_list if s["name"] == service_name), None)
    if service is None:
        log.error(f"Recovery: servizio {service_name} non piu' in config, lo scarto")
        state["stopped_services"].pop()
        actions.save(state)
        return
    if not service["can_restart"]:
        log.info(f"Recovery: {service_name} ha can_restart=false, lo salto")
        state["stopped_services"].pop()
        actions.save(state)
        return
    restart_delay = config["recovery"]["restart_delay_sec"]
    log.info(f"Recovery: riavvio {service_name}")
    actions.notify(f"INIZIO RECOVERY\n+ {service_name}", config)
    if actions.start(service):
        state["stopped_services"].pop()
        if actions.kuma is not None:
            # Il timer sta nello stato, non in uno sleep: la scadenza e'
            # `start + resume_delay_sec` e la riapertura la fa il primo giro che
            # la trova passata (qui sotto il giro dorme `restart_delay`, quindi
            # il primo reconcile utile cade comunque dopo).
            actions.kuma.schedule_resume(service_name, now)
        actions.save(state)
        time.sleep(restart_delay)
        return
    log.error(f"Riavvio {service_name} fallito, riprovo dopo {restart_delay}s")
    if actions.kuma is not None:
        # Start fallito: il servizio e' giu' davvero, l'alert deve poter partire
        # subito, senza aspettare il delay.
        actions.kuma.release(service_name, "start fallito")
        # Il release cambia il pending in memoria: senza salvataggio il giro
        # successivo ricarica dal disco l'elenco vecchio e RISILENZIA il monitor
        # di un servizio che e' giu'.
        actions.save(state)
    time.sleep(restart_delay)


def _close_incident(config: dict, services_list: list[dict], state: dict, now: datetime, actions: Actions) -> None:
    """Chiude l'incidente: snapshot finale, report e ritorno al monitor."""
    if actions.kuma is not None:
        # Prima di tutto: se un servizio e' ancora silenziato e l'incidente
        # finisce, i suoi monitor devono tornare a notificare. Se Kuma non
        # risponde la finestra resta tracciata e la riconciliazione riprova.
        actions.kuma.release_all()
    incident_start = datetime.fromisoformat(state["incident_start"])
    # Al cambio d'ora la differenza tra due orari locali puo' venire negativa o
    # sbagliata di un'ora: una durata negativa nel report non ha senso.
    duration_min = max(0.0, (now - incident_start).total_seconds() / 60)
    num_services = len(state["incident_services"])
    snapshot_dir = actions.snapshot(config, services_list, state, now, "end")
    if snapshot_dir:
        actions.report(snapshot_dir, state, config)
    actions.notify(
        f"FINE INCIDENTE\ndurata: {duration_min:.0f} minuti\nservizi fermati: {num_services}",
        config,
    )
    state["mode"] = "monitor"
    state["stopped_services"] = []
    state["recovery_started_at"] = None
    state["incident_start"] = None
    state["incident_services"] = []
    state["incident_dir"] = None
    state["log_capture"] = {}
    state["log_capture_failed"] = []
    state["pre_captured"] = False
    # Senza questo azzeramento un solo stop fallito escluderebbe il servizio da
    # _stop_candidates per tutti gli incidenti successivi.
    state["failed_stops"] = []
    actions.save(state)
    log.info("Recovery completato, tornato in monitor mode")


def handle_monitor(
    config: dict,
    services_list: list[dict],
    state: dict,
    avg_iowait: float | None,
    avg_load: float | None,
    now: datetime,
    actions: Actions,
) -> None:
    """Un passo della modalita' monitor: allarma e ferma i servizi candidati."""
    monitor = config["monitor"]
    if _above_stop(avg_iowait, avg_load, monitor["stop_threshold"], monitor["load_stop_threshold"]):
        log.warning(
            f"ALLARME: iowait_media={fmt_metric(avg_iowait)} (soglia {monitor['stop_threshold']}), "
            f"load_media={fmt_metric(avg_load)} (soglia {monitor['load_stop_threshold']})"
        )
        _start_incident(config, services_list, state, now, actions)
        _stop_candidates_services(config, services_list, state, avg_iowait, avg_load, now, actions)
    elif state["stopped_services"]:
        log.info("Metriche tornate sotto soglia, entro in recovery mode")
        state["mode"] = "recovery"
        state["recovery_started_at"] = now.isoformat()
        actions.save(state)
    elif state["incident_start"]:
        # Incidente aperto ma NESSUN servizio fermato (tutti gli stop falliti o
        # nessun candidato): _close_incident non verrebbe mai chiamato e
        # incident_start resterebbe valorizzato per sempre, con la cattura dei
        # log che continua a ogni giro. Qui si chiude.
        log.info("Metriche sotto soglia senza servizi fermati: chiudo l'incidente")
        _close_incident(config, services_list, state, now, actions)


def _start_incident(config: dict, services_list: list[dict], state: dict, now: datetime, actions: Actions) -> None:
    """Segna l'inizio dell'incidente: snapshot iniziale e notifica."""
    if state["incident_start"]:
        return
    state["incident_start"] = now.isoformat()
    state["incident_services"] = []
    state["incident_dir"] = None
    state["log_capture"] = {}
    state["log_capture_failed"] = []
    state["pre_captured"] = False
    actions.notify("ALLARME: inizio downscale", config)
    actions.snapshot(config, services_list, state, now, "start")
    # Salva subito: lo snapshot segna l'inizio della cattura dei log. Se nessun
    # candidato viene fermato (e quindi nessun _stop_one salva), senza questo
    # salvataggio il giro successivo ripartirebbe da zero e aprirebbe una
    # seconda cartella d'incidente.
    actions.save(state)


def _stop_candidates_services(
    config: dict,
    services_list: list[dict],
    state: dict,
    avg_iowait: float | None,
    avg_load: float | None,
    now: datetime,
    actions: Actions,
) -> None:
    """Ferma i servizi candidati: due in un colpo sopra la soglia critica."""
    candidates = _stop_candidates(services_list, state)
    if not candidates:
        log.warning("Tutti i servizi candidati sono gia' spenti o falliti, niente da fare")
        return
    targets = candidates[: _super_stop_count(avg_iowait, avg_load, config["monitor"])]
    if len(targets) > 1:
        log.warning(f"SUPER-STOP: fermo {len(targets)} servizi in un colpo ({', '.join(s['name'] for s in targets)})")
    results = [_stop_one(config, state, service, now, actions) for service in targets]
    # La finestra pre-incidente si cattura DOPO il tentativo di stop: in
    # emergenza il primo stop non deve aspettare il dump dei log di tutti i
    # container. I log restano perche' si usa `compose stop` (non `down`).
    _capture_pre_incident(config, services_list, state, now, actions)
    if any(results):
        _evaluate_after_stop(config, state, avg_iowait, avg_load, now, actions)


def _capture_pre_incident(
    config: dict, services_list: list[dict], state: dict, now: datetime, actions: Actions
) -> None:
    """Cattura la finestra precedente all'incidente, una volta sola."""
    if state.get("pre_captured"):
        return
    actions.snapshot(config, services_list, state, now, "pre")
    state["pre_captured"] = True
    actions.save(state)


def _super_stop_count(avg_iowait: float | None, avg_load: float | None, monitor: dict) -> int:
    """Quanti servizi fermare in un colpo: 2 sopra la soglia critica, 1 altrimenti."""
    super_load = avg_load is not None and avg_load > monitor["load_super_threshold"]
    super_iowait = avg_iowait is not None and avg_iowait > monitor["iowait_super_threshold"]
    return 2 if (super_load or super_iowait) else 1


def _stop_one(config: dict, state: dict, service: dict, now: datetime, actions: Actions) -> bool:
    """Ferma un servizio. Ritorna True se il down e' andato a buon fine.

    La finestra Kuma si apre PRIMA dello stop: aperta dopo, il monitor puo'
    accorgersi del down nel mezzo e notificare un guasto che stiamo gestendo di
    proposito. Se lo stop fallisce si richiude subito, perche' il servizio e'
    ancora su e deve poter notificare come sempre.
    """
    log.info(f"Tentativo stop: {service['name']}")
    if actions.kuma is not None:
        actions.kuma.open_for_service(service, now)
        # `maintenance_id` deve stare su disco PRIMA dello stop: se il processo
        # muore in quel tratto la finestra resterebbe aperta in Kuma senza che
        # nessuno lo sappia. Se non si riesce a scrivere lo stato (disco pieno)
        # lo stop si ANNULLA: un servizio fermo che nessuno ricorda e' peggio di
        # uno in piu' acceso.
        if actions.save(state) is False:
            log.error(f"Stato non salvato: annullo lo stop di {service['name']} (finestra Kuma orfana)")
            actions.kuma.release(service["name"], "stato non salvato")
            return False
    if not actions.stop(service):
        log.error(f"Stop {service['name']} fallito, il prossimo giro provaro' il successivo")
        if actions.kuma is not None:
            actions.kuma.release(service["name"], "stop fallito")
        state.setdefault("failed_stops", []).append(service["name"])
        state["failed_stops"] = state["failed_stops"][-20:]
        actions.save(state)
        return False
    state["stopped_services"].append(service["name"])
    # FIX: il recovery toglie il nome da stopped_services ma non da
    # incident_services. Senza questo guard un servizio fermato, riacceso e
    # rifermato veniva elencato N volte (report con 234 nomi, 25/10/26).
    if service["name"] not in state["incident_services"]:
        state["incident_services"].append(service["name"])
    state["last_alarm_time"] = now.isoformat()
    state["failed_stops"] = [n for n in state.get("failed_stops", []) if n != service["name"]]
    actions.save(state)
    actions.notify(f"- {service['name']}", config)
    return True


def _stop_candidates(services_list: list[dict], state: dict) -> list[dict]:
    """Servizi fermabili non ancora spenti (o falliti) in questo incidente."""
    stopped = set(state.get("stopped_services", []))
    failed = set(state.get("failed_stops", []))
    return [
        service
        for service in services_list
        if service["can_stop"]
        and not service["one_shot"]
        and service["name"] not in stopped
        and service["name"] not in failed
    ]


def _evaluate_after_stop(
    config: dict,
    state: dict,
    avg_iowait: float | None,
    avg_load: float | None,
    now: datetime,
    actions: Actions,
) -> None:
    """Dopo un down: ricampiona le metriche e decide se entrare in recovery."""
    monitor = config["monitor"]
    if config_mod.DRY_RUN:
        log.info("[dry-run] nessun campionamento post-stop")
        new_avg_iowait, new_avg_load = avg_iowait, avg_load
    else:
        time.sleep(30)
        new_iowait, new_load = actions.sample(config)
        if new_iowait is None and new_load is None:
            log.error("Post-stop: metriche non leggibili, valuto al prossimo giro")
            return
        new_avg_iowait = _windowed_average(state, "metric_window", new_iowait, monitor)
        new_avg_load = _windowed_average(state, "metric_window_load", new_load, monitor)
        actions.save(state)
        log.info(f"Post-stop: iowait_media={fmt_metric(new_avg_iowait)}, load_media={fmt_metric(new_avg_load)}")
    if _below_stop(new_avg_iowait, new_avg_load, monitor["stop_threshold"], monitor["load_stop_threshold"]):
        log.info("Migliorato! Entro in recovery mode")
        state["mode"] = "recovery"
        state["recovery_started_at"] = now.isoformat()
        actions.save(state)
    else:
        log.warning("Non migliora, prossimo giro provaro' un altro servizio")
