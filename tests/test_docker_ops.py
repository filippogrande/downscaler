"""Test delle operazioni Docker: running_containers, is_service_running, stop_service, start_service."""

from subprocess import TimeoutExpired
from types import SimpleNamespace


def _timeout():
    """L'eccezione che subprocess.run solleva allo scadere del timeout."""
    return TimeoutExpired(cmd="docker", timeout=120)


def test_running_containers_confronto_esatto(module, monkeypatch):
    """Il vecchio 'name=X' matchava per sottostringa: example-batch matchava anche example-batch-anime.

    Nota: example-indexer e example-indexer_flaresolverr sono nello STESSO compose, quindi
    'docker compose stop' li ferma insieme (comportamento voluto). Il matching
    dei nomi resta esatto: flaresolverr non si ferma da solo.
    """
    nomi = "example-batch\nexample-batch-anime\nexample-indexer\nexample-indexer_flaresolverr\nexample-reader-nsfw\n"

    def fake_run(*args, **kwargs):
        return SimpleNamespace(returncode=0, stdout=nomi, stderr="")

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    assert module.running_containers(["example-batch"]) == ["example-batch"]
    assert module.running_containers(["example-indexer"]) == ["example-indexer"]
    assert module.running_containers(["example-reader-nsfw"]) == ["example-reader-nsfw"]
    assert module.running_containers(["assente"]) == []
    assert module.running_containers([]) == []


def test_running_containers_non_crasha_senza_cli_docker(module, monkeypatch):
    """Senza il binario docker nel PATH il modulo non deve crashare.

    Regressione verificata 17/10/26: l'immagine non aveva docker-cli, quindi
    `docker ps` sollevava FileNotFoundError e il container ripartiva in loop.
    """

    def fake_run(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    assert module.running_containers(["example-batch"]) == []


def test_is_service_running_false_senza_cli_docker(module, monkeypatch):
    """Senza CLI docker il servizio non e' 'in esecuzione': meglio non riavviarlo."""

    def fake_run(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    servizio = {"name": "x", "service_names": ["x-app-1"]}
    assert module.is_service_running(servizio) is False


def test_is_service_running_true_con_un_container(module, monkeypatch):
    def fake_running(names):
        return ["x-app-1"] if "x-app-1" in names else []

    monkeypatch.setattr(module, "running_containers", fake_running)

    servizio = {"name": "x", "service_names": ["x-app-1"]}
    assert module.is_service_running(servizio) is True


def test_which_trova_eseguibile(module, monkeypatch, tmp_path):
    eseguibile = tmp_path / "docker"
    eseguibile.write_text("#!/bin/sh\n")
    monkeypatch.setenv("PATH", str(tmp_path))

    assert module._which("docker") == str(eseguibile)


def test_which_non_trova_eseguibile(module, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))

    assert module._which("docker") is None


def test_stop_service_dry_run_non_chiama_docker(module, monkeypatch, servizio):
    monkeypatch.setattr(module, "DRY_RUN", True)
    comandi = []
    monkeypatch.setattr(module.subprocess, "run", lambda *args, **kwargs: comandi.append(args[0]))

    assert module.stop_service(servizio("example-web")) is True

    assert comandi == []


def test_stop_service_ok(module, monkeypatch, servizio):
    monkeypatch.setattr(module, "DRY_RUN", False)
    comandi = []
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *args, **kwargs: comandi.append(args[0])
        or SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    monkeypatch.setattr("downscaler.docker_ops.ps_names", list)

    assert module.stop_service(servizio("example-web")) is True

    assert comandi[0][:4] == ["docker", "compose", "-f", "/x/docker-compose.yml"]
    # `stop`, non `down`: `down` distrugge il container e con lui il suo log.
    assert comandi[0][-1] == "stop"


def test_stop_service_errore_restituisce_false(module, monkeypatch, servizio):
    monkeypatch.setattr(module, "DRY_RUN", False)
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout="", stderr="boom"),
    )

    assert module.stop_service(servizio("example-web")) is False


def test_stop_service_ancora_attivo_restituisce_false(module, monkeypatch, servizio):
    monkeypatch.setattr(module, "DRY_RUN", False)
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    monkeypatch.setattr("downscaler.docker_ops.ps_names", lambda: ["example-web-app-1"])

    assert module.stop_service(servizio("example-web")) is False


def test_stop_service_ps_fallito_non_e_un_successo(module, monkeypatch, servizio, caplog):
    """`docker ps` che non risponde dopo lo stop: esito ignoto, NON riuscito."""
    monkeypatch.setattr(module, "DRY_RUN", False)
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    monkeypatch.setattr("downscaler.docker_ops.ps_names", lambda: None)

    assert module.stop_service(servizio("example-web")) is False
    assert "non determinabile" in caplog.text


def test_start_service_dry_run_non_chiama_docker(module, monkeypatch, servizio):
    monkeypatch.setattr(module, "DRY_RUN", True)
    comandi = []
    monkeypatch.setattr(module.subprocess, "run", lambda *args, **kwargs: comandi.append(args[0]))

    assert module.start_service(servizio("example-web")) is True

    assert comandi == []


def test_start_service_ok(module, monkeypatch, servizio):
    monkeypatch.setattr(module, "DRY_RUN", False)
    comandi = []
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *args, **kwargs: comandi.append(args[0])
        or SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    assert module.start_service(servizio("example-web")) is True

    # `start`, non `up -d`: riusa il container esistente (e i suoi log).
    assert comandi[0][-1] == "start"


def test_start_service_ripiega_su_up_d_se_start_fallisce(module, monkeypatch, servizio):
    """Container rimosso o immagine sparita: `start` fallisce, si ricrea con `up -d`."""
    monkeypatch.setattr(module, "DRY_RUN", False)
    comandi = []

    def fake_run(*args, **kwargs):
        comandi.append(args[0])
        if args[0][-1] == "start":
            return SimpleNamespace(returncode=1, stdout="", stderr="no such container")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    assert module.start_service(servizio("example-web")) is True

    assert comandi[0][-1] == "start"
    assert comandi[1][-2:] == ["up", "-d"]


def test_start_service_errore_restituisce_false(module, monkeypatch, servizio):
    monkeypatch.setattr(module, "DRY_RUN", False)
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout="", stderr="boom"),
    )

    assert module.start_service(servizio("example-web")) is False


def test_stop_service_timeout_con_container_fermo_e_un_successo(module, monkeypatch, servizio):
    """Timeout di docker compose ma il container e' fermo: lo stop e' riuscito."""
    monkeypatch.setattr(module, "DRY_RUN", False)
    monkeypatch.setattr(module.subprocess, "run", lambda *args, **kwargs: (_ for _ in ()).throw(_timeout()))
    monkeypatch.setattr("downscaler.docker_ops.ps_names", list)

    assert module.stop_service(servizio("example-web")) is True


def test_stop_service_timeout_con_container_attivo_restituisce_false(module, monkeypatch, servizio):
    monkeypatch.setattr(module, "DRY_RUN", False)
    monkeypatch.setattr(module.subprocess, "run", lambda *args, **kwargs: (_ for _ in ()).throw(_timeout()))
    monkeypatch.setattr("downscaler.docker_ops.ps_names", lambda: ["example-web-app-1"])

    assert module.stop_service(servizio("example-web")) is False


def test_stop_service_timeout_con_stato_ignoto_e_un_fallimento(module, monkeypatch, servizio):
    """Se nemmeno `docker ps` risponde lo stato e' ignoto: NON e' uno stop riuscito."""
    monkeypatch.setattr(module, "DRY_RUN", False)
    monkeypatch.setattr(module.subprocess, "run", lambda *args, **kwargs: (_ for _ in ()).throw(_timeout()))
    monkeypatch.setattr("downscaler.docker_ops.ps_names", lambda: None)

    assert module.stop_service(servizio("example-web")) is False


def test_start_service_timeout_non_crasha(module, monkeypatch, servizio):
    monkeypatch.setattr(module, "DRY_RUN", False)
    monkeypatch.setattr(module.subprocess, "run", lambda *args, **kwargs: (_ for _ in ()).throw(_timeout()))

    assert module.start_service(servizio("example-web")) is False


def test_running_containers_timeout_non_crasha(module, monkeypatch):
    """`docker ps` che non risponde non deve far morire il giro."""
    monkeypatch.setattr(module.subprocess, "run", lambda *args, **kwargs: (_ for _ in ()).throw(_timeout()))

    assert module.running_containers(["example-batch"]) == []
