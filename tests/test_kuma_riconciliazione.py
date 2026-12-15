"""Un errore transitorio di Kuma non deve perdere il servizio dalla finestra."""

from datetime import timedelta

from uptime_kuma_api import UptimeKumaException

BOOM = "socket caduto"


def test_riconciliazione_riprova_dopo_errore_transitorio(kuma):
    """Se `add_monitor_maintenance` fallisce, il giro dopo lo riapplica.

    Il `pending` si aggiorna solo su conferma di Kuma: un errore non deve
    togliere example-media dallo stato (resterebbe silenziato per tutto il fermo di
    example-bookmarks, e nessun giro lo rimetterebbe in elenco).
    """
    fake = kuma.FakeKuma()
    state = kuma.stato()
    finestra = kuma.finestra(fake, state)
    finestra.open_for_service(kuma.servizio("example-media", ["example-media"]), kuma.ora)
    finestra.open_for_service(kuma.servizio("example-bookmarks", ["example-bookmarks"]), kuma.ora)

    # example-bookmarks resta fermo; example-media e' tornato su e il suo timer e' scaduto.
    state["stopped_services"] = ["example-bookmarks"]
    state["kuma"]["pending"]["example-media"]["resume_at"] = (kuma.ora - timedelta(seconds=5)).isoformat()
    state["kuma"]["pending"]["example-bookmarks"]["resume_at"] = (kuma.ora + timedelta(seconds=600)).isoformat()

    originale = fake.add_monitor_maintenance

    def rifiuta(mid, monitors):
        fake.add_monitor_maintenance = originale  # solo il primo tentativo fallisce
        raise UptimeKumaException(BOOM)

    fake.add_monitor_maintenance = rifiuta
    finestra.reconcile(kuma.ora)

    assert "example-media" in state["kuma"]["pending"]
    assert fake.maintenances[1]["monitors"] == [1, 4]

    finestra.reconcile(kuma.ora + timedelta(seconds=60))

    assert "example-media" not in state["kuma"]["pending"]
    assert fake.maintenances[1]["monitors"] == [4]
