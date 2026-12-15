"""La fine dell'incidente e uno stato manomesso non devono lasciare monitor muti."""

import copy

from downscaler import monitoring
from downscaler.config import STATE_DEFAULTS
from downscaler.kuma import KumaWindow


def _stato(kuma):
    """Stato completo (come dopo `_normalize_state`) con la sezione kuma vuota."""
    state = copy.deepcopy(STATE_DEFAULTS)
    state["kuma"] = {"maintenance_id": None, "pending": {}}
    state["incident_start"] = kuma.ora.isoformat()
    return state


def _azioni(finestra):
    return monitoring.Actions(
        save=lambda state: True,
        notify=lambda msg, config: None,
        stop=lambda service: True,
        start=lambda service: True,
        snapshot=lambda *a, **k: None,
        report=lambda *a, **k: None,
        sample=lambda *a, **k: (1.0, 1.0),
        kuma=finestra,
    )


def test_fine_incidente_chiude_la_finestra(kuma):
    """`_close_incident` deve chiudere la finestra: senza, i monitor restano muti.

    Era l'unica riga che legava la fine dell'incidente alla riapertura dei
    monitor, e nessun test la attraversava.
    """
    fake = kuma.FakeKuma()
    state = _stato(kuma)
    servizio = kuma.servizio("example-media", ["example-media"])
    finestra = KumaWindow(kuma.config(), state, connect=lambda config: fake)
    finestra.open_for_service(servizio, kuma.ora)
    config = {**kuma.config(), "incidents": {"enabled": True}}

    monitoring._close_incident(config, [servizio], state, kuma.ora, _azioni(finestra))

    assert 1 not in fake.maintenances
    assert state["kuma"]["pending"] == {}
    assert state["mode"] == "monitor"


def test_voce_illeggibile_di_pending_non_fa_crashare(kuma):
    """Un id non intero dentro `monitor_ids` non deve far morire il giro.

    `sorted()` su `[1, None]` solleva TypeError, che non e' in KUMA_ERRORS: il
    giro moriva a ogni esecuzione perche' lo stato non veniva mai riscritto.
    """
    fake = kuma.FakeKuma()
    state = _stato(kuma)
    finestra = KumaWindow(kuma.config(), state, connect=lambda config: fake)
    finestra.open_for_service(kuma.servizio("example-media", ["example-media"]), kuma.ora)
    state["stopped_services"] = ["example-media"]
    state["kuma"]["pending"]["example-media"]["monitor_ids"] = [1, None]
    state["kuma"]["pending"]["rotto"] = None

    finestra.reconcile(kuma.ora)

    assert "rotto" not in state["kuma"]["pending"]
    assert state["kuma"]["pending"]["example-media"]["monitor_ids"] == [1]
    assert fake.maintenances[1]["monitors"] == [1]
