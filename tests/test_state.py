"""Test dello stato e delle notifiche: load_state, save_state, send_telegram."""

import json


def test_load_state_con_file_illeggibile(module, tmp_path, monkeypatch):
    """Uno stato corrotto non deve bloccare il container."""
    state_path = tmp_path / "state.json"
    state_path.write_text("{ non e' json")
    monkeypatch.setattr(module, "STATE_PATH", state_path)

    state = module.load_state()

    assert state["mode"] == "monitor"
    assert state["stopped_services"] == []


def test_load_state_con_json_non_dict(module, tmp_path, monkeypatch):
    """Un JSON valido ma non un object (es. una lista) non deve bloccare."""
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps([1, 2, 3]))
    monkeypatch.setattr(module, "STATE_PATH", state_path)

    state = module.load_state()

    assert state["mode"] == "monitor"


def test_load_state_file_assente_usa_i_default(module, tmp_path, monkeypatch):
    monkeypatch.setattr(module, "STATE_PATH", tmp_path / "inesistente.json")

    state = module.load_state()

    assert state["mode"] == "monitor"
    assert state["stopped_services"] == []


def test_load_state_legge_lo_stato_escritto(module, tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"mode": "recovery", "stopped_services": ["example-web"]}))
    monkeypatch.setattr(module, "STATE_PATH", state_path)

    state = module.load_state()

    assert state["mode"] == "recovery"
    assert state["stopped_services"] == ["example-web"]


def test_save_state_dry_run_non_scrive(module, tmp_path, monkeypatch):
    monkeypatch.setattr(module, "DRY_RUN", True)
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(module, "STATE_PATH", state_path)

    assert module.save_state({"mode": "monitor"}) is True

    assert not state_path.exists()


def test_save_state_scrive_il_file(module, tmp_path, monkeypatch):
    monkeypatch.setattr(module, "DRY_RUN", False)
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(module, "STATE_PATH", state_path)

    assert module.save_state({"mode": "monitor", "stopped_services": ["example-web"]}) is True

    assert json.loads(state_path.read_text()) == {"mode": "monitor", "stopped_services": ["example-web"]}


def test_send_telegram_disabilitato_non_invia(module, monkeypatch):
    invii = []
    monkeypatch.setattr(module.requests, "post", lambda *args, **kwargs: invii.append((args, kwargs)))

    module.send_telegram("ciao", {"telegram": {"enabled": False}})

    assert invii == []


def test_send_telegram_dry_run_non_invia(module, monkeypatch):
    monkeypatch.setattr(module, "DRY_RUN", True)
    invii = []
    monkeypatch.setattr(module.requests, "post", lambda *args, **kwargs: invii.append((args, kwargs)))

    module.send_telegram("ciao", {"telegram": {"enabled": True, "bot_token": "T", "chat_id": "C"}})

    assert invii == []


def test_send_telegram_token_placeholder_non_invia(module, monkeypatch):
    invii = []
    monkeypatch.setattr(module.requests, "post", lambda *args, **kwargs: invii.append((args, kwargs)))

    module.send_telegram("ciao", {"telegram": {"enabled": True, "bot_token": "INSERISCI_BOT_TOKEN", "chat_id": "42"}})

    assert invii == []


def test_send_telegram_invia_il_messaggio(module, monkeypatch, http_response):
    monkeypatch.setattr(module, "DRY_RUN", False)
    invii = []
    # Il fake deve restituire una risposta vera: send_telegram chiama
    # raise_for_status() sul valore di ritorno di requests.post.
    monkeypatch.setattr(
        module.requests,
        "post",
        lambda url, json, timeout: invii.append((url, json, timeout)) or http_response({}),
    )

    module.send_telegram("ciao", {"telegram": {"enabled": True, "bot_token": "TOKEN", "chat_id": "42"}})

    assert len(invii) == 1
    url, corpo, timeout = invii[0]
    assert url == "https://api.telegram.org/botTOKEN/sendMessage"
    assert corpo == {"chat_id": "42", "text": "ciao"}
    assert timeout == 10


def test_send_telegram_errore_rete_logga_e_non_crasha(module, monkeypatch, caplog):
    def fake_post(url, json, timeout):
        raise ConnectionError

    monkeypatch.setattr(module.requests, "post", fake_post)

    with caplog.at_level("ERROR", logger="emergency-stop"):
        module.send_telegram("ciao", {"telegram": {"enabled": True, "bot_token": "T", "chat_id": "C"}})

    assert "Errore invio Telegram" in caplog.text


def test_save_state_non_muore_se_il_disco_non_scrive(module, tmp_path, monkeypatch, caplog):
    """Un errore di scrittura non deve uccidere il giro, ma deve dirlo.

    `False` non e' un dettaglio: `_stop_one` usa quel valore per annullare lo
    stop, altrimenti il servizio resterebbe fermo e la finestra di manutenzione
    aperta in Kuma senza che nessuno ricordi di averle aperte.
    """
    from downscaler import state as state_mod

    percorso = tmp_path / "state.json"
    monkeypatch.setattr(module, "STATE_PATH", percorso)

    def fsync_ko(_descrittore):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(state_mod.os, "fsync", fsync_ko)

    assert module.save_state({"mode": "monitor"}) is False

    assert not percorso.exists()
    assert "Stato NON salvato" in caplog.text


def test_lo_stato_non_resta_a_meta(module, tmp_path, monkeypatch):
    """Si scrive su un temporaneo e si rinomina: niente state.json troncato."""
    percorso = tmp_path / "state.json"
    percorso.write_text('{"mode": "monitor", "stopped_services": ["example-web"]}')
    monkeypatch.setattr(module, "STATE_PATH", percorso)

    module.save_state({"mode": "recovery"})

    assert json.loads(percorso.read_text()) == {"mode": "recovery"}
    assert list(tmp_path.iterdir()) == [percorso]  # nessun .tmp lasciato in giro


def test_la_notifica_non_scrive_il_token_nel_log(module, monkeypatch, caplog):
    """`str(e)` di requests contiene l'URL, e l'URL contiene il token del bot."""
    config = {"telegram": {"enabled": True, "bot_token": "123456:SEGRETO", "chat_id": "42"}}

    def post_ko(url, json, timeout):
        messaggio = f"Max retries exceeded with url: {url}"
        raise module.requests.ConnectionError(messaggio)

    monkeypatch.setattr(module.requests, "post", post_ko)

    module.send_telegram("ciao", config)

    assert "Errore invio Telegram" in caplog.text
    assert "SEGRETO" not in caplog.text


def test_save_state_dice_false_se_la_directory_non_si_crea(module, tmp_path, monkeypatch, caplog):
    """Un volume in sola lettura non deve sollevare: deve dire False.

    Con l'eccezione, `_stop_one` non annullava lo stop e la finestra di Kuma
    restava orfana (era successo con /mnt/applicazioni montato `:ro`).
    """
    (tmp_path / "non-una-dir").write_text("sono un file, non una directory")
    monkeypatch.setattr(module, "STATE_PATH", tmp_path / "non-una-dir" / "state.json")

    assert module.save_state({"mode": "monitor"}) is False
    assert "Stato NON salvato" in caplog.text
