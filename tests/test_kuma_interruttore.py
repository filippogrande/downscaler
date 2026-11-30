"""L'interruttore della feature e la chiusura a fine incidente devono reggere."""

from datetime import timedelta

from downscaler import monitoring
from downscaler.kuma import KumaWindow

from tests.test_kuma_chiusura_incidente import _azioni, _stato


def test_enabled_false_non_apre_finestre(kuma):
    """Con `enabled: false` non si tocca Kuma, anche se l'URL e' valorizzato.

    E' l'interruttore generale della feature: il config.yaml committato ha
    esattamente `enabled: false` + URL, quindi una regressione qui silenzierebbe
    monitor a ogni stop su un deploy che crede di averla spenta.
    """
    fake = kuma.FakeKuma()
    state = _stato(kuma)
    config = dict(kuma.config())
    config["kuma"] = {**config["kuma"], "enabled": False, "url": "http://kuma"}
    finestra = KumaWindow(config, state, connect=lambda cfg: fake)

    finestra.open_for_service(kuma.servizio("jellyfin", ["jellyfin"]), kuma.ora)
    finestra.reconcile(kuma.ora)
    finestra.release_all()

    assert fake.eventi == []
    assert state["kuma"] == {"maintenance_id": None, "pending": {}}


def test_un_servizio_da_riaprire_non_viene_risilenziato(kuma):
    """Aprire per un servizio non deve rimettere in finestra una voce `released`.

    Quella voce significa "va riaperto, Kuma non ha ancora accettato": se
    rientrasse nella finestra, un servizio acceso resterebbe muto per un giro.
    """
    fake = kuma.FakeKuma()
    state = _stato(kuma)
    finestra = KumaWindow(kuma.config(), state, connect=lambda cfg: fake)
    finestra.open_for_service(kuma.servizio("jellyfin", ["jellyfin"]), kuma.ora)
    state["kuma"]["pending"]["jellyfin"]["released"] = True

    finestra.open_for_service(kuma.servizio("karakeep", ["karakeep"]), kuma.ora)

    assert fake.maintenances[1]["monitors"] == [4]


def test_fine_incidente_rispetta_il_timer_del_servizio_riavviato(kuma):
    """Un servizio riavviato pochi secondi fa resta silenziato fino a resume_at."""
    fake = kuma.FakeKuma()
    state = _stato(kuma)
    servizio = kuma.servizio("jellyfin", ["jellyfin"])
    finestra = KumaWindow(kuma.config(), state, connect=lambda cfg: fake)
    finestra.open_for_service(servizio, kuma.ora)
    state["kuma"]["pending"]["jellyfin"]["resume_at"] = (kuma.ora + timedelta(seconds=600)).isoformat()

    monitoring._close_incident(
        {**kuma.config(), "incidents": {"enabled": True}}, [servizio], state, kuma.ora, _azioni(finestra)
    )

    assert "jellyfin" in state["kuma"]["pending"]
    assert fake.maintenances[1]["monitors"] == [1]
