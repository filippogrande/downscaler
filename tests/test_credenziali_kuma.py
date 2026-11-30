"""Credenziali di Kuma: mai nel repo, sempre dall'ambiente.

Il repo e' pubblico e il `config.yaml` committato e' un template: un nome utente
in chiaro e' gia' un indizio per chi prova a entrare, una password lo sarebbe
molto di piu'. `kuma.username` / `kuma.password` vuoti = si leggono da
`KUMA_USERNAME` / `KUMA_PASSWORD`.
"""

from pathlib import Path

import pytest
import yaml
from uptime_kuma_api import UptimeKumaException

from downscaler import kuma as kuma_mod
from downscaler.kuma import connect_kuma

REPO = Path(__file__).resolve().parent.parent


class FakeApi:
    """Client Kuma finto: registra le credenziali usate al login."""

    def __init__(self, url, timeout=10):
        self.url = url
        self.timeout = timeout
        self.credenziali = None
        self.disconnesso = False

    def login(self, username=None, password=None, token=""):
        self.credenziali = (username, password)
        return {"token": "finto"}

    def disconnect(self):
        self.disconnesso = True


@pytest.fixture
def api_finta(monkeypatch):
    """Sostituisce la classe vera: nessun socket, nessuna rete."""
    create = []

    def fake(url, timeout=10):
        api = FakeApi(url, timeout)
        create.append(api)
        return api

    monkeypatch.setattr(kuma_mod, "UptimeKumaApi", fake)
    return create


def config(**kuma):
    base = {"enabled": True, "url": "http://kuma:3001", "username": "", "password": "", "timeout_sec": 5}
    base.update(kuma)
    return {"kuma": base}


def test_credenziali_dall_ambiente(api_finta, monkeypatch):
    monkeypatch.setenv("KUMA_USERNAME", "admin")
    monkeypatch.setenv("KUMA_PASSWORD", "segreta")

    connect_kuma(config())

    assert api_finta[0].credenziali == ("admin", "segreta")


def test_il_config_vince_sull_ambiente(api_finta, monkeypatch):
    """Chi scrive le credenziali nel config del server non deve essere scavalcato."""
    monkeypatch.setenv("KUMA_USERNAME", "dall-env")
    monkeypatch.setenv("KUMA_PASSWORD", "dall-env")
    utente = "dal-config"
    valore = "dal-config"

    connect_kuma(config(username=utente, password=valore))

    assert api_finta[0].credenziali == (utente, valore)


def test_senza_credenziali_errore_esplicito(api_finta, monkeypatch):
    """Niente credenziali = nessun tentativo di connessione, errore chiaro."""
    monkeypatch.delenv("KUMA_USERNAME", raising=False)
    monkeypatch.delenv("KUMA_PASSWORD", raising=False)

    with pytest.raises(UptimeKumaException):
        connect_kuma(config())

    assert api_finta == []


def test_senza_username_non_si_entra_con_una_password_sola(api_finta, monkeypatch):
    monkeypatch.delenv("KUMA_USERNAME", raising=False)
    monkeypatch.setenv("KUMA_PASSWORD", "segreta")

    with pytest.raises(UptimeKumaException):
        connect_kuma(config())


def test_config_del_repo_non_ha_credenziali():
    """Il template committato non contiene ne' utente ne' password."""
    kuma = yaml.safe_load((REPO / "config.yaml").read_text())["kuma"]

    assert kuma["username"] == ""
    assert kuma["password"] == ""


def test_env_example_elenca_le_variabili_senza_valori():
    env = (REPO / ".env.example").read_text()

    assert "KUMA_USERNAME=\n" in env
    assert "KUMA_PASSWORD=\n" in env
