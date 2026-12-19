# ARCHITECTURE — come funziona

<!-- Tipo: EXPLANATION. Come funziona e perche'. La mappa dei file e' in REFERENCE.md. -->

## Che cos'e'

Emergency Stop e' un paracadute per il home-lab: un processo che gira in un
container e, quando il server soffre, spegne i servizi non critici in ordine di
priorita' per ridurre il carico, poi li riaccende gradualmente.

Il container monta il socket Docker dell'host: per spegnere un servizio esegue
`docker compose -f <compose_dir>/<compose_file> stop`, per riaccenderlo `start`.

`stop` e NON `down`: `down` distrugge il container e con lui il suo log
(json-file), che serve per la cattura dell'incidente. Solo se `start` fallisce
(container rimosso a mano, immagine cancellata da un prune) si ripiega su
`up -d`: il container viene ricreato e il suo log riparte da zero, e il caso
resta scritto nel log del downscaler.

## Componenti

| Componente | Ruolo |
|---|---|
| `emergency-stop.py` | entry point: `main()`, parsing degli argomenti, wrapper iniettati |
| `downscaler/config.py` | path, `DEFAULTS`, `STATE_DEFAULTS`, logging, `DRY_RUN` |
| `downscaler/services.py` | lettura e validazione dei file di servizio |
| `downscaler/monitoring.py` | metriche, media mobile, macchina a stati, decisioni |
| `downscaler/docker_ops.py` | comandi `docker` / `docker compose` |
| `downscaler/state.py` | `state.json` e notifiche Telegram |
| `downscaler/incidents.py` | cattura dei log dell'incidente, metriche, summary, report |
| `downscaler/retention.py` | cancellazione di log e incidenti oltre le soglie |
| `downscaler/kuma.py` | finestre di manutenzione Uptime Kuma dei servizi fermati |
| `entrypoint.sh` | avvio del container: corsa singola o loop infinito |

La logica vera vive in `downscaler/`: l'entry point contiene `main()` e i wrapper
che risolvono i nomi nel suo namespace, cosi' i test possono patcharli.

## Flusso di un giro

1. **Retention**: cancella log e cartelle d'incidente oltre le soglie (in
   dry-run elenca soltanto). Gira anche quando le metriche non si leggono.
2. **Health check**: ogni 60s riavvia i servizi residenti non spenti dal sistema
   (salta gli `one_shot` e quelli con `can_restart: false`).
3. **Riconciliazione Kuma**: chiude le finestre di manutenzione scadute o rimaste
   orfane. Sta PRIMA delle metriche: deve girare anche quando Glances non
   risponde, che e' proprio il caso in cui il server e' sotto stress.
4. **Cattura dell'incidente**: se un incidente e' aperto, appende ai file le
   righe nuove. Viene PRIMA del campionamento: se Glances non risponde il giro
   finisce qui sotto, e la cattura non deve fermarsi proprio quando il server
   e' sotto stress.
5. **Campionamento**: legge iowait e load da Glances; se nessuna e' leggibile il
   giro viene **saltato** (non si decide nulla: usare `0.0` significherebbe "tutto ok").
6. **Media mobile**: i campioni sono accumulati in una finestra (`window_sec`,
   default 2 min) e la media aggiorna lo stato.
7. **Decisione**: `handle_monitor()` se lo stato e' `monitor`, `handle_recovery()`
   se e' `recovery`.
8. **Salvataggio**: lo stato aggiornato e' scritto in `state.json` (mai in dry-run).

## Macchina a stati

Due soli stati, in `state.json` sotto la chiave `mode`:

- **monitor** — tutto normale. Sopra soglia: apre un incidente, ferma i candidati.
  Tornato sotto soglia con dei servizi fermati: passa a `recovery`.
- **recovery** — 5 minuti di calma (con entrambe le medie sotto soglia), poi
  riavvia un servizio alla volta, aspettando `restart_delay_sec` tra l'uno e
  l'altro. Se le metriche risalgono sopra la soglia di stop, torna in `monitor`.

## Isteresi

- **Stop**: basta che **una** delle due metriche superi la sua soglia.
- **Riavvio**: servono **entrambe** sotto soglia.

Con le soglie di default un load sostenuto (backup, transcode, `docker system prune`)
ferma i servizi non critici anche se la CPU e' ferma: e' il caso d'uso del load.

## Super-stop

Se una metrica supera la soglia critica (`load_super_threshold`, `iowait_super_threshold`)
il giro ferma **due** servizi invece di uno. Serve quando un carico improvviso
non da' tempo ad agire.

## Incidenti

Ogni incidente produce UNA cartella, con la data d'inizio nel nome:

```
incidents/2026-10-17_22-30-15/
  ├── example-web-app-1.log   <- log del container: pre-incidente + tutto l'incidente
  ├── example-batch.log
  ├── metrics.json          <- lista dei campioni (inizio e fine) di iowait/load
  └── summary.txt           <- durata, servizi fermati, container catturati
```

- **Inizio** (`collect_incident_snapshot(..., "start")`): crea la cartella e
  scrive le metriche del momento. NON scarica i log: in emergenza il primo stop
  non deve aspettare la diagnosi. La cartella scelta viene salvata in
  `state.json` (`incident_dir`), cosi' la chiusura scrive nella stessa.
- **Finestra pre-incidente** (`... "pre"`, subito dopo il primo tentativo di
  stop): per ogni container gli ultimi `pre_incident_min` minuti (default 10),
  troncati alle ultime `log_max_lines` righe. Se nella finestra il container
  non ha scritto nulla, salva la coda di `pre_incident_lines` righe (default 10).
  I log restano disponibili perche' i servizi si fermano con `stop`, non `down`.
- **Durante** (`capture_incident_logs`): a ogni giro appende solo le righe
  successive al marker di QUEL container (`state.json`, chiave `log_capture`),
  al massimo `log_max_lines` righe per container per giro. Il marker e' per
  container perche' ogni giro e' un processo nuovo e un container lento non
  deve far perdere le righe degli altri.
- **Troncamento**: oltre il tetto si tengono le PRIME N righe del giro e il
  marker si sposta sull'ultima riga scritta: la coda arriva al giro successivo,
  quindi non si perde niente (al massimo una riga ripetuta).
- **Timestamp**: ogni riga ha il timestamp di docker (`--timestamps`), che e'
  **UTC** (RFC 3339, es. `2026-10-17T20:30:15.123456789Z`) mentre nomi delle
  cartelle e log del downscaler sono in ora locale: per correlare serve
  convertire (in Italia +1 o +2 ore).
- **Fine**: ultima passata e chiusura, poi la cattura si ferma e i marker sono
  azzerati. Se nessun servizio e' stato fermato, l'incidente si chiude lo stesso
  appena le metriche rientrano: altrimenti resterebbe aperto per sempre.
- **Non si salva lo storico**: solo la finestra attorno all'incidente. Salvare
  tutto vorrebbe dire riempire il disco con un servizio in loop di errori.
- **Cattura fallita**: se `docker logs` non risponde, il file dell'incidente
  contiene la riga `[cattura fallita: ...]` (una volta sola per container): il
  marker non avanza, quindi al giro buono quel tratto viene riletto.
- **Report Telegram**: alla fine dell'incidente.

## Uptime Kuma: silenziare solo cio' che si spegne

Su ~50 servizi il downscaler ne ferma 10-15: **tutti gli altri devono continuare
a monitorare**. Se il downscaler lavora il server e' sotto stress, quindi i
servizi che stanno su 24h possono cadere davvero e devono notificare: niente
silenziamento globale, niente finestra "di incidente" larga.

Per questo il silenziamento e' una **finestra di manutenzione** (non una pausa
del monitor): la pausa la mette anche l'utente a mano e il downscaler non puo'
distinguere le due. La finestra invece la crea lui e il suo id sta in
`state.json` (`kuma.maintenance_id`), quindi la riconciliazione sa cosa ha aperto
e non tocca nient'altro. `pause_monitor` / `resume_monitor` non si chiamano mai.

- **Chi viene silenziato**: solo i monitor elencati in `kuma_monitors` nel file
  di servizio. Chi non ha il campo non viene mai toccato, quindi i
  `can_stop: false` restano fuori per default.
- **Ordine**: apri la finestra -> `compose stop`. Se lo stop fallisce la finestra
  si richiude subito. Aperta dopo lo stop, il check di Kuma puo' cadere nel
  mezzo e notificare un guasto che stiamo gestendo.
- **Riavvio**: `compose start` -> `kuma.resume_delay_sec` (60s) -> riapertura dei
  monitor. Il timer **non e' uno sleep**: ogni giro del loop e' un processo
  nuovo, quindi la scadenza va nello stato (`kuma.pending[<servizio>].resume_at`)
  e la chiusura la fa la riconciliazione del giro che la trova scaduta.
  Se lo start fallisce non si aspetta: il servizio e' giu', l'alert deve partire.
- **Una finestra per incidente**: contiene i monitor di tutti i servizi fermati e
  si restringe quando uno torna su (i suoi monitor escono dalla finestra). Quando
  resta vuota viene messa in pausa e cancellata.
- **Regola unica della riconciliazione**: nessun monitor silenziato senza un
  servizio fermo dal downscaler. Una finestra che non risulta aperta da lui
  (`maintenance_id` assente nello stato) non viene toccata. Se l'utente cancella
  la finestra dalla UI, il downscaler la dimentica (i monitor sono gia' attivi).
- **Kuma irraggiungibile**: si logga e si prosegue senza aprire ne' chiudere
  niente. Lo stato non viene riscritto, quindi il giro successivo riprova. Il
  caso peggiore e' il rumore di oggi, mai il silenzio di un alert.
- **Scritture**: solo socket.io via `uptime-kuma-api2` (pinnata in
  `requirements.txt`), utente + password; la API key del UI vale solo per
  `/metrics`. Mai nel SQLite di Kuma, nessuna modifica al suo codice.
- **Credenziali**: `username` e `password` restano vuoti in `config.yaml` e si
  leggono da `KUMA_USERNAME` / `KUMA_PASSWORD`. Il container non eredita
  l'ambiente dell'host: le variabili arrivano dal `.env` accanto al compose
  (`env_file: .env`), che e' in `.gitignore`. Un template committato non deve
  contenere ne' l'una ne' l'altro; se mancano, non si apre nessuna connessione
  (`credenziali mancanti` nel log).

## Log del downscaler

Un file per giorno in `/app/logs` (`emergency-stop-YYYY-MM-DD.log`), montato
dall'host come directory (`./logs`). Con il bind su un singolo file, ruotare
significherebbe rinominare il file montato: resta agganciato all'inode vecchio
e le scritture successive finiscono dentro il container, invisibili sull'host.

Il container ha `TZ=Europe/Rome` (e `tzdata` nell'immagine): nomi dei file e
orari del downscaler sono in ora locale. I timestamp dentro i `.log` degli
incidenti sono quelli di docker, quindi in UTC.

## Retention

`downscaler/retention.py` gira a ogni giro del loop e cancella:

- `emergency-stop-YYYY-MM-DD.log` piu' vecchi di `retention.log_days` (30);
- cartelle `incidents/YYYY-MM-DD_HH-MM-SS/` piu' vecchie di `retention.incident_days` (30);
- se il totale supera `retention.max_total_mb` (2048) i piu' vecchi spariscono
  anche sotto i 30 giorni.

Due cose non sono **mai** candidate, nemmeno dal tetto di spazio: il log del
giorno in scrittura (cancellarlo mentre il FileHandler lo tiene aperto
lascerebbe le scritture su un inode senza nome) e la cartella dell'incidente in
corso (si perderebbe la cattura per il resto dell'incidente). Sono esclusi
esplicitamente da `cleanup(..., keep=...)`.

Il tetto vale sullo spazio **occupato**: i protetti contano nel totale, ma non
si toccano. Se da soli sforano il tetto non si cancella altro e il log lo dice
(`... non sono cancellabili`): meglio un tetto sforato e dichiarato che una
cattura persa.

La data si legge dal **nome**, non dal mtime: un file toccato oggi non deve
sembrare nuovo, e un incidente lungo non deve sembrare recente per il mtime
della cartella. L'operazione e' idempotente e costa uno `stat()` per elemento
piu' una scansione non ricorsiva delle cartelle: la pulizia del giorno e' fatta
al primo controllo dopo mezzanotte. In `DRY_RUN` non cancella niente, elenca
soltanto cosa toglierebbe.

## Metriche Glances

L'API Glances puo' essere `/api/5/` o `/api/4/`; `/api/3/` risponde
`404 {"detail":"Not Found"}`. Il plugin `system` non espone le metriche.

- `iowait` -> `GET /api/<ver>/cpu`, campo `iowait`
- `load`   -> `GET /api/<ver>/load`, campo `min1`

`_read_glances_field()` prova nell'ordine `/api/5`, `/api/4`, `/api/3` e usa la
prima che risponde con il campo. Il `404` di una versione non supportata (es.
`/api/5` su Glances 4) e' l'esito atteso della sonda di fallback e finisce a
`DEBUG`, non come `WARNING`; gli altri errori HTTP restano `WARNING`.

## Deploy

- L'immagine la builda Forgejo Actions a ogni merge su `main`
  (`.forgejo/workflows/release.yml`); il compose fa solo **pull** da Docker Hub.
  Nessun build locale.
- `docker-compose.yml` ha valori letterali per cio' che non e' segreto: niente
  `${...}`, niente `build:`.
- Le variabili che sono segreti (`KUMA_USERNAME`, `KUMA_PASSWORD`, ...) stanno
  nel `.env` accanto al compose, che il container legge con `env_file: .env`;
  il `.env` e' in `.gitignore` e non si committa. Il container non eredita
  l'ambiente dell'host: senza `env_file` quelle variabili non arrivano.
- `DRY_RUN: "true"` scritto letteralmente: il container gira, legge la metrica,
  stampa cosa farebbe e **non spegne niente**.
- `config.yaml` e `services/` sono riletti a ogni giro (60s): modificarli non
  richiede restart. Per cambiare `DRY_RUN` o il `.env` serve `docker compose up -d`.
- Sul master il servizio gira come container + timer systemd (`OnUnitActiveSec=1min`).

## Sicurezza

- **Socket Docker**: il container monta `/var/run/docker.sock:rw` per eseguire
  `docker compose`. E' un accesso equivalente a root al daemon: voluto per
  spegnere gli altri servizi, va dichiarato come tale.
- **Segreti**: nessun segreto nel repo. `config.yaml` contiene placeholder
  (`INSERISCI_BOT_TOKEN`); i valori veri stanno nel `.env` del server, che e'
  gitignored. `tests/test_credenziali_kuma.py` fallisce se qualcuno ricommitta
  credenziali.
- **Dipendenze**: `requirements.txt` usa `>=` o `==` con versioni minime esplicite.
- **Confronto nomi container**: esatto, non per sottostringa: `example-batch` non deve
  mai risultare in esecuzione per colpa di `example-batch-anime`.
