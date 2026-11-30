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
    (vecchia / "radarr.log").write_text("x")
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
