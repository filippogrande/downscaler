"""Test dei file di servizio: load_services e check_service_files."""

from pathlib import Path
from types import SimpleNamespace


def test_load_services_ordina_per_priorita(module, scrivi_servizio, tmp_path):
    scrivi_servizio("b.yaml", "name: b\npriority: 50\ncompose_dir: /x\n")
    scrivi_servizio("a.yaml", "name: a\npriority: 10\ncompose_dir: /x\n")
    scrivi_servizio("c.yaml", "name: c\npriority: 30\ncompose_dir: /x\n")

    servizi = module.load_services(tmp_path)

    assert [s["name"] for s in servizi] == ["a", "c", "b"]


def test_load_services_flag_default(module, scrivi_servizio, tmp_path):
    scrivi_servizio("a.yaml", "name: a\ncompose_dir: /x\n")

    servizio = module.load_services(tmp_path)[0]

    assert servizio["can_stop"] is True
    assert servizio["can_restart"] is True
    assert servizio["one_shot"] is False
    assert servizio["priority"] == 100
    assert servizio["service_names"] == ["a"]


def test_load_services_accetta_nomi_multipli(module, scrivi_servizio, tmp_path):
    scrivi_servizio(
        "a.yaml",
        "name: example-reader\ncompose_dir: /x\nservice_name:\n  - example-reader-sfw\n  - example-reader-nsfw\n",
    )

    assert module.load_services(tmp_path)[0]["service_names"] == ["example-reader-sfw", "example-reader-nsfw"]


def test_load_services_accetta_nome_singolo_stringa(module, scrivi_servizio, tmp_path):
    scrivi_servizio("a.yaml", "name: a\ncompose_dir: /x\nservice_name: a-app-1\n")

    assert module.load_services(tmp_path)[0]["service_names"] == ["a-app-1"]


def test_load_services_can_restart_false_viene_lettura(module, scrivi_servizio, tmp_path):
    scrivi_servizio("a.yaml", "name: a\ncompose_dir: /x\ncan_restart: false\ncan_stop: false\n")

    servizio = module.load_services(tmp_path)[0]

    assert servizio["can_restart"] is False
    assert servizio["can_stop"] is False


def test_load_services_scarta_file_vuoto(module, scrivi_servizio, tmp_path):
    scrivi_servizio("empty.yaml", "")
    scrivi_servizio("ok.yaml", "name: ok\ncompose_dir: /x\n")

    assert [s["name"] for s in module.load_services(tmp_path)] == ["ok"]


def test_load_services_scarta_senza_nome(module, scrivi_servizio, tmp_path):
    scrivi_servizio("bad.yaml", "priority: 10\ncompose_dir: /x\n")

    assert module.load_services(tmp_path) == []


def test_load_services_scarta_senza_compose_dir(module, scrivi_servizio, tmp_path):
    scrivi_servizio("bad.yaml", "name: a\n")

    assert module.load_services(tmp_path) == []


def test_load_services_ignora_yaml_non_mapping(module, scrivi_servizio, tmp_path):
    scrivi_servizio("list.yaml", "- uno\n- due\n")

    assert module.load_services(tmp_path) == []


def test_load_services_ignora_yaml_non_leggibile(module, scrivi_servizio, tmp_path):
    scrivi_servizio("rotto.yaml", "name: a\ncompose_dir: [non chiuso\n")

    assert module.load_services(tmp_path) == []


def test_load_services_directory_mancante(module):
    assert module.load_services(Path("/non-esiste")) == []


def test_load_services_directory_mancante_silenzioso(module, caplog):
    caplog.set_level("ERROR", logger="emergency-stop")

    module.load_services(Path("/non-esiste"), log_missing=False)

    assert "Directory servizi non trovata" not in caplog.text


def _compose_dir(tmp_path, nome="example-web"):
    directory = tmp_path / nome
    directory.mkdir()
    (directory / "docker-compose.yml").write_text("services:\n  example-web:\n    image: x\n")
    return directory


def _servizio_con_dir(modulo_servizio, directory):
    servizio = modulo_servizio("example-web", priority=60)
    servizio["compose_dir"] = directory
    return servizio


def test_check_service_files_selftest_ok(module, monkeypatch, tmp_path, servizio, mock_glances):
    directory = _compose_dir(tmp_path)
    servizi = [_servizio_con_dir(servizio, directory)]
    monkeypatch.setattr(module, "running_containers", lambda names: ["example-web-app-1"])
    config = {"glances": {"url": "http://x"}, "monitor": {"metric": "iowait"}}

    module.check_service_files.selftest = True
    try:
        assert module.check_service_files(servizi, config) is True
    finally:
        module.check_service_files.selftest = False


def test_check_service_files_selftest_segnala_compose_mancante(module, monkeypatch, tmp_path, servizio, mock_glances):
    servizi = [_servizio_con_dir(servizio, tmp_path / "inesistente")]
    monkeypatch.setattr(module, "running_containers", lambda names: [])
    config = {"glances": {"url": "http://x"}, "monitor": {"metric": "iowait"}}

    module.check_service_files.selftest = True
    try:
        assert module.check_service_files(servizi, config) is False
    finally:
        module.check_service_files.selftest = False


def test_check_service_files_senza_servizi(module):
    assert module.check_service_files([], {}) is False


def test_check_service_files_chiama_docker_senza_selftest(module, monkeypatch, tmp_path, servizio, mock_glances):
    directory = _compose_dir(tmp_path)
    servizi = [_servizio_con_dir(servizio, directory)]
    comandi = []
    monkeypatch.setattr(module, "running_containers", lambda names: ["example-web-app-1"])
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *args, **kwargs: comandi.append(args[0])
        or SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    config = {"glances": {"url": "http://x"}, "monitor": {"metric": "iowait"}}

    assert module.check_service_files(servizi, config) is True

    assert comandi
    assert comandi[0][:3] == ["docker", "compose", "-f"]
    assert comandi[0][-2:] == ["config", "-q"]


def test_load_services_senza_kuma_monitors_non_tocca_kuma(module, scrivi_servizio, tmp_path):
    """Senza il campo il servizio non viene mai silenziato: mappatura esplicita."""
    scrivi_servizio("a.yaml", "name: a\ncompose_dir: /x\n")

    assert module.load_services(tmp_path)[0]["kuma_monitors"] == []


def test_load_services_legge_kuma_monitors(module, scrivi_servizio, tmp_path):
    scrivi_servizio("a.yaml", "name: a\ncompose_dir: /x\nkuma_monitors:\n  - ExampleMedia\n  - example-media-api\n")

    assert module.load_services(tmp_path)[0]["kuma_monitors"] == ["ExampleMedia", "example-media-api"]


def test_load_services_accetta_un_solo_nome_kuma(module, scrivi_servizio, tmp_path):
    scrivi_servizio("a.yaml", "name: a\ncompose_dir: /x\nkuma_monitors: example-media\n")

    assert module.load_services(tmp_path)[0]["kuma_monitors"] == ["example-media"]


def test_load_services_kuma_monitors_di_tipo_sbagliato_e_errore(module, scrivi_servizio, tmp_path, caplog):
    """Un tipo sbagliato non deve diventare una lista vuota silenziosa."""
    scrivi_servizio("a.yaml", "name: a\ncompose_dir: /x\nkuma_monitors: 42\n")

    assert module.load_services(tmp_path)[0]["kuma_monitors"] == []
    assert "kuma_monitors deve essere una lista" in caplog.text
