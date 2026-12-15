"""Fixture condivise dai test di emergency-stop.py.

Il modulo viene caricato UNA sola volta per sessione (fixture `module`). I
path (log/stato/config/servizi) sono puntati su /tmp dal conftest.py di root,
impostati PRIMA dell'import: emergency-stop.py chiama _setup_logging() al
caricamento del modulo.
"""

import importlib.util
import json
import sys
import tokenize
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
MODULE_PATH = REPO / "emergency-stop.py"


@pytest.fixture(scope="session")
def module():
    """Il modulo emergency-stop.py caricato dal disco, condiviso dai test."""
    spec = importlib.util.spec_from_file_location("emergency_stop", MODULE_PATH)
    loaded = importlib.util.module_from_spec(spec)
    sys.modules["emergency_stop"] = loaded
    spec.loader.exec_module(loaded)
    return loaded


@pytest.fixture(autouse=True)
def _isolamento_modulo(module, monkeypatch):
    """Ogni test parte da DRY_RUN=False e senza sleep: niente attese ne stati spurii."""
    monkeypatch.setattr(module, "DRY_RUN", False)
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
    yield
    module.DRY_RUN = False


@pytest.fixture
def servizio():
    """Costruisce un servizio gestibile (dict) con valori sensati."""

    def _make(nome, priority=60, can_restart=None, can_stop=None, one_shot=None):
        return {
            "name": nome,
            "compose_dir": Path("/x"),
            "compose_file": "docker-compose.yml",
            "service_names": [f"{nome}-app-1"],
            "can_stop": True if can_stop is None else can_stop,
            "can_restart": True if can_restart is None else can_restart,
            "one_shot": False if one_shot is None else one_shot,
            "priority": priority,
            "note": "",
        }

    return _make


@pytest.fixture
def scrivi_servizio(tmp_path):
    """Scrive un file di servizio YAML in tmp_path e ne ritorna il path."""

    def _write(nome, corpo):
        percorso = tmp_path / nome
        percorso.write_text(corpo)
        return percorso

    return _write


@pytest.fixture
def avvia_main(module, monkeypatch):
    """Prepara il giro di main() senza Docker: niente container, niente rete.

    Glances e' sostituito dai valori simulati degli argv, i container sono
    sempre assenti e i file di servizio sono forniti dal chiamante.
    """

    def _run(tmp_path, argv, state=None, services=None, running=None, config=None):
        monkeypatch.setattr(module, "CONFIG_PATH", config or (REPO / "config.yaml"))
        state_path = tmp_path / "state.json"
        if state is not None:
            state_path.write_text(json.dumps(state))
        monkeypatch.setattr(module, "STATE_PATH", state_path)
        if services is not None:
            monkeypatch.setattr(module, "load_services", lambda directory: services)
        monkeypatch.setattr(module, "running_containers", running or (lambda names: []))
        # Senza questo patch il health check chiamerebbe davvero
        # `docker compose up -d`: in CI parte un Docker reale, con attese
        # lunghissime (o il passo che non finisce mai).
        monkeypatch.setattr(module, "start_service", lambda service: True)
        monkeypatch.setattr(sys, "argv", argv)
        return state_path

    return _run


@pytest.fixture
def cattura_stati(module, monkeypatch):
    """Intercetta save_state: i test leggono lo stato anche in dry-run."""

    def _install():
        salvati = []
        monkeypatch.setattr(module, "save_state", lambda state: salvati.append(json.loads(json.dumps(state))))
        return salvati

    return _install


@pytest.fixture
def solo_codice():
    """Contenuto del file senza commenti ne stringhe (docstring incluse)."""

    def _only_code(percorso):
        with percorso.open(encoding="utf-8") as handle:
            tokens = list(tokenize.generate_tokens(handle.readline))
        saltati = (tokenize.COMMENT, tokenize.STRING)
        return "".join(tok.string for tok in tokens if tok.type not in saltati)

    return _only_code


class FakeResponse:
    """Risposta HTTP minima per sostituire requests.get/post nei test."""

    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


@pytest.fixture
def http_response():
    """La classe FakeResponse, per costruire risposte finte."""
    return FakeResponse


@pytest.fixture
def mock_docker(module, monkeypatch):
    """Nessun container in esecuzione e nessuna chiamata reale a docker."""
    comandi = []
    monkeypatch.setattr(module, "running_containers", lambda names: [])

    def fake_run(*args, **kwargs):
        comandi.append(args[0])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    return comandi


@pytest.fixture
def mock_glances(module, monkeypatch):
    """Metriche finte: il test non dipende da un Glances reale."""
    valori = {"iowait": 1.0, "load": 1.0}
    monkeypatch.setattr(module, "get_glances_metrics", lambda config, *a, **k: (valori["iowait"], valori["load"]))
    return valori


# -- Kuma: client finto e fabbriche per i test --------------------------------
# Vivono qui e non in `test_kuma.py` per non duplicarli: il limite del repo e'
# 500 righe per file, e il client finto e' un doppio di test, non produzione.
class FakeKuma:
    """Client Kuma finto: stessa superficie usata da `KumaWindow`, zero rete."""

    def __init__(self, monitors=None, eventi=None):
        self.monitors = monitors if monitors is not None else [
            {"id": 1, "name": "example-media"},
            {"id": 2, "name": "example-media-api"},
            {"id": 3, "name": "example-cloud"},
            {"id": 4, "name": "example-bookmarks"},
        ]
        self.eventi = eventi if eventi is not None else []
        self.maintenances = {}

    def get_monitors(self):
        self.eventi.append(("get_monitors",))
        return list(self.monitors)

    def get_maintenances(self):
        self.eventi.append(("get_maintenances",))
        return list(self.maintenances.values())

    def add_maintenance(self, **kwargs):
        mid = max(self.maintenances, default=0) + 1
        self.maintenances[mid] = {"id": mid, "title": kwargs.get("title"), "monitors": []}
        self.eventi.append(("add_maintenance", mid))
        return {"maintenanceID": mid}

    def add_monitor_maintenance(self, id_, monitors):
        self.maintenances[id_]["monitors"] = [m["id"] for m in monitors]
        self.eventi.append(("add_monitor_maintenance", id_, [m["id"] for m in monitors]))
        return {"msg": "ok"}

    def pause_maintenance(self, id_):
        self.eventi.append(("pause_maintenance", id_))
        return {"msg": "ok"}

    def delete_maintenance(self, id_):
        self.eventi.append(("delete_maintenance", id_))
        self.maintenances.pop(id_, None)
        return {"msg": "ok"}

    def pause_monitor(self, id_):
        self.eventi.append(("pause_monitor", id_))
        return {"msg": "ok"}

    def resume_monitor(self, id_):
        self.eventi.append(("resume_monitor", id_))
        return {"msg": "ok"}

    def disconnect(self):
        self.eventi.append(("disconnect",))


# Ora locale naive, come quella che il downscaler scrive nello stato.
ORA_KUMA = datetime(2026, 11, 30, 22, 0, 0)  # noqa: DTZ001


def kuma_config(**kuma):
    """Config con la sezione `kuma` attiva: il resto non serve a questi test."""
    base = {
        "enabled": True,
        "url": "http://kuma:3001",
        "username": "admin",
        "password": "segreta",
        "timeout_sec": 10,
        "resume_delay_sec": 60,
    }
    base.update(kuma)
    return {"kuma": base, "recovery": {"restart_delay_sec": 0}}


def kuma_stato(**campi):
    """Stato minimo con la sezione `kuma` come la scrive config.STATE_DEFAULTS."""
    base = {
        "mode": "monitor",
        "stopped_services": [],
        "incident_services": [],
        "incident_start": "2026-11-30T22:00:00",
        "failed_stops": [],
        "kuma": {"maintenance_id": None, "pending": {}},
    }
    base.update(campi)
    return base


def kuma_servizio(nome, monitor=None):
    """Servizio gestibile con la mappatura dei monitor Kuma."""
    return {
        "name": nome,
        "compose_dir": Path("/x"),
        "compose_file": "docker-compose.yml",
        "service_names": [nome],
        "can_stop": True,
        "can_restart": True,
        "one_shot": False,
        "priority": 50,
        "kuma_monitors": list(monitor or []),
        "note": "",
    }


def kuma_azioni(finestra, **sostituzioni):
    """Actions con tutti gli effetti finti e la finestra Kuma indicata."""
    from downscaler.monitoring import Actions

    effetti = {
        "save": lambda state: None,
        "notify": lambda messaggio, config: None,
        "stop": lambda service: True,
        "start": lambda service: True,
        "snapshot": lambda *a, **k: None,
        "report": lambda *a, **k: None,
        "sample": lambda *a, **k: (1.0, 1.0),
        "kuma": finestra,
    }
    effetti.update(sostituzioni)
    return Actions(**effetti)


def kuma_finestra(fake, stato, **kuma):
    """Una KumaWindow con il client finto iniettato (niente socket.io)."""
    from downscaler.kuma import KumaWindow

    return KumaWindow(kuma_config(**kuma), stato, connect=lambda _config: fake)


@pytest.fixture
def kuma():
    """Helper dei test Kuma: client finto + fabbriche, senza import ripetuti."""
    return SimpleNamespace(
        FakeKuma=FakeKuma,
        ora=ORA_KUMA,
        config=kuma_config,
        stato=kuma_stato,
        servizio=kuma_servizio,
        azioni=kuma_azioni,
        finestra=kuma_finestra,
    )
