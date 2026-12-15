"""Test della finestra di manutenzione Uptime Kuma, con un client finto.

Nessun socket.io vero: `KumaWindow(config, state, connect=...)` accetta un
client iniettato. Il client finto (fixture `kuma`, in `conftest.py`) registra
ogni chiamata, cosi' si verifica anche l'ORDINE (manutenzione prima dello stop)
e cosa il downscaler NON fa (mai `pause_monitor` / `resume_monitor`).
"""

from datetime import datetime, timedelta

import pytest
from uptime_kuma_api import UptimeKumaException

from downscaler import monitoring
from downscaler.kuma import KumaWindow

CONNESSIONE_KO = "unable to connect"
BOOM = "boom"


def nomi_eventi(fake):
    return [evento[0] for evento in fake.eventi]


# -- apertura prima dello stop ---------------------------------------------
def test_manutenzione_aperta_prima_dello_stop(kuma):
    """Il monitor deve essere gia' silenziato quando il container si ferma.

    Aperta dopo, il check di Kuma puo' cadere nel mezzo e notificare un guasto
    che il downscaler sta gestendo di proposito.
    """
    fake = kuma.FakeKuma()
    state = kuma.stato()
    finestra = kuma.finestra(fake, state)

    def stop_con_evento(service):
        fake.eventi.append(("stop", service["name"]))
        return True

    monitoring._stop_one(
        {}, state, kuma.servizio("example-media", ["example-media"]), kuma.ora, kuma.azioni(finestra, stop=stop_con_evento)
    )

    eventi = nomi_eventi(fake)
    assert "stop" in eventi
    assert eventi.index("add_monitor_maintenance") < eventi.index("stop")
    assert state["kuma"]["maintenance_id"] == 1
    assert state["kuma"]["pending"]["example-media"]["monitor_ids"] == [1]


def test_la_finestra_contiene_solo_i_monitor_mappati(kuma):
    """`example-cloud` non e' nel file di servizio: non deve mai finire nella finestra."""
    fake = kuma.FakeKuma()
    finestra = kuma.finestra(fake, kuma.stato())

    finestra.open_for_service(kuma.servizio("example-media", ["example-media"]), kuma.ora)

    assert fake.maintenances[1]["monitors"] == [1]


# -- stop fallito ----------------------------------------------------------
def test_stop_fallito_chiude_subito_la_manutenzione(kuma):
    """Servizio ancora su: la finestra va chiusa subito, l'alert deve poter partire."""
    fake = kuma.FakeKuma()
    state = kuma.stato()
    finestra = kuma.finestra(fake, state)

    monitoring._stop_one(
        {}, state, kuma.servizio("example-media", ["example-media"]), kuma.ora, kuma.azioni(finestra, stop=lambda service: False)
    )

    eventi = nomi_eventi(fake)
    assert "pause_maintenance" in eventi
    assert "delete_maintenance" in eventi
    assert state["kuma"] == {"maintenance_id": None, "pending": {}}
    assert state["failed_stops"] == ["example-media"]


# -- riavvio riuscito: chiusura dopo il delay ------------------------------
def test_monitor_riaperti_dopo_il_delay_su_start_riuscito(kuma):
    """Il timer non e' uno sleep: la scadenza sta nello stato (`resume_at`)."""
    fake = kuma.FakeKuma()
    state = kuma.stato(
        mode="recovery",
        recovery_started_at="2020-01-01T00:00:00",
        stopped_services=["example-media"],
        incident_services=["example-media"],
    )
    finestra = kuma.finestra(fake, state)
    servizio = kuma.servizio("example-media", ["example-media"])
    finestra.open_for_service(servizio, kuma.ora)

    monitoring._restart_next_service(kuma.config(), [servizio], state, kuma.azioni(finestra), kuma.ora)

    assert state["stopped_services"] == []
    scadenza = datetime.fromisoformat(state["kuma"]["pending"]["example-media"]["resume_at"])
    assert scadenza == kuma.ora + timedelta(seconds=60)

    # Prima della scadenza il monitor resta silenziato.
    finestra.reconcile(kuma.ora + timedelta(seconds=59))
    assert "pause_maintenance" not in nomi_eventi(fake)
    assert state["kuma"]["pending"]

    # Scaduta: la riconciliazione riapre i monitor e chiude la finestra.
    finestra.reconcile(kuma.ora + timedelta(seconds=61))
    assert "delete_maintenance" in nomi_eventi(fake)
    assert state["kuma"] == {"maintenance_id": None, "pending": {}}


def test_riconciliazione_dopo_il_delay_non_richiede_il_giro_di_recovery(kuma):
    """La chiusura la fa il giro successivo, anche se lo stato e' gia' in monitor."""
    fake = kuma.FakeKuma()
    fake.maintenances[1] = {"id": 1, "title": "downscaler", "monitors": [1]}
    state = kuma.stato(
        kuma={
            "maintenance_id": 1,
            "pending": {
                "example-media": {
                    "monitors": ["example-media"],
                    "monitor_ids": [1],
                    "resume_at": (kuma.ora - timedelta(seconds=1)).isoformat(),
                }
            },
        }
    )
    finestra = kuma.finestra(fake, state)

    finestra.reconcile(kuma.ora)

    assert "delete_maintenance" in nomi_eventi(fake)
    assert state["kuma"]["maintenance_id"] is None


# -- riavvio fallito: chiusura immediata -----------------------------------
def test_start_fallito_riapre_i_monitor_subito(kuma):
    """Il servizio e' giu' davvero: niente attesa, l'alert deve partire subito."""
    fake = kuma.FakeKuma()
    state = kuma.stato(mode="recovery", stopped_services=["example-media"], incident_services=["example-media"])
    finestra = kuma.finestra(fake, state)
    servizio = kuma.servizio("example-media", ["example-media"])
    finestra.open_for_service(servizio, kuma.ora)

    monitoring._restart_next_service(
        kuma.config(), [servizio], state, kuma.azioni(finestra, start=lambda service: False), kuma.ora
    )

    eventi = nomi_eventi(fake)
    assert "pause_maintenance" in eventi
    assert "delete_maintenance" in eventi
    assert state["kuma"] == {"maintenance_id": None, "pending": {}}
    # resta fermo: il prossimo giro riprova lo start
    assert state["stopped_services"] == ["example-media"]


# -- riconciliazione: mai tocchi esterni -----------------------------------
def test_riconciliazione_senza_finestra_nostra_non_apre_kuma(kuma):
    """Nessuna finestra tracciata = nessuna connessione: le pause esterne restano."""
    connessioni = []
    fake = kuma.FakeKuma()
    finestra = KumaWindow(kuma.config(), kuma.stato(), connect=lambda _config: connessioni.append(1) or fake)

    finestra.reconcile(kuma.ora)

    assert connessioni == []
    assert fake.eventi == []


def test_il_downscaler_non_pausa_mai_un_monitor(kuma):
    """Pausa e ripresa dei monitor non si chiamano: sono dell'utente."""
    fake = kuma.FakeKuma()
    finestra = kuma.finestra(fake, kuma.stato())

    finestra.open_for_service(kuma.servizio("example-media", ["example-media"]), kuma.ora)
    finestra.release("example-media", "stop fallito")

    assert "pause_monitor" not in nomi_eventi(fake)
    assert "resume_monitor" not in nomi_eventi(fake)


def test_una_sola_finestra_per_incidente(kuma):
    """Due servizi fermati = una finestra con la lista di tutti i monitor."""
    fake = kuma.FakeKuma()
    state = kuma.stato()
    finestra = kuma.finestra(fake, state)

    finestra.open_for_service(kuma.servizio("example-media", ["example-media", "example-media-api"]), kuma.ora)
    finestra.open_for_service(kuma.servizio("example-bookmarks", ["example-bookmarks"]), kuma.ora)

    assert nomi_eventi(fake).count("add_maintenance") == 1
    assert fake.maintenances[1]["monitors"] == [1, 2, 4]

    # Torna su un servizio: la finestra si restringe ma resta aperta.
    finestra.release("example-media", "start fallito")
    assert fake.maintenances[1]["monitors"] == [4]
    assert state["kuma"]["maintenance_id"] == 1

    # Ultimo servizio: la finestra si chiude e si cancella.
    finestra.release("example-bookmarks", "start fallito")
    assert state["kuma"] == {"maintenance_id": None, "pending": {}}


def test_release_all_chiude_la_finestra_a_fine_incidente(kuma):
    fake = kuma.FakeKuma()
    state = kuma.stato()
    finestra = kuma.finestra(fake, state)
    finestra.open_for_service(kuma.servizio("example-media", ["example-media"]), kuma.ora)
    finestra.open_for_service(kuma.servizio("example-bookmarks", ["example-bookmarks"]), kuma.ora)

    finestra.release_all()

    assert "delete_maintenance" in nomi_eventi(fake)
    assert state["kuma"] == {"maintenance_id": None, "pending": {}}


def test_finestra_cancellata_a_mano_viene_dimenticata(kuma):
    """Se l'utente cancella la finestra dalla UI, lo stato non la insegue per sempre."""
    fake = kuma.FakeKuma()  # nessuna manutenzione registrata: la #9 non esiste
    state = kuma.stato(
        kuma={
            "maintenance_id": 9,
            "pending": {"example-media": {"monitors": ["example-media"], "monitor_ids": [1], "resume_at": None}},
        }
    )
    finestra = kuma.finestra(fake, state)

    finestra.reconcile(kuma.ora)

    assert state["kuma"] == {"maintenance_id": None, "pending": {}}
    assert "pause_maintenance" not in nomi_eventi(fake)


# -- dry-run, mappatura assente, nomi sbagliati ----------------------------
def test_dry_run_non_tocca_kuma(module, monkeypatch, kuma):
    monkeypatch.setattr(module, "DRY_RUN", True)
    fake = kuma.FakeKuma()
    state = kuma.stato()
    finestra = kuma.finestra(fake, state)

    finestra.open_for_service(kuma.servizio("example-media", ["example-media"]), kuma.ora)
    finestra.reconcile(kuma.ora)

    assert fake.eventi == []
    assert state["kuma"] == {"maintenance_id": None, "pending": {}}


def test_servizio_senza_mappatura_non_tocca_kuma(kuma):
    fake = kuma.FakeKuma()
    finestra = kuma.finestra(fake, kuma.stato())

    finestra.open_for_service(kuma.servizio("example-web"), kuma.ora)

    assert fake.eventi == []


def test_monitor_inesistente_non_apre_una_finestra_vuota(kuma, caplog):
    """Nessun indovinare: nome sbagliato = errore nel log, nessuna finestra."""
    fake = kuma.FakeKuma()
    state = kuma.stato()
    finestra = kuma.finestra(fake, state)

    finestra.open_for_service(kuma.servizio("example-media", ["example-media-inesistente"]), kuma.ora)

    assert "add_maintenance" not in nomi_eventi(fake)
    assert state["kuma"] == {"maintenance_id": None, "pending": {}}
    assert "non esiste" in caplog.text


def test_nome_monitor_ambiguo_non_viene_silenziato(kuma, caplog):
    """Due monitor con lo stesso nome: non si indovina quale silenziare."""
    fake = kuma.FakeKuma(monitors=[{"id": 7, "name": "dup"}, {"id": 8, "name": "dup"}])
    finestra = kuma.finestra(fake, kuma.stato())

    finestra.open_for_service(kuma.servizio("x", ["dup"]), kuma.ora)

    assert "add_maintenance" not in nomi_eventi(fake)
    assert "non silenzio nessuno" in caplog.text


# -- Kuma irraggiungibile --------------------------------------------------
def test_connessione_fallita_prosegue_senza_finestre(kuma, caplog):
    """Kuma giu': si logga e si prosegue. Lo stop del servizio avviene lo stesso."""
    def connect_ko(_config):
        raise UptimeKumaException(CONNESSIONE_KO)

    state = kuma.stato()
    finestra = KumaWindow(kuma.config(), state, connect=connect_ko)
    fermati = []

    monitoring._stop_one(
        {},
        state,
        kuma.servizio("example-media", ["example-media"]),
        kuma.ora,
        kuma.azioni(finestra, stop=lambda service: fermati.append(service["name"]) or True),
    )

    assert fermati == ["example-media"]
    assert state["kuma"] == {"maintenance_id": None, "pending": {}}
    assert "non raggiungibile" in caplog.text


def test_kuma_irraggiungibile_non_si_ritenta_nello_stesso_giro(kuma):
    """Un solo tentativo per giro: ogni connessione costa il timeout intero."""
    tentativi = []

    def connect_ko(_config):
        tentativi.append(1)
        raise UptimeKumaException(CONNESSIONE_KO)

    state = kuma.stato(stopped_services=["example-media", "example-bookmarks"])
    finestra = KumaWindow(kuma.config(), state, connect=connect_ko)

    finestra.open_for_service(kuma.servizio("example-media", ["example-media"]), kuma.ora)
    finestra.open_for_service(kuma.servizio("example-bookmarks", ["example-bookmarks"]), kuma.ora)
    finestra.reconcile(kuma.ora)

    assert tentativi == [1]
    assert state["kuma"] == {"maintenance_id": None, "pending": {}}


def test_kuma_irraggiungibile_non_perde_la_finestra_tracciata(kuma):
    """Con una finestra aperta e Kuma giu', lo stato NON viene riscritto."""
    def connect_ko(_config):
        raise UptimeKumaException(CONNESSIONE_KO)

    aperta = {
        "maintenance_id": 5,
        "pending": {"example-media": {"monitors": ["example-media"], "monitor_ids": [1], "resume_at": None}},
    }
    state = kuma.stato(kuma=aperta)
    finestra = KumaWindow(kuma.config(), state, connect=connect_ko)

    finestra.reconcile(kuma.ora)
    finestra.release_all()

    assert state["kuma"] == aperta


# -- integrazione nel giro -------------------------------------------------
class FinestraFinta:
    """KumaWindow minimale per i test di main()."""

    def __init__(self, eventi):
        self.eventi = eventi

    def reconcile(self, now):
        self.eventi.append("reconcile")

    def close(self):
        self.eventi.append("close")

    def open_for_service(self, service, now):
        pytest.fail("nessuno stop in questo giro")


class FinestraRotta(FinestraFinta):
    """KumaWindow che esplode in reconcile: main deve comunque chiudere."""

    def __init__(self, eventi, reconcile):
        super().__init__(eventi)
        self._reconcile = reconcile

    def reconcile(self, now):
        self._reconcile(now)


def _main_con_finestra(module, monkeypatch, tmp_path, avvia_main):
    eventi = []
    monkeypatch.setattr(module, "make_kuma_window", lambda config, state: FinestraFinta(eventi))
    monkeypatch.setattr(module, "load_services", lambda directory: [])
    avvia_main(
        tmp_path,
        ["emergency-stop", "--simulate-iowait", "1", "--simulate-load", "1"],
        state={"mode": "monitor", "stopped_services": [], "incident_start": None, "failed_stops": []},
    )
    return eventi


def test_main_riconcilia_a_ogni_giro(module, monkeypatch, tmp_path, avvia_main):
    """La riconciliazione gira anche se le metriche non sono leggibili."""
    monkeypatch.setattr("downscaler.monitoring.sample_metrics", lambda *a, **k: None)
    eventi = _main_con_finestra(module, monkeypatch, tmp_path, avvia_main)

    module.main()

    assert eventi == ["reconcile", "close"]


def test_main_chiude_la_connessione_anche_con_errore(module, monkeypatch, tmp_path, avvia_main):
    """Il `finally` di main() chiude la connessione anche se il giro esplode."""
    eventi = _main_con_finestra(module, monkeypatch, tmp_path, avvia_main)

    def esplode(now):
        eventi.append("reconcile")
        raise RuntimeError(BOOM)

    monkeypatch.setattr(module, "make_kuma_window", lambda config, state: FinestraRotta(eventi, esplode))
    monkeypatch.setattr("downscaler.monitoring.sample_metrics", lambda *a, **k: (1.0, 1.0, 1.0, 1.0))

    with pytest.raises(RuntimeError):
        module.main()

    assert eventi == ["reconcile", "close"]
