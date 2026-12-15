"""I guasti di Kuma non devono uccidere il giro ne' lasciare monitor muti."""

import copy
from datetime import timedelta

from uptime_kuma_api import UptimeKumaException
from uptime_kuma_api.exceptions import Timeout as KumaTimeout

from downscaler import monitoring
from downscaler.kuma import KumaWindow

BOOM = "kuma non risponde"


def _azioni(finestra, *, start=True, salvataggi=None):
    """Actions di un giro, con stop/start finti e i salvataggi registrati."""
    salvataggi = [] if salvataggi is None else salvataggi
    return monitoring.Actions(
        save=lambda state: salvataggi.append(sorted(state["kuma"]["pending"])) or True,
        notify=lambda msg, config: None,
        stop=lambda service: True,
        start=lambda service: start,
        snapshot=lambda *a, **k: None,
        report=lambda *a, **k: None,
        sample=lambda *a, **k: (1.0, 1.0),
        kuma=finestra,
    )


def _config(kuma, restart_delay=0):
    config = dict(kuma.config())
    config["recovery"] = {"restart_delay_sec": restart_delay}
    return config


def test_add_maintenance_in_timeout_non_uccide_il_giro(kuma):
    """Un timeout su `addMaintenance` non deve uscire da handle_monitor.

    Con `set -e` nell'entrypoint un'eccezione non gestita ferma il loop del
    container proprio durante l'emergenza: il servizio si ferma senza finestra,
    che e' il male minore.
    """
    fake = kuma.FakeKuma()
    finestra = kuma.finestra(fake, kuma.stato())

    def add_ko(**kwargs):
        raise KumaTimeout(BOOM)

    fake.add_maintenance = add_ko

    finestra.open_for_service(kuma.servizio("example-media", ["example-media"]), kuma.ora)

    assert finestra.state["kuma"]["maintenance_id"] is None
    assert finestra.state["kuma"]["pending"] == {}


def test_release_rifiutato_non_risilenzia_il_giro_dopo(kuma):
    """Se Kuma rifiuta il release, il servizio va riaperto dal giro successivo.

    Il servizio e' ancora in `stopped_services` (start fallito): senza la marca
    `released` la riconciliazione riapplicherebbe il silenzio a ogni giro, e il
    monitor di un servizio giu' resterebbe muto.
    """
    fake = kuma.FakeKuma()
    state = kuma.stato()
    finestra = kuma.finestra(fake, state)
    finestra.open_for_service(kuma.servizio("example-media", ["example-media"]), kuma.ora)
    finestra.open_for_service(kuma.servizio("example-bookmarks", ["example-bookmarks"]), kuma.ora)
    # Entrambi ancora fermi: solo example-media ha fallito lo start.
    state["stopped_services"] = ["example-media", "example-bookmarks"]

    originale = fake.add_monitor_maintenance

    def rifiuta(mid, monitors):
        raise UptimeKumaException(BOOM)

    fake.add_monitor_maintenance = rifiuta
    finestra.release("example-media", "start fallito")

    assert state["kuma"]["pending"]["example-media"]["released"] is True

    fake.add_monitor_maintenance = originale
    finestra.reconcile(kuma.ora)

    assert "example-media" not in state["kuma"]["pending"]
    assert fake.maintenances[1]["monitors"] == [4]


def test_start_fallito_salva_il_release(kuma, monkeypatch):
    """Il release va scritto su disco: il giro dopo rilegge lo stato, non la RAM."""
    monkeypatch.setattr(monitoring.time, "sleep", lambda secondi: None)
    fake = kuma.FakeKuma()
    state = kuma.stato()
    state["stopped_services"] = ["example-media"]
    finestra = kuma.finestra(fake, state)
    finestra.open_for_service(kuma.servizio("example-media", ["example-media"]), kuma.ora)
    salvataggi = []

    monitoring._restart_next_service(
        _config(kuma), [{"name": "example-media", "can_restart": True}], state, _azioni(finestra, start=False, salvataggi=salvataggi), kuma.ora
    )

    assert salvataggi[-1] == []


def test_resume_at_e_start_piu_resume_delay(kuma, monkeypatch):
    """La scadenza e' `start + resume_delay_sec` e il primo giro dopo la riapre."""
    monkeypatch.setattr(monitoring.time, "sleep", lambda secondi: None)
    fake = kuma.FakeKuma()
    state = kuma.stato()
    state["stopped_services"] = ["example-media"]
    finestra = kuma.finestra(fake, state)
    finestra.open_for_service(kuma.servizio("example-media", ["example-media"]), kuma.ora)

    monitoring._restart_next_service(
        _config(kuma), [{"name": "example-media", "can_restart": True}], state, _azioni(finestra), kuma.ora
    )

    atteso = (kuma.ora + timedelta(seconds=kuma.config()["kuma"]["resume_delay_sec"])).isoformat()
    assert state["kuma"]["pending"]["example-media"]["resume_at"] == atteso

    finestra.reconcile(kuma.ora + timedelta(seconds=kuma.config()["kuma"]["resume_delay_sec"] - 1))
    assert "example-media" in state["kuma"]["pending"]

    finestra.reconcile(kuma.ora + timedelta(seconds=kuma.config()["kuma"]["resume_delay_sec"] + 1))
    assert "example-media" not in state["kuma"]["pending"]


def test_resume_at_con_tipo_sbagliato_riapre_senza_crash(kuma):
    """Uno stato manomesso (`resume_at` numerico) vale come scaduto, non un crash."""
    fake = kuma.FakeKuma()
    state = kuma.stato()
    finestra = kuma.finestra(fake, state)
    finestra.open_for_service(kuma.servizio("example-media", ["example-media"]), kuma.ora)
    state["kuma"]["pending"]["example-media"]["resume_at"] = 1733000000
    state["stopped_services"] = []

    finestra.reconcile(kuma.ora)

    assert state["kuma"]["pending"] == {}


def test_pending_null_nello_stato_non_fa_crashare(kuma):
    """`pending: null` scritto a mano non deve far morire il giro."""
    fake = kuma.FakeKuma()
    state = kuma.stato()
    state["kuma"] = {"maintenance_id": 1, "pending": None}
    finestra = kuma.finestra(fake, state)

    finestra.reconcile(kuma.ora)

    assert state["kuma"]["pending"] == {}


def _connect_ko(config):
    """Client che non si connette: il giro deve proseguire senza toccare nulla."""
    raise UptimeKumaException(BOOM)


def test_release_con_kuma_irraggiungibile_resta_marcato(kuma):
    """Se manca la CONNESSIONE, il servizio va comunque marcato da riaprire.

    Marchiare solo quando la chiamata viene rifiutata lasciava il monitor muto
    su un servizio giu' finche' la recovery non ritentava lo start.
    """
    fake = kuma.FakeKuma()
    state = kuma.stato()
    finestra = kuma.finestra(fake, state)
    finestra.open_for_service(kuma.servizio("example-media", ["example-media"]), kuma.ora)
    state["stopped_services"] = ["example-media"]

    rotta = KumaWindow(kuma.config(), state, connect=_connect_ko)
    rotta.release("example-media", "start fallito")

    assert state["kuma"]["pending"]["example-media"]["released"] is True

    # Kuma torna raggiungibile: il giro dopo riapre i monitor e chiude la finestra
    finestra.reconcile(kuma.ora)

    assert state["kuma"]["pending"] == {}
    assert 1 not in fake.maintenances


def test_kuma_irraggiungibile_non_perde_la_finestra_tracciata(kuma):
    """Con Kuma giu' lo stato non si tocca: la finestra resta nostra e tracciata."""
    fake = kuma.FakeKuma()
    state = kuma.stato()
    finestra = kuma.finestra(fake, state)
    finestra.open_for_service(kuma.servizio("example-media", ["example-media"]), kuma.ora)
    aperta = copy.deepcopy(state["kuma"])

    rotta = KumaWindow(kuma.config(), state, connect=_connect_ko)
    rotta.reconcile(kuma.ora)
    rotta.release_all()

    assert state["kuma"] == aperta


def test_apertura_rifiutata_resta_in_pending_e_si_riprova(kuma):
    """Se `add_monitor_maintenance` fallisce all'apertura, l'intento resta.

    Non registrarlo lasciava il monitor attivo su uno stop pianificato e la
    finestra veniva cancellata vuota al giro dopo.
    """
    fake = kuma.FakeKuma()
    state = kuma.stato()
    state["stopped_services"] = ["example-media"]
    finestra = kuma.finestra(fake, state)

    originale = fake.add_monitor_maintenance

    def rifiuta(mid, monitors):
        fake.add_monitor_maintenance = originale
        raise UptimeKumaException(BOOM)

    fake.add_monitor_maintenance = rifiuta
    finestra.open_for_service(kuma.servizio("example-media", ["example-media"]), kuma.ora)

    assert "example-media" in state["kuma"]["pending"]

    finestra.reconcile(kuma.ora)

    assert fake.maintenances[1]["monitors"] == [1]


def test_stop_annullato_se_lo_stato_non_si_scrive(kuma):
    """Senza stato scritto il servizio non si ferma: la finestra resterebbe orfana."""
    fake = kuma.FakeKuma()
    state = kuma.stato()
    finestra = kuma.finestra(fake, state)
    fermati = []
    azioni = monitoring.Actions(
        save=lambda s: False,
        notify=lambda m, c: None,
        stop=lambda s: fermati.append(s["name"]) or True,
        start=lambda s: True,
        snapshot=lambda *a, **k: None,
        report=lambda *a, **k: None,
        sample=lambda *a, **k: (1.0, 1.0),
        kuma=finestra,
    )

    esito = monitoring._stop_one({}, state, kuma.servizio("example-media", ["example-media"]), kuma.ora, azioni)

    assert esito is False
    assert fermati == []
    assert state["kuma"]["pending"] == {}


def test_resume_delay_vuoto_non_uccide_il_giro(kuma, monkeypatch):
    """`resume_delay_sec:` vuoto nel config non deve far crashare dopo lo start."""
    monkeypatch.setattr(monitoring.time, "sleep", lambda secondi: None)
    fake = kuma.FakeKuma()
    state = kuma.stato()
    state["stopped_services"] = ["example-media"]
    config = dict(kuma.config())
    config["recovery"] = {"restart_delay_sec": 0}
    config["kuma"] = {**config["kuma"], "resume_delay_sec": None}
    finestra = KumaWindow(config, state, connect=lambda cfg: fake)
    finestra.open_for_service(kuma.servizio("example-media", ["example-media"]), kuma.ora)

    monitoring._restart_next_service(
        config, [{"name": "example-media", "can_restart": True}], state, _azioni(finestra), kuma.ora
    )

    atteso = (kuma.ora + timedelta(seconds=60)).isoformat()
    assert state["kuma"]["pending"]["example-media"]["resume_at"] == atteso
