"""Test della cattura d'incidente: finestra iniziale, append, summary, report."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

from downscaler import incidents as incidents_mod

NOW = datetime(2026, 10, 17, 22, 30, 15, tzinfo=timezone.utc)
DIRECTORY = "2026-10-17_22-30-15"


def _services():
    return [
        {"name": "radarr", "service_names": ["radarr-radarr-1"]},
        {"name": "sonarr", "service_names": ["sonarr"]},
    ]


def _config(tmp_path, **incidents):
    base = {"dir": str(tmp_path / "incidents"), "pre_incident_min": 10, "pre_incident_lines": 10}
    base.update(incidents)
    return {"incidents": base, "glances": {"url": "http://x"}}


def _fake_run(comandi, stdout="riga di log\n"):
    def fake(*args, **kwargs):
        comandi.append(args[0])
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    return fake


def test_collect_incident_snapshot_start_cattura_la_finestra(module, monkeypatch, tmp_path):
    """La fase start crea la cartella e scrive la finestra pre-incidente dei log."""
    comandi = []
    monkeypatch.setattr(module.subprocess, "run", _fake_run(comandi))
    monkeypatch.setattr(module, "get_glances_metrics", lambda config: (5.0, 430.0))
    state = {"incident_start": NOW.isoformat(), "incident_services": ["radarr"]}

    result = module.collect_incident_snapshot(_config(tmp_path), _services(), state, NOW, "start")

    directory = tmp_path / "incidents" / DIRECTORY
    assert result == directory
    assert (directory / "radarr-radarr-1.log").read_text() == "riga di log\n"
    assert (directory / "sonarr.log").exists()
    assert json.loads((directory / "metrics.json").read_text())[0]["phase"] == "start"
    assert "Incidente start" in (directory / "summary.txt").read_text()
    # il marker di cattura parte da questo istante
    assert state["log_capture_since"] == NOW.isoformat()
    # una chiamata per container, con la finestra di pre_incident_min minuti
    assert len(comandi) == 2
    assert "--timestamps" in comandi[0]
    assert "--since" in comandi[0]


def test_collect_incident_snapshot_start_usa_la_coda_se_la_finestra_e_vuota(module, monkeypatch, tmp_path):
    """Container silenzioso nella finestra: si salva la coda delle ultime righe."""
    comandi = []
    monkeypatch.setattr(module.subprocess, "run", _fake_run(comandi, stdout=""))
    monkeypatch.setattr(module, "get_glances_metrics", lambda config: (1.0, 1.0))
    state = {"incident_start": NOW.isoformat()}

    module.collect_incident_snapshot(_config(tmp_path), _services()[:1], state, NOW, "start")

    assert "--since" in comandi[0]
    assert "--tail" in comandi[1]
    assert comandi[1][-1] == "radarr-radarr-1"


def test_capture_incident_logs_appende_solo_le_righe_nuove(module, monkeypatch, tmp_path):
    """Durante l'incidente si appende il delta, non si riscrive il file."""
    comandi = []
    monkeypatch.setattr(module.subprocess, "run", _fake_run(comandi, stdout="nuova riga\n"))
    directory = tmp_path / "incidents" / DIRECTORY
    directory.mkdir(parents=True)
    (directory / "radarr-radarr-1.log").write_text("vecchia riga\n")
    state = {"incident_start": NOW.isoformat(), "log_capture_since": NOW.isoformat()}
    later = NOW.replace(minute=31)

    module.capture_incident_logs(_config(tmp_path), _services()[:1], state, later)

    assert (directory / "radarr-radarr-1.log").read_text() == "vecchia riga\nnuova riga\n"
    assert state["log_capture_since"] == later.isoformat()
    # docker logs -t --since <marker> --until <now> --tail <max>
    assert comandi[0][1:3] == ["logs", "--timestamps"]
    assert comandi[0][3:5] == ["--since", NOW.isoformat()]
    assert "--tail" in comandi[0]


def test_capture_incident_logs_fuori_incidente_non_fa_nulla(module, monkeypatch, tmp_path):
    comandi = []
    monkeypatch.setattr(module.subprocess, "run", lambda *args, **kwargs: comandi.append(args[0]))

    module.capture_incident_logs(_config(tmp_path), _services(), {"incident_start": None}, NOW)

    assert comandi == []


def test_capture_incident_logs_in_dry_run_non_fa_nulla(module, monkeypatch, tmp_path):
    monkeypatch.setattr(module, "DRY_RUN", True)
    comandi = []
    monkeypatch.setattr(module.subprocess, "run", lambda *args, **kwargs: comandi.append(args[0]))

    module.capture_incident_logs(_config(tmp_path), _services(), {"incident_start": NOW.isoformat()}, NOW)

    assert comandi == []


def test_collect_incident_snapshot_end_usa_la_cartella_dell_inizio(module, monkeypatch, tmp_path):
    """La chiusura scrive NELLA stessa cartella aperta all'inizio, non in una nuova."""
    monkeypatch.setattr(module.subprocess, "run", _fake_run([], stdout="riavvio\n"))
    monkeypatch.setattr(module, "get_glances_metrics", lambda config: (1.0, 1.0))
    start = datetime(2026, 10, 17, 22, 0, 0, tzinfo=timezone.utc)
    directory = tmp_path / "incidents" / "2026-10-17_22-00-00"
    directory.mkdir(parents=True)
    state = {"incident_start": start.isoformat(), "log_capture_since": start.isoformat(), "incident_services": ["radarr"]}

    result = module.collect_incident_snapshot(_config(tmp_path), _services()[:1], state, NOW, "end")

    assert result == directory
    assert "Incidente end" in (directory / "summary.txt").read_text()
    assert json.loads((directory / "metrics.json").read_text())[-1]["phase"] == "end"


def test_collect_incident_snapshot_disabilitato_non_fa_nulla(module, tmp_path):
    """Con incidents.enabled false, non salva nulla."""
    config = {"incidents": {"enabled": False, "dir": str(tmp_path)}}

    result = module.collect_incident_snapshot(config, [], {}, NOW, "start")

    assert result is None
    assert not (tmp_path / DIRECTORY).exists()


def test_collect_incident_snapshot_cartella_non_scrivibile_non_crasha(module, tmp_path):
    """Cartella non scrivibile: lo snapshot si salta, il loop non deve morire."""
    blocker = tmp_path / "blocker"
    blocker.write_text("sono un file, non una directory")
    config = {"incidents": {"dir": str(blocker / "incidents")}}

    result = module.collect_incident_snapshot(config, [], {}, NOW, "start")

    assert result is None


def test_send_incident_report_manda_telegram(module, tmp_path, monkeypatch):
    """send_incident_report invia il report con path e durata."""
    calls = []
    monkeypatch.setattr(module, "send_telegram", lambda msg, config: calls.append(msg))

    snapshot_dir = tmp_path / "incidents" / DIRECTORY
    state = {"incident_start": "2026-10-17T22:00:00", "incident_services": ["radarr", "sonarr"]}
    config = {"incidents": {"telegram_report": True}}

    module.send_incident_report(snapshot_dir, state, config)

    assert len(calls) == 1
    assert "Incidente risolto" in calls[0]
    assert "radarr" in calls[0]
    assert "sonarr" in calls[0]
    assert str(snapshot_dir) in calls[0]


def test_send_incident_report_disabilitato_non_manda_nulla(module, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(module, "send_telegram", lambda msg, config: calls.append(msg))

    module.send_incident_report(tmp_path, {}, {"incidents": {"telegram_report": False}})

    assert calls == []


def test_send_incident_report_conta_servizi_distinti(module, tmp_path, monkeypatch):
    """Nomi duplicati nello stato: il report elenca e conta i servizi distinti."""
    calls = []
    monkeypatch.setattr(module, "send_telegram", lambda msg, config: calls.append(msg))

    state = {
        "incident_start": "2026-10-25T09:00:00",
        "incident_services": ["radarr", "sonarr", "radarr", "radarr", "sonarr"],
    }

    module.send_incident_report(tmp_path, state, {"incidents": {"telegram_report": True}})

    assert "Servizi fermati: 2 (radarr, sonarr)" in calls[0]


def test_stop_one_non_duplica_i_servizi_fermati(module):
    """Un servizio fermato due volte compare una sola volta in incident_services."""
    salvati = []

    actions = module.monitoring.Actions(
        save=lambda state: salvati.append(list(state["incident_services"])),
        notify=lambda msg, config: None,
        stop=lambda service: True,
        start=lambda service: True,
        snapshot=lambda *a, **k: None,
        report=lambda *a, **k: None,
        sample=lambda *a, **k: (1.0, 1.0),
    )
    state = {"stopped_services": [], "incident_services": [], "failed_stops": []}
    service = {"name": "radarr", "service_names": ["radarr-radarr-1"]}

    module.monitoring._stop_one({}, state, service, NOW, actions)
    state["stopped_services"] = []  # il recovery lo riaccende e lo toglie dai fermati
    module.monitoring._stop_one({}, state, service, NOW, actions)

    assert state["incident_services"] == ["radarr"]
    assert salvati


def test_docker_logs_usa_timestamps_e_sostituisce_i_byte_non_utf8(module, monkeypatch):
    """`docker logs -t` per correlare le righe; errors="replace" per i byte sporchi."""
    visto = {}

    def fake_run(*args, **kwargs):
        visto["cmd"] = args[0]
        visto["errors"] = kwargs.get("errors")
        return SimpleNamespace(returncode=0, stdout="2026-11-30T22:00:01Z riga\n", stderr="")

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    text, riuscita = incidents_mod._docker_logs("radarr")

    assert riuscita is True
    assert "--timestamps" in visto["cmd"]
    assert visto["errors"] == "replace"
    assert text.startswith("2026-11-30")


def test_capture_salta_i_servizi_one_shot(module, monkeypatch, tmp_path):
    """Un one-shot non ha un container residente: niente file con "No such container"."""
    comandi = []
    monkeypatch.setattr(module.subprocess, "run", _fake_run(comandi))
    directory = tmp_path / "incidents" / DIRECTORY
    directory.mkdir(parents=True)
    state = {"incident_start": NOW.isoformat(), "log_capture_since": NOW.isoformat()}
    services = [
        {"name": "backup", "one_shot": True, "service_names": ["backup-batch"]},
        {"name": "radarr", "service_names": ["radarr-radarr-1"]},
    ]

    module.capture_incident_logs(_config(tmp_path), services, state, NOW)

    assert [comando[-1] for comando in comandi] == ["radarr-radarr-1"]


def test_capture_disabilitata_non_chiama_docker(module, monkeypatch, tmp_path):
    comandi = []
    monkeypatch.setattr(module.subprocess, "run", lambda *args, **kwargs: comandi.append(args[0]))
    state = {"incident_start": NOW.isoformat(), "log_capture_since": NOW.isoformat()}

    module.capture_incident_logs(_config(tmp_path, enabled=False), _services(), state, NOW)

    assert comandi == []


def test_capture_fallita_lascia_il_segno_nel_file(module, monkeypatch, tmp_path):
    """Se `docker logs` fallisce, il .log lo dichiara invece di restare muto."""
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout="", stderr="daemon offline"),
    )
    directory = tmp_path / "incidents" / DIRECTORY
    directory.mkdir(parents=True)
    state = {"incident_start": NOW.isoformat(), "log_capture_since": NOW.isoformat()}

    module.capture_incident_logs(_config(tmp_path), _services()[:1], state, NOW)

    testo = (directory / "radarr-radarr-1.log").read_text()
    assert "cattura fallita" in testo
    assert "daemon offline" in testo


def test_metrics_conserva_anche_il_campione_di_inizio(module, monkeypatch, tmp_path):
    """metrics.json e' una lista: la chiusura non sovrascrive il campione d'inizio."""
    monkeypatch.setattr(module.subprocess, "run", _fake_run([], stdout=""))
    valori = iter([(95.0, 12.0), (3.0, 1.0)])
    monkeypatch.setattr(module, "get_glances_metrics", lambda config: next(valori))
    start = datetime(2026, 10, 17, 22, 0, 0, tzinfo=timezone.utc)
    directory = tmp_path / "incidents" / "2026-10-17_22-00-00"
    state = {"incident_start": start.isoformat(), "log_capture_since": start.isoformat()}

    module.collect_incident_snapshot(_config(tmp_path), _services()[:1], state, start, "start")
    module.collect_incident_snapshot(_config(tmp_path), _services()[:1], state, NOW, "end")

    campioni = json.loads((directory / "metrics.json").read_text())
    assert [campione["phase"] for campione in campioni] == ["start", "end"]
    assert campioni[0]["iowait"] == 95.0
