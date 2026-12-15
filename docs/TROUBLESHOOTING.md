# TROUBLESHOOTING — problemi noti e sintomi

<!-- Tipo: HOW-TO. Un sintomo, la causa, la verifica. -->

## Il container parte in restart loop

**Sintomo**: log con traceback, il container riparte continuamente.

**Cause verificate**:

1. **`docker-cli` mancante** — `FileNotFoundError: 'docker'`. Il Dockerfile deve
   fare `apk add docker-cli`. Verifica: `docker run --rm --entrypoint python3
   downscaler -c "import shutil; print(shutil.which('docker'))"`.
2. **`docker-cli-compose` mancante** — con solo `docker-cli`, `docker compose -f ...`
   fallisce con `unknown shorthand flag: 'f' in -f` perche' docker interpreta
   `compose` come un comando suo. Serve anche `docker-cli-compose`.
3. **`ModuleNotFoundError: downscaler`** — il Dockerfile ha copiato i moduli in
   `/app/` invece di `/app/downscaler/`. `COPY downscaler/ ./` copia solo i
   **contenuti**: serve `COPY downscaler /app/downscaler`.

La CI verifica il punto 3 con lo step "Docker image imports downscaler".

## Tutte le `compose_dir` risultano inesistenti

**Sintomo**: `--validate` segnala ogni servizio con compose_dir inesistente.

**Causa**: i `compose_dir` nei file di servizio sono path **assoluti dell'host**;
il compose deve montare `/mnt/applicazioni`. Senza il mount il container non li
vede.

## Il log del downscaler non si scrive (o e' sparito)

**Sintomo**: `logs/` vuota sull'host, o nessun file del giorno.

**Cause verificate**:

1. **Il compose monta ancora il vecchio file** `/var/log/emergency-stop.log`:
   il codice scrive in `/app/logs/emergency-stop-YYYY-MM-DD.log`, quindi il
   file montato resta vuoto. Il mount deve essere la directory: `./logs:/app/logs`.
2. **`logs/` non esiste sull'host**: Docker crea la directory al volo come root,
   ma se il path e' un file (es. il vecchio `logs` creato per errore) il mount
   fallisce. `mkdir -p logs` nella cartella di deploy.
3. **Directory non scrivibile**: `config.py` degrada a stdout e lo scrive su
   stderr (`ATTENZIONE: impossibile scrivere il log su ...`). Il container gira
   come root, quindi succede solo con mount esotici.

Il log resta comunque su `docker logs emergency-stop` (stdout).

## Le metriche non si leggono

**Sintomo**: il giro viene saltato con un errore in log.

- L'API Glances puo' essere `/api/5/` o `/api/4/`; `/api/3/` risponde `404`.
  `_read_glances_field()` prova 5, 4 e 3.
- `iowait` e' in `/api/<ver>/cpu`, non nel plugin `system`.
- **Non usare `0.0` come valore mancante**: significherebbe "tutto ok" e impedirebbe
  lo stop proprio quando serve. Il codice salta il giro.
- Con le metriche non leggibili la cattura dei log continua comunque (viene
  prima del campionamento), ma la decisione di stop/restart e' sospesa.

## I log di un servizio fermato spariscono

**Sintomo**: nel log `docker logs <container>` di un servizio appena fermato
dal downscaler non c'e' piu' niente, o l'incidente ha i log solo da dopo.

**Causa**: il servizio e' stato fermato con `docker compose down`, che
**distrugge** il container (e il suo json-file). Il downscaler usa `stop`
(apposta) e `start` (riaccende lo stesso container) proprio per questo: se
vedi un container con un ID nuovo dopo un incidente, e' passato dal ripiego
`up -d` (il container era stato rimosso o l'immagine cancellata) e il suo log
riparte da zero. Il caso e' nel log del downscaler:
`` `compose start` fallito ... provo `up -d` ``.

## La retention non cancella niente

**Verifiche in ordine**:

1. `DRY_RUN=true`? In dry-run la retention elenca soltanto
   (`Retention [dry-run]: rimuoverei ...`).
2. `retention.enabled` e' `true` in `config.yaml`?
3. Il nome contiene una data? Solo `emergency-stop-YYYY-MM-DD.log` e
   `incidents/YYYY-MM-DD_HH-MM-SS/` sono candidati: un file rinominato a mano
   senza data non viene mai toccato (voluto).
4. Il totale e' sotto `max_total_mb`? Il tetto cancella solo cio' che eccede,
   e non tocca mai il log del giorno ne' la cartella dell'incidente in corso.
5. La soglia e' in giorni interi: un file di 29 giorni e 23 ore resta.

Se il log riporta `restano ... su un tetto di ... non sono cancellabili`, il
tetto e' sforato dai file protetti: e' il comportamento voluto (meglio quello
che perdere la cattura in corso).

## I file dell'incidente si fermano prima della fine

**Sintomo**: dentro `incidents/<timestamp>/` le righe finiscono a meta'
incidente, o un container ha solo la finestra iniziale.

- Il marker di cattura e' **per container** (`log_capture` in `state.json`): un
  container che non risponde non avanza, e viene riletto appena il daemon torna.
- Se in un giro ci sono piu' di `log_max_lines` righe, si scrivono le prime e il
  resto arriva al giro successivo (nel log: `N righe in questo giro, il resto al
  prossimo`).
- Una riga `[cattura fallita: ...]` dice che `docker logs` non ha risposto: il
  motivo e' li' e quel tratto viene riletto.

## Un incidente ha due cartelle con timestamp diversi

Non deve succedere: la cartella e' una sola, scelta all'apertura e salvata in
`state.json` (`incident_dir`), e la chiusura scrive nella stessa. Se ne trovi
due, lo stato non e' stato salvato tra un giro e l'altro: controlla che il
volume `state` sia montato e scrivibile. Una cartella con suffisso (`..._2`)
e' invece voluta: due incidenti hanno lo stesso orario al ritorno all'ora
solare, e il secondo non deve sovrascrivere il primo.

## Un incidente si chiude senza aver fermato niente

Succede quando nessuno stop va a buon fine (docker che risponde con errore, o
container ancora attivo dopo lo stop): i nomi finiscono in `failed_stops`,
`_stop_candidates` resta vuoto e, appena le metriche rientrano, l'incidente
viene chiuso con `servizi fermati: 0`. E' voluto: senza quella chiusura
`incident_start` resterebbe valorizzato per sempre e la cattura dei log
continuerebbe a ogni giro. Il perche' degli stop falliti e' nel log del
downscaler (`Errore stop ...` / `ancora attivo dopo stop`).

## Il recovery non riavvia niente

**Verifiche in ordine**:

1. Le metriche sono **entrambe** sotto soglia (il riavvio richiede entrambe).
2. Sono passati 5 minuti di calma (`recovery.calm_duration_sec`).
3. I servizi fermati non hanno `can_restart: false`.
4. Se le metriche risalgono sopra la soglia di stop, il sistema torna in `monitor`:
   e' il comportamento voluto.

## Il downscaler riaccende un servizio spento a mano

E' il comportamento voluto (health-check). Per lavorare sul servizio:
`docker compose stop emergency-stop`.

## `example-batch` risulta in esecuzione per colpa di `example-batch-anime`

Il confronto dei nomi container e' **esatto**, non per sottostringa. Se vedi
questo sintoma e' tornato il bug: controlla `running_containers()`.

Nota: `example-indexer` e `example-indexer_flaresolverr` sono nello STESSO compose, quindi
`stop` li ferma insieme (voluto). Il matching resta esatto: flaresolverr non si
ferma da solo.

## Un log di allarme solleva `ValueError`

**Sintomo**: `{v:.1f if v ...}` nei log.

Un selettore di formato non puo' contenere una condizione. La regola e' in
`fmt_metric()`: la condizione sta fuori, il formato dentro.

## Lo stato in `state.json` e' parziale

Uno stato scritto da una versione precedente (o in dry-run) puo' non avere tutte
le chiavi. `_normalize_state()` le completa; senza quel completamento il primo
accesso solleva `KeyError` e il container va in loop.

## `KeyError: 'load_stop_threshold'` all'avvio

Il config locale non aveva le chiavi aggiunte dopo. `_merge_defaults()` le
aggiunge dai `DEFAULTS`: aggiorna `config.yaml` o lascia fare ai default.

## Uptime Kuma: "non raggiungibile", finestre che restano aperte

**Sintomo**: nel log `Uptime Kuma non raggiungibile: ... - proseguo senza finestre
di manutenzione`, e i servizi fermati restano monitorati (notifiche come prima).

**Cause**: URL sbagliato, Kuma spento, utente/password errati, 2FA attivo
(con il 2FA il login scriptato non passa), oppure `kuma.enabled: false`.
Se il messaggio e' `credenziali mancanti`, `KUMA_USERNAME` o `KUMA_PASSWORD` non
sono arrivate al container: il downscaler non tenta nemmeno la connessione.
La API key del UI non serve: vale solo per `/metrics`. Il downscaler **non**
interrompe il giro: meglio il rumore di oggi che un alert silenziato.

**Sintomo**: una finestra di manutenzione resta aperta nella UI con i servizi
gia' su.

**Verifica**: `state.json` -> `kuma.maintenance_id` e `kuma.pending`. Se
`pending` e' vuoto la riconciliazione la chiude al giro successivo (max 60s).
Se resta, la causa e' quasi sempre Kuma irraggiungibile: lo stato non viene
riscritto apposta, cosi' il giro dopo riprova invece di perdere traccia della
finestra. Cancellarla a mano dalla UI e' sicuro: il downscaler la dimentica e lo
scrive nel log (`non esiste piu' (cancellata a mano?)`).

**Sintomo**: `il monitor 'X' di <servizio> non esiste`.

E' un errore di `kuma_monitors`, non del codice: il nome deve essere **esatto**
come in Kuma. Nessun monitor viene indovinato dal nome del container.
