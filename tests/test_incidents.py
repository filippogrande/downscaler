"""Test della cattura d'incidente: finestra iniziale, append, marker, summary, report."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

from downscaler import incidents as incidents_mod

NOW = datetime(2026, 10, 17, 22, 30, 15, tzinfo=timezone.utc)
DIRECTORY = "2026-10-17_22-30-15"


def _services():
    return [
        {"name": "example-web", "service_names": ["example-web-app-1"]},
        {"name": "example-batch", "service_names": ["example-batch"]},
    ]


def _config(tmp_path, **incidents):
    base = {
        "dir": str(tmp_path / "incidents"),
        "pre_incident_min": 10,
        "pre_incident_lines": 10,
        "log_max_lines": 2000,
    }
    base.update(incidents)
    return {"incidents": base, "glances": {"url": "http://x"}}


def _fake_run(comandi, stdout="riga di log\n"):
    def fake(*args, **kwargs):
        comandi.append(args[0])
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    return fake


def _righe(numero, inizio=0):
    """Righe di log con timestamp docker, come `docker logs -t`."""
    return "".join(
        f"2026-10-17T22:30:{indice % 60:02d}.000000001Z riga {indice}\n"
        for indice in range(inizio, inizio + numero)
    )


def test_collect_incident_snapshot_start_crea_cartella_ma_non_cattura_log(module, monkeypatch, tmp_path):
    """La fase start apre l'incidente (cartella, metriche, summary) SENZA dump dei log.

    Il dump dei log e' la parte lenta: se precedesse il primo stop, in emergenza
    il rimedio aspetterebbe la diagnosi. La finestra la cattura la fase 'pre',
    subito dopo il primo tentativo di stop.
    """
    comandi = []
    monkeypatch.setattr(module.subprocess, "run", _fake_run(comandi))
    monkeypatch.setattr(module, "get_glances_metrics", lambda config: (5.0, 430.0))
    state = {"incident_start": NOW.isoformat(), "incident_services": ["example-web"]}

    result = module.collect_incident_snapshot(_config(tmp_path), _services(), state, NOW, "start")

    directory = tmp_path / "incidents" / DIRECTORY
    assert result == directory
    assert comandi == []  # nessuna chiamata docker: niente cattura in fase start
    assert json.loads((directory / "metrics.json").read_text())[0]["phase"] == "start"
    assert "Incidente start" in (directory / "summary.txt").read_text()
    assert state["incident_dir"] == str(directory)


def test_collect_incident_snapshot_pre_cattura_la_finestra(module, monkeypatch, tmp_path):
    """La fase 'pre' scrive la finestra precedente per ogni container."""
    comandi = []
    monkeypatch.setattr(module.subprocess, "run", _fake_run(comandi))
    state = {"incident_start": NOW.isoformat(), "incident_dir": str(tmp_path / "incidents" / DIRECTORY)}

    result = module.collect_incident_snapshot(_config(tmp_path), _services(), state, NOW, "pre")

    directory = tmp_path / "incidents" / DIRECTORY
    assert result == directory
    assert (directory / "example-web-app-1.log").read_text() == "riga di log\n"
    assert (directory / "example-batch.log").exists()
    # una chiamata per container, con finestra e senza --tail (che taglierebbe
    # le righe piu' vecchie della finestra)
    assert len(comandi) == 2
    assert "--timestamps" in comandi[0]
    assert "--since" in comandi[0] and "--until" in comandi[0]
    assert "--tail" not in comandi[0]


def test_capture_pre_usa_la_coda_se_la_finestra_e_vuota(module, monkeypatch, tmp_path):
    """Container silenzioso nella finestra: si salva la coda delle ultime righe."""
    comandi = []
    monkeypatch.setattr(module.subprocess, "run", _fake_run(comandi, stdout=""))
    state = {"incident_start": NOW.isoformat(), "incident_dir": str(tmp_path / "incidents" / DIRECTORY)}

    module.collect_incident_snapshot(_config(tmp_path), _services()[:1], state, NOW, "pre")

    assert "--since" in comandi[0]
    assert "--tail" in comandi[1]
    assert comandi[1][-1] == "example-web-app-1"


def test_capture_pre_tronca_tenendo_la_coda(module, monkeypatch, tmp_path):
    """Oltre il tetto la finestra iniziale tiene le righe PIU' RECENTI (e lo dice)."""
    monkeypatch.setattr(module.subprocess, "run", _fake_run([], stdout=_righe(30)))
    config = _config(tmp_path, log_max_lines=5)
    state = {"incident_start": NOW.isoformat(), "incident_dir": str(tmp_path / "incidents" / DIRECTORY)}

    module.collect_incident_snapshot(config, _services()[:1], state, NOW, "pre")

    righe = (tmp_path / "incidents" / DIRECTORY / "example-web-app-1.log").read_text().splitlines()
    assert "25 righe precedenti non salvate" in righe[0]
    assert len(righe) == 6
    assert righe[-1].endswith("riga 29")


def test_capture_appende_il_delta_e_usa_il_marker_per_container(module, monkeypatch, tmp_path):
    """Durante l'incidente si appende il delta dal marker del singolo container."""
    comandi = []
    monkeypatch.setattr(module.subprocess, "run", _fake_run(comandi, stdout=_righe(2)))
    directory = tmp_path / "incidents" / DIRECTORY
    directory.mkdir(parents=True)
    (directory / "example-web-app-1.log").write_text("vecchia riga\n")
    state = {
        "incident_start": NOW.isoformat(),
        "incident_dir": str(directory),
        "log_capture": {"example-web-app-1": NOW.isoformat()},
    }
    later = NOW.replace(minute=31)

    module.capture_incident_logs(_config(tmp_path), _services()[:1], state, later)

    testo = (directory / "example-web-app-1.log").read_text()
    assert testo.startswith("vecchia riga\n2026-10-17T22:30:00")
    assert testo.count("riga 0") + testo.count("riga 1") == 2
    # `--since` viene dal marker del container, non dallo stato globale
    assert comandi[0][3:5] == ["--since", NOW.isoformat()]
    assert "--tail" not in comandi[0]
    # il marker avanza all'ultima riga SCRITTA, cosi' il giro dopo riparte da li'
    assert state["log_capture"]["example-web-app-1"]["ts"].startswith("2026-10-17T22:30:01")


def test_capture_troncata_tiene_la_testa_e_avanza_il_marker(module, monkeypatch, tmp_path):
    """Tetto di righe superato: si tengono le PRIME N e il marker va sull'ultima scritta.

    Tenere le prime e far avanzare il marker all'ultima riga scritta e' quello
    che evita il buco: le righe in eccesso arrivano al giro successivo.
    """
    monkeypatch.setattr(module.subprocess, "run", _fake_run([], stdout=_righe(5, inizio=100)))
    directory = tmp_path / "incidents" / DIRECTORY
    directory.mkdir(parents=True)
    state = {"incident_start": NOW.isoformat(), "incident_dir": str(directory)}
    config = _config(tmp_path, log_max_lines=3)

    module.capture_incident_logs(config, _services()[:1], state, NOW)

    righe = (directory / "example-web-app-1.log").read_text().splitlines()
    assert len(righe) == 3
    assert righe[0].endswith("riga 100") and righe[-1].endswith("riga 102")
    assert state["log_capture"]["example-web-app-1"] == {"ts": righe[-1].split(" ", 1)[0], "skip": 1}


def test_capture_senza_righe_nuove_avanza_il_marker_a_now(module, monkeypatch, tmp_path):
    """Container muto: il marker va a `now`, altrimenti ogni giro riscansiona tutto."""
    monkeypatch.setattr(module.subprocess, "run", _fake_run([], stdout=""))
    directory = tmp_path / "incidents" / DIRECTORY
    directory.mkdir(parents=True)
    state = {"incident_start": NOW.isoformat(), "incident_dir": str(directory)}

    module.capture_incident_logs(_config(tmp_path), _services()[:1], state, NOW)

    assert state["log_capture"]["example-web-app-1"] == {"ts": NOW.isoformat(), "skip": 0}
    assert not (directory / "example-web-app-1.log").exists()


def test_cattura_fallita_si_segnala_una_volta_sola(module, monkeypatch, tmp_path):
    """Un container che non risponde non riempie il file di una riga a ogni giro."""
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout="", stderr="daemon offline"),
    )
    directory = tmp_path / "incidents" / DIRECTORY
    directory.mkdir(parents=True)
    state = {"incident_start": NOW.isoformat(), "incident_dir": str(directory), "log_capture": {}}

    module.capture_incident_logs(_config(tmp_path), _services()[:1], state, NOW)
    module.capture_incident_logs(_config(tmp_path), _services()[:1], state, NOW.replace(minute=32))

    testo = (directory / "example-web-app-1.log").read_text()
    assert testo.count("cattura fallita") == 1
    assert "daemon offline" in testo
    # il marker non avanza: quando il daemon torna, il buco viene riletto
    assert state["log_capture"] == {}


def test_cattura_fallita_non_blocca_gli_altri_container(module, monkeypatch, tmp_path):
    """Un container in errore non impedisce la cattura degli altri."""
    def fake(*args, **kwargs):
        if args[0][-1] == "example-batch":
            return SimpleNamespace(returncode=1, stdout="", stderr="boom")
        return SimpleNamespace(returncode=0, stdout=_righe(1), stderr="")

    monkeypatch.setattr(module.subprocess, "run", fake)
    directory = tmp_path / "incidents" / DIRECTORY
    directory.mkdir(parents=True)
    state = {"incident_start": NOW.isoformat(), "incident_dir": str(directory)}

    module.capture_incident_logs(_config(tmp_path), _services(), state, NOW)

    assert "example-web-app-1" in state["log_capture"]
    assert "example-batch" not in state["log_capture"]
    assert state["log_capture_failed"] == ["example-batch"]


def test_capture_fuori_incidente_non_fa_nulla(module, monkeypatch, tmp_path):
    comandi = []
    monkeypatch.setattr(module.subprocess, "run", lambda *args, **kwargs: comandi.append(args[0]))

    module.capture_incident_logs(_config(tmp_path), _services(), {"incident_start": None}, NOW)

    assert comandi == []


def test_capture_in_dry_run_non_fa_nulla(module, monkeypatch, tmp_path):
    monkeypatch.setattr("downscaler.config.DRY_RUN", True)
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
    state = {
        "incident_start": start.isoformat(),
        "incident_dir": str(directory),
        "incident_services": ["example-web"],
        "log_capture": {"example-web-app-1": start.isoformat()},
    }

    result = module.collect_incident_snapshot(_config(tmp_path), _services()[:1], state, NOW, "end")

    assert result == directory
    assert "Incidente end" in (directory / "summary.txt").read_text()
    assert json.loads((directory / "metrics.json").read_text())[-1]["phase"] == "end"


def test_collect_incident_snapshot_start_in_collisione_prende_un_suffisso(module, monkeypatch, tmp_path):
    """Due incidenti con lo stesso stamp (ora solare): il secondo non sovrascrive il primo."""
    monkeypatch.setattr(module.subprocess, "run", _fake_run([], stdout=""))
    monkeypatch.setattr(module, "get_glances_metrics", lambda config: (1.0, 1.0))
    primo = tmp_path / "incidents" / DIRECTORY
    primo.mkdir(parents=True)
    (primo / "vecchio.log").write_text("log del primo incidente\n")
    state = {"incident_start": NOW.isoformat()}

    result = module.collect_incident_snapshot(_config(tmp_path), _services()[:1], state, NOW, "start")

    assert result == primo.with_name(f"{DIRECTORY}_2")
    assert (primo / "vecchio.log").read_text() == "log del primo incidente\n"
    assert state["incident_dir"] == str(result)


def test_collect_incident_snapshot_disabilitato_non_fa_nulla(module, tmp_path):
    """Con incidents.enabled false, non salva nulla."""
    config = {"incidents": {"enabled": False, "dir": str(tmp_path)}}

    result = module.collect_incident_snapshot(config, [], {}, NOW, "start")

    assert result is None
    assert not (tmp_path / DIRECTORY).exists()


def test_collect_incident_snapshot_con_incidents_null_non_crasha(module, monkeypatch, tmp_path):
    """`incidents:` vuoto nel config diventa None: non deve esplodere."""
    monkeypatch.setattr("downscaler.incidents.DEFAULT_INCIDENTS_DIR", str(tmp_path / "incidents"))
    monkeypatch.setattr(module.subprocess, "run", _fake_run([], stdout=""))
    monkeypatch.setattr(module, "get_glances_metrics", lambda config: (1.0, 1.0))

    result = module.collect_incident_snapshot({"incidents": None}, [], {}, NOW, "start")

    assert result is not None  # usa i default, non solleva AttributeError
    assert (result / "metrics.json").exists()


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
    state = {"incident_start": "2026-10-17T22:00:00", "incident_services": ["example-web", "example-batch"]}
    config = {"incidents": {"telegram_report": True}}

    module.send_incident_report(snapshot_dir, state, config)

    assert len(calls) == 1
    assert "Incidente risolto" in calls[0]
    assert "example-web" in calls[0] and "example-batch" in calls[0]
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
        "incident_services": ["example-web", "example-batch", "example-web", "example-web", "example-batch"],
    }

    module.send_incident_report(tmp_path, state, {"incidents": {"telegram_report": True}})

    assert "Servizi fermati: 2 (example-batch, example-web)" in calls[0]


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
    service = {"name": "example-web", "service_names": ["example-web-app-1"]}

    module.monitoring._stop_one({}, state, service, NOW, actions)
    state["stopped_services"] = []  # il recovery lo riaccende e lo toglie dai fermati
    module.monitoring._stop_one({}, state, service, NOW, actions)

    assert state["incident_services"] == ["example-web"]
    assert salvati


def test_docker_logs_usa_timestamps_e_sostituisce_i_byte_non_utf8(module, monkeypatch):
    """`docker logs -t` per correlare le righe; errors="replace" per i byte sporchi."""
    visto = {}

    def fake_run(*args, **kwargs):
        visto["cmd"] = args[0]
        visto["errors"] = kwargs.get("errors")
        return SimpleNamespace(returncode=0, stdout="2026-11-30T22:00:01Z riga\n", stderr="")

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    text, riuscita = incidents_mod._docker_logs("example-web")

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
    state = {"incident_start": NOW.isoformat(), "incident_dir": str(directory)}
    services = [
        {"name": "backup", "one_shot": True, "service_names": ["backup-batch"]},
        {"name": "example-web", "service_names": ["example-web-app-1"]},
    ]

    module.capture_incident_logs(_config(tmp_path), services, state, NOW)

    assert [comando[-1] for comando in comandi] == ["example-web-app-1"]


def test_capture_disabilitata_non_chiama_docker(module, monkeypatch, tmp_path):
    comandi = []
    monkeypatch.setattr(module.subprocess, "run", lambda *args, **kwargs: comandi.append(args[0]))
    state = {"incident_start": NOW.isoformat()}

    module.capture_incident_logs(_config(tmp_path, enabled=False), _services(), state, NOW)

    assert comandi == []


def test_metrics_conserva_anche_il_campione_di_inizio(module, monkeypatch, tmp_path):
    """metrics.json e' una lista: la chiusura non sovrascrive il campione d'inizio."""
    monkeypatch.setattr(module.subprocess, "run", _fake_run([], stdout=""))
    valori = iter([(95.0, 12.0), (3.0, 1.0)])
    monkeypatch.setattr(module, "get_glances_metrics", lambda config: next(valori))
    start = datetime(2026, 10, 17, 22, 0, 0, tzinfo=timezone.utc)
    directory = tmp_path / "incidents" / "2026-10-17_22-00-00"
    state = {"incident_start": start.isoformat(), "incident_dir": str(directory)}

    module.collect_incident_snapshot(_config(tmp_path), _services()[:1], state, start, "start")
    module.collect_incident_snapshot(_config(tmp_path), _services()[:1], state, NOW, "end")

    campioni = json.loads((directory / "metrics.json").read_text())
    assert [campione["phase"] for campione in campioni] == ["start", "end"]
    assert campioni[0]["iowait"] == 95.0


def _fake_docker_a_blocchi(blocchi):
    """Finto docker: a ogni chiamata consuma il blocco successivo di righe."""
    def fake(*args, **kwargs):
        testo = blocchi.pop(0) if blocchi else ""
        return SimpleNamespace(returncode=0, stdout=testo, stderr="")

    return fake


def test_arretrato_svuotato_alla_chiusura(module, monkeypatch, tmp_path):
    """Alla chiusura si svuota l'arretrato: il "prossimo giro" dopo non esiste.

    Con un servizio in loop di errori (piu' di log_max_lines righe a giro) la
    sola passata finale lascerebbe fuori proprio la coda dell'incidente.
    """
    monkeypatch.setattr(module.subprocess, "run", _fake_run([], stdout=_righe(9)))
    monkeypatch.setattr(module, "get_glances_metrics", lambda config: (1.0, 1.0))
    directory = tmp_path / "incidents" / DIRECTORY
    directory.mkdir(parents=True)
    state = {"incident_start": NOW.isoformat(), "incident_dir": str(directory), "incident_services": []}
    config = _config(tmp_path, log_max_lines=3)

    module.collect_incident_snapshot(config, _services()[:1], state, NOW, "end")

    righe = (directory / "example-web-app-1.log").read_text().splitlines()
    assert len(righe) == 9
    assert righe[0].endswith("riga 0") and righe[-1].endswith("riga 8")


def test_le_righe_gia_scritte_non_si_duplicano(module, monkeypatch, tmp_path):
    """`--since` e' inclusivo: il contatore nel marker evita la riga ripetuta."""
    stesso = _righe(2)
    monkeypatch.setattr(module.subprocess, "run", _fake_docker_a_blocchi([stesso, stesso]))
    directory = tmp_path / "incidents" / DIRECTORY
    directory.mkdir(parents=True)
    state = {"incident_start": NOW.isoformat(), "incident_dir": str(directory)}

    module.capture_incident_logs(_config(tmp_path), _services()[:1], state, NOW)
    module.capture_incident_logs(_config(tmp_path), _services()[:1], state, NOW.replace(minute=32))

    righe = (directory / "example-web-app-1.log").read_text().splitlines()
    assert len(righe) == 2


def test_scrittura_fallita_non_avanza_il_marker(module, monkeypatch, tmp_path):
    """Disco pieno: se il file non si scrive, il marker resta fermo (niente buchi)."""
    monkeypatch.setattr(module.subprocess, "run", _fake_run([], stdout=_righe(2)))
    directory = tmp_path / "incidents" / DIRECTORY
    directory.mkdir(parents=True)
    state = {"incident_start": NOW.isoformat(), "incident_dir": str(directory)}
    vero_open = type(directory).open

    def open_rotto(self, *args, **kwargs):
        if str(self).endswith(".log"):
            raise OSError(28, "No space left on device")
        return vero_open(self, *args, **kwargs)

    monkeypatch.setattr(type(directory), "open", open_rotto)

    module.capture_incident_logs(_config(tmp_path), _services()[:1], state, NOW)

    assert state["log_capture"] == {}


def test_state_senza_incident_dir_usa_l_orario_di_inizio(module, monkeypatch, tmp_path):
    """state.json vecchio (senza incident_dir): la cattura non deve morire."""
    monkeypatch.setattr(module.subprocess, "run", _fake_run([], stdout=_righe(1)))
    directory = tmp_path / "incidents" / DIRECTORY
    directory.mkdir(parents=True)
    state = {"incident_start": NOW.isoformat(), "log_capture": {"example-web-app-1": NOW.isoformat()}}

    module.capture_incident_logs(_config(tmp_path), _services()[:1], state, NOW.replace(minute=31))

    assert (directory / "example-web-app-1.log").exists()


def test_log_max_lines_zero_non_perde_tutto(module, monkeypatch, tmp_path):
    """Un tetto assurdo in config non deve azzerare la cattura in silenzio."""
    monkeypatch.setattr(module.subprocess, "run", _fake_run([], stdout=_righe(3)))
    directory = tmp_path / "incidents" / DIRECTORY
    directory.mkdir(parents=True)
    state = {"incident_start": NOW.isoformat(), "incident_dir": str(directory)}

    module.capture_incident_logs(_config(tmp_path, log_max_lines=0), _services()[:1], state, NOW)

    assert len((directory / "example-web-app-1.log").read_text().splitlines()) >= 1
