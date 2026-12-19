"""Test del monitoraggio: get_glances_metrics, update_window, health_check, fmt_metric."""

from collections import deque


def test_update_window_campiona_e_limita_la_finestra(module):
    window = deque()
    assert module.update_window(window, 10.0, 120, 30) == 10.0
    assert module.update_window(window, 20.0, 120, 30) == 15.0
    assert module.update_window(window, 30.0, 120, 30) == 20.0
    # il quarto campione riempie la finestra (max 120/30 = 4)
    assert module.update_window(window, 40.0, 120, 30) == 25.0
    assert len(window) == 4
    # il quinto spiazza il piu' vecchio: resta [20, 30, 40, 50]
    assert module.update_window(window, 50.0, 120, 30) == 35.0
    assert list(window) == [20.0, 30.0, 40.0, 50.0]


def test_update_window_vuota_non_divide_per_zero(module):
    assert module.update_window(deque(), 5.0, 120, 30) == 5.0


def test_update_window_finestra_piu_piccola_del_campione(module):
    window = deque()
    assert module.update_window(window, 10.0, 30, 30) == 10.0
    assert module.update_window(window, 20.0, 30, 30) == 20.0
    assert list(window) == [20.0]


def test_fmt_metric_formatta_e_gestisce_il_mancante(module):
    """0.0 e' un valore valido: non deve diventare 'N/A'."""
    assert module.fmt_metric(20.1) == "20.1"
    assert module.fmt_metric(0.0) == "0.0"
    assert module.fmt_metric(None) == "N/A"


def test_get_glances_metrics_simulazione(module):
    config = {"glances": {"url": "http://x"}}

    assert module.get_glances_metrics(config, sim_iowait=10, sim_load=2) == (10.0, 2.0)


def test_get_glances_metrics_api_v5(module, monkeypatch, http_response):
    """Glances recente espone /api/5/: va usata per prima."""
    risposte = {"/api/5/cpu": {"iowait": 22.0}, "/api/5/load": {"min1": 6.8}}

    def fake_get(url, timeout):
        return http_response(risposte.get(url.replace("http://x", ""), {}))

    monkeypatch.setattr(module.requests, "get", fake_get)

    config = {"glances": {"url": "http://x"}}
    assert module.get_glances_metrics(config) == (22.0, 6.8)


def test_get_glances_metrics_api_v4(module, monkeypatch, http_response):
    risposte = {"/api/4/cpu": {"iowait": 12.5}, "/api/4/load": {"min1": 3.5}}

    def fake_get(url, timeout):
        return http_response(risposte.get(url.replace("http://x", ""), {}))

    monkeypatch.setattr(module.requests, "get", fake_get)

    config = {"glances": {"url": "http://x"}}
    assert module.get_glances_metrics(config) == (12.5, 3.5)


def test_get_glances_metrics_api_v4_su_v5_404_non_logga_warning(module, monkeypatch, http_response, caplog):
    """Glances 4 risponde 404 su /api/5: il fallback su /api/4 non deve loggare warning."""
    import requests

    risposte = {"/api/4/cpu": {"iowait": 12.5}, "/api/4/load": {"min1": 3.5}}

    def fake_get(url, timeout):
        path = url.replace("http://x", "")
        if path.startswith("/api/5/"):
            resp = requests.Response()
            resp.status_code = 404
            resp.url = url
            raise requests.HTTPError(response=resp)
        return http_response(risposte[path])

    monkeypatch.setattr(module.requests, "get", fake_get)
    config = {"glances": {"url": "http://x"}}
    with caplog.at_level("WARNING", logger="emergency-stop"):
        assert module.get_glances_metrics(config) == (12.5, 3.5)
    assert "Glances risponde 404" not in caplog.text


def test_get_glances_metrics_fallback_api_v3(module, monkeypatch, http_response):
    """Se la v4 non espone il campo, il modulo prova la v3."""
    risposte = {
        "/api/5/cpu": {},
        "/api/4/cpu": {},
        "/api/3/cpu": {"iowait": 7.0},
        "/api/5/load": {},
        "/api/4/load": {"min1": 2.0},
        "/api/3/load": {"min1": 9.0},
    }

    def fake_get(url, timeout):
        return http_response(risposte.get(url.replace("http://x", ""), {}))

    monkeypatch.setattr(module.requests, "get", fake_get)

    config = {"glances": {"url": "http://x"}}
    assert module.get_glances_metrics(config) == (7.0, 2.0)


def test_get_glances_metrics_nessuna_metrica_leggibile(module, monkeypatch):
    monkeypatch.setattr(module, "_glances_get", lambda url, path: None)

    config = {"glances": {"url": "http://x"}}
    assert module.get_glances_metrics(config) == (None, None)


def test_get_glances_metrics_errore_rete_ritorna_none(module, monkeypatch):
    def fake_get(url, timeout):
        raise ConnectionError

    monkeypatch.setattr(module.requests, "get", fake_get)

    config = {"glances": {"url": "http://x"}}
    assert module.get_glances_metrics(config) == (None, None)


def test_health_check_riavvia_solo_chi_puo_ripartire(module, monkeypatch):
    chiamate = []
    monkeypatch.setattr(module, "start_service", lambda s: chiamate.append(s["name"]) or True)
    # running_containers e' il nome iniettato come running_check dal wrapper.
    monkeypatch.setattr(module, "running_containers", lambda names: [])
    servizi = [
        {"name": "a", "one_shot": False, "can_restart": True, "service_names": ["a-app-1"]},
        {"name": "b", "one_shot": False, "can_restart": False, "service_names": ["b-app-1"]},
        {"name": "c", "one_shot": True, "can_restart": True, "service_names": ["c-app-1"]},
    ]

    module.health_check(servizi, {"stopped_services": []})

    assert chiamate == ["a"]


def test_health_check_salta_servizi_fermi_dal_sistema(module, monkeypatch):
    chiamate = []
    monkeypatch.setattr(module, "start_service", lambda s: chiamate.append(s["name"]) or True)
    monkeypatch.setattr(module, "running_containers", lambda names: [])
    servizi = [{"name": "a", "one_shot": False, "can_restart": True, "service_names": ["a-app-1"]}]

    module.health_check(servizi, {"stopped_services": ["a"]})

    assert chiamate == []


def test_health_check_non_riavvia_servizi_gia_attivi(module, monkeypatch):
    chiamate = []
    monkeypatch.setattr(module, "start_service", lambda s: chiamate.append(s["name"]) or True)
    monkeypatch.setattr(module, "running_containers", lambda names: ["a-app-1"])
    servizi = [{"name": "a", "one_shot": False, "can_restart": True, "service_names": ["a-app-1"]}]

    module.health_check(servizi, {"stopped_services": []})

    assert chiamate == []


def test_health_check_una_sola_docker_ps_per_giro(module, monkeypatch):
    """Un solo `docker ps` per tutti i candidati, non uno per servizio."""
    chiamate_nomi = []
    riavviati = []

    def running_check(names):
        chiamate_nomi.append(list(names))
        return [name for name in names if name == "a-app-1"]

    monkeypatch.setattr(module, "running_containers", running_check)
    monkeypatch.setattr(module, "start_service", lambda s: riavviati.append(s["name"]) or True)
    servizi = [
        {"name": "a", "one_shot": False, "can_restart": True, "service_names": ["a-app-1"]},
        {"name": "b", "one_shot": False, "can_restart": True, "service_names": ["b-app-1"]},
        {"name": "c", "one_shot": False, "can_restart": True, "service_names": ["c-app-1", "c-db-1"]},
    ]

    module.health_check(servizi, {"stopped_services": []})

    assert chiamate_nomi == [["a-app-1", "b-app-1", "c-app-1", "c-db-1"]]
    assert riavviati == ["b", "c"]


def test_finestra_pre_incidente_si_cattura_una_volta_sola(module):
    """La finestra pre-incidente si cattura dopo il PRIMO stop, non a ogni giro."""
    snapshot = []
    actions = module.monitoring.Actions(
        save=lambda state: None,
        notify=lambda msg, config: None,
        stop=lambda service: True,
        start=lambda service: True,
        snapshot=lambda config, services, state, now, phase: snapshot.append(phase),
        report=lambda *a, **k: None,
        sample=lambda *a, **k: (1.0, 1.0),
    )
    state = {"incident_start": "2026-11-30T22:00:00", "pre_captured": False}
    now = module.datetime(2026, 11, 30, 22, 5, 0)

    module.monitoring._capture_pre_incident({}, [], state, now, actions)
    module.monitoring._capture_pre_incident({}, [], state, now, actions)

    assert snapshot == ["pre"]
    assert state["pre_captured"] is True


def test_update_window_finestra_piu_corta_del_campione_non_azzera_la_media(module):
    """window_sec < sample_interval_sec non deve dare 0.0 (= "tutto ok").

    Con il rapporto a 0 la finestra si svuotava e la media tornava 0.0 per
    qualunque valore: in monitor non si sarebbe piu' fermato niente, in
    recovery tutte le condizioni di riavvio sarebbero passate.
    """
    window = deque()

    assert module.update_window(window, 95.0, 20, 30) == 95.0
    assert len(window) == 1


class KumaTimer:
    """Registra la scadenza chiesta dai riavvii, senza parlare con Kuma."""

    def __init__(self):
        self.riprese = []

    def schedule_resume(self, nome, quando):
        self.riprese.append((nome, quando))


def test_il_timer_kuma_parte_dall_istante_dello_start(module, monkeypatch):
    """La scadenza si calcola dallo start, non da quando il giro si sveglia.

    Cosi' vale la regola scritta in config/docs (`start + resume_delay_sec`) e
    un riavvio del processo durante l'attesa non allunga il silenzio.
    """
    monkeypatch.setattr(module.time, "sleep", lambda secondi: None)
    timer = KumaTimer()
    actions = module.monitoring.Actions(
        save=lambda state: True,
        notify=lambda msg, config: None,
        stop=lambda service: True,
        start=lambda service: True,
        snapshot=lambda *a, **k: None,
        report=lambda *a, **k: None,
        sample=lambda *a, **k: (1.0, 1.0),
        kuma=timer,
    )
    now = module.datetime(2026, 11, 30, 22, 0, 0)
    state = {"stopped_services": ["example-media"]}

    module.monitoring._restart_next_service(
        {"recovery": {"restart_delay_sec": 300}},
        [{"name": "example-media", "can_restart": True}],
        state,
        actions,
        now,
    )

    assert timer.riprese == [("example-media", now)]
    assert state["stopped_services"] == []
