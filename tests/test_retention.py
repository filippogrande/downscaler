"""Test della retention: eta' di log e incidenti, tetto di spazio, dry-run."""

from datetime import datetime, timedelta, timezone

NOW = datetime(2026, 11, 30, 0, 5, 0, tzinfo=timezone.utc)


def _config(tmp_path, **retention):
    base = {"enabled": True, "log_days": 30, "incident_days": 30, "max_total_mb": 0}
    base.update(retention)
    return {"retention": base, "incidents": {"dir": str(tmp_path / "incidents")}}


def _log_file(tmp_path, days_ago):
    path = tmp_path / f"emergency-stop-{(NOW - timedelta(days=days_ago)).date().isoformat()}.log"
    path.write_text("x" * 100)
    return path


def test_cleanup_cancella_i_log_vecchi_e_tiene_i_recenti(module, tmp_path, monkeypatch):
    monkeypatch.setattr(module.config_mod, "LOG_DIR", tmp_path)
    vecchio = _log_file(tmp_path, 40)
    recente = _log_file(tmp_path, 3)

    removed = module.retention.cleanup(_config(tmp_path), NOW)

    assert removed == [vecchio]
    assert not vecchio.exists()
    assert recente.exists()


def test_cleanup_cancella_le_cartelle_incidente_vecchie(module, tmp_path, monkeypatch):
    monkeypatch.setattr(module.config_mod, "LOG_DIR", tmp_path / "logs")
    incidents = tmp_path / "incidents"
    vecchia = incidents / "2026-10-01_03-00-00"
    recente = incidents / "2026-11-29_03-00-00"
    (vecchia).mkdir(parents=True)
    (vecchia / "example-web.log").write_text("x")
    recente.mkdir()

    removed = module.retention.cleanup(_config(tmp_path), NOW)

    assert removed == [vecchia]
    assert not vecchia.exists()
    assert recente.exists()


def test_cleanup_ignora_i_nomi_senza_data(module, tmp_path, monkeypatch):
    """Un file o una cartella senza data nel nome non si tocca mai."""
    monkeypatch.setattr(module.config_mod, "LOG_DIR", tmp_path)
    nota = tmp_path / "nota.txt"
    nota.write_text("x")
    incidents = tmp_path / "incidents"
    manuale = incidents / "manuale"
    manuale.mkdir(parents=True)

    assert module.retention.cleanup(_config(tmp_path), NOW) == []
    assert nota.exists()
    assert manuale.exists()


def test_cleanup_rispetta_il_tetto_di_spazio(module, tmp_path, monkeypatch):
    """Oltre il tetto si cancellano i piu' vecchi, anche se sotto i 30 giorni."""
    monkeypatch.setattr(module.config_mod, "LOG_DIR", tmp_path)
    vecchi = [_log_file(tmp_path, days) for days in (5, 4, 3)]
    for path in vecchi:
        path.write_text("x" * (700 * 1024))

    removed = module.retention.cleanup(_config(tmp_path, max_total_mb=1), NOW)

    assert sorted(removed) == sorted(vecchi[:2])
    assert vecchi[2].exists()


def test_cleanup_in_dry_run_non_cancella(module, tmp_path, monkeypatch):
    monkeypatch.setattr(module.config_mod, "LOG_DIR", tmp_path)
    vecchio = _log_file(tmp_path, 40)

    removed = module.retention.cleanup(_config(tmp_path), NOW, dry_run=True)

    assert removed == [vecchio]
    assert vecchio.exists()


def test_cleanup_disabilitato_non_fa_nulla(module, tmp_path, monkeypatch):
    monkeypatch.setattr(module.config_mod, "LOG_DIR", tmp_path)
    vecchio = _log_file(tmp_path, 40)

    assert module.retention.cleanup(_config(tmp_path, enabled=False), NOW) == []
    assert vecchio.exists()


def test_cleanup_non_tocca_i_path_attivi(module, tmp_path, monkeypatch):
    """Il log del giorno e la cartella dell'incidente aperto non sono candidati del tetto."""
    monkeypatch.setattr(module.config_mod, "LOG_DIR", tmp_path)
    attivo = _log_file(tmp_path, 0)
    attivo.write_text("x" * (700 * 1024))
    vecchio = _log_file(tmp_path, 3)
    vecchio.write_text("x" * (1500 * 1024))
    incidents = tmp_path / "incidents"
    incorso = incidents / "2026-11-30_00-01-00"
    incorso.mkdir(parents=True)
    (incorso / "example-web.log").write_text("x" * (700 * 1024))

    config = _config(tmp_path, max_total_mb=1)
    removed = module.retention.cleanup(config, NOW, keep=(attivo, incorso))

    assert attivo.exists()
    assert incorso.exists()
    # il tetto si applica solo a quello che resta: il log di 3 giorni sparisce
    assert removed == [vecchio]


def test_cleanup_non_cancella_un_file_che_sembra_una_cartella(module, tmp_path, monkeypatch):
    """Il match e' sul nome: ma solo le DIRECTORY sono candidate come incidenti."""
    monkeypatch.setattr(module.config_mod, "LOG_DIR", tmp_path / "logs")
    incidents = tmp_path / "incidents"
    incidents.mkdir()
    finto = incidents / "2026-10-01_03-00-00"
    finto.write_text("non sono una cartella")

    assert module.retention.cleanup(_config(tmp_path), NOW) == []
    assert finto.exists()


def test_tetto_conta_anche_i_file_protetti(module, tmp_path, monkeypatch):
    """Il tetto e' sullo spazio occupato: il file protetto conta, ma non si tocca."""
    monkeypatch.setattr(module.config_mod, "LOG_DIR", tmp_path)
    protetto = _log_file(tmp_path, 0)
    protetto.write_text("x" * (900 * 1024))
    vecchio = _log_file(tmp_path, 3)
    vecchio.write_text("x" * (400 * 1024))

    removed = module.retention.cleanup(_config(tmp_path, max_total_mb=1), NOW, keep=(protetto,))

    assert removed == [vecchio]
    assert protetto.exists()


def test_tetto_sforato_dai_protetti_lo_dichiara(module, tmp_path, monkeypatch, caplog):
    """Se i protetti da soli sforano il tetto, non si cancella nulla e lo si dice."""
    monkeypatch.setattr(module.config_mod, "LOG_DIR", tmp_path)
    protetto = _log_file(tmp_path, 0)
    protetto.write_text("x" * (1200 * 1024))

    with caplog.at_level("WARNING", logger="emergency-stop"):
        removed = module.retention.cleanup(_config(tmp_path, max_total_mb=1), NOW, keep=(protetto,))

    assert removed == []
    assert protetto.exists()
    assert "non sono cancellabili" in caplog.text
