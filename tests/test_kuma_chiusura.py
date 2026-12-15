"""La chiusura di un servizio non deve perdere traccia del monitor silenziato."""

from uptime_kuma_api import UptimeKumaException

BOOM = "kuma non risponde"


def test_release_non_perde_il_pending_se_kuma_fallisce(kuma):
    """Se Kuma non applica la chiusura, il servizio resta tracciato.

    Altrimenti lo stato direbbe "riaperto" mentre il monitor e' ancora
    silenziato, e nessun giro successivo lo toglierebbe piu': la
    riconciliazione lavora sui `pending`.
    """
    fake = kuma.FakeKuma()
    state = kuma.stato()
    finestra = kuma.finestra(fake, state)
    finestra.open_for_service(kuma.servizio("example-media", ["example-media"]), kuma.ora)
    finestra.open_for_service(kuma.servizio("example-bookmarks", ["example-bookmarks"]), kuma.ora)

    def add_ko(*args, **kwargs):
        raise UptimeKumaException(BOOM)

    fake.add_monitor_maintenance = add_ko
    finestra.release("example-media", "start fallito")

    assert "example-media" in state["kuma"]["pending"]
    assert fake.maintenances[1]["monitors"] == [1, 4]
