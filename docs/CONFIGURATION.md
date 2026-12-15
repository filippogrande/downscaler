# CONFIGURATION — soglie e servizi gestiti

<!-- Tipo: REFERENCE. I fatti: cosa si configura e cosa significa. -->

## Dove vivono le configurazioni

| Cosa | Dove | Riletta |
|---|---|---|
| Soglie, Glances, Telegram, incidenti, Kuma | `config.yaml` | a ogni giro (60s) |
| Servizi gestiti | `services/<nome>.yaml` (nel deploy) / `examples/services/` (nel repo) | a ogni giro |
| Flag `DRY_RUN` | `docker-compose.yml` -> `environment.DRY_RUN` | solo all'avvio |
| Fuso orario | `docker-compose.yml` -> `environment.TZ` (`Europe/Rome`) | solo all'avvio |
| Credenziali Uptime Kuma | `.env` accanto al compose (`KUMA_USERNAME`, `KUMA_PASSWORD`), letto via `env_file` | al riavvio del container (`docker compose up -d`): l'ambiente non cambia a caldo |

Il file `config.yaml` nel repo contiene i placeholder (`INSERISCI_BOT_TOKEN`):
non e' la configurazione reale del server.

## config.yaml

### `glances`

- `url`: URL dell'istanza Glances.

### `monitor`

| Chiave | Significato | Default |
|---|---|---|
| `metric` | `iowait` o `load` (compatibilita', log) | `iowait` |
| `sample_interval_sec` | ogni quanto campionare | `30` |
| `window_sec` | finestra della media mobile | `120` |
| `stop_threshold` | iowait oltre -> ferma un servizio | `80.0` |
| `restart_threshold` | iowait sotto -> puo' riavviare | `60.0` |
| `load_stop_threshold` | load oltre -> ferma un servizio | `6.0` |
| `load_restart_threshold` | load sotto -> puo' riavviare | `4.0` |
| `load_super_threshold` | load oltre -> **super-stop** (2 servizi) | `11.0` |
| `iowait_super_threshold` | iowait oltre -> **super-stop** (2 servizi) | `95.0` |
| `check_interval_sec` | loop di controllo (letto da `entrypoint.sh`) | `60` |

### `recovery`

| Chiave | Significato | Default |
|---|---|---|
| `calm_duration_sec` | calma prima del primo riavvio | `300` |
| `restart_delay_sec` | attesa tra un riavvio e l'altro | `300` |

### `telegram`

- `enabled`: attiva le notifiche.
- `bot_token`, `chat_id`: credenziali del bot.

### `kuma`

Uptime Kuma: quando il downscaler ferma un servizio apre una **finestra di
manutenzione** sui soli monitor elencati in `kuma_monitors` del file di servizio,
e la chiude quando il servizio torna su.

| Chiave | Significato | Default |
|---|---|---|
| `enabled` | apre/chiude le finestre. `false` = nessuna connessione a Kuma | `false` |
| `url` | URL di Kuma, es. `http://10.0.0.5:3001` | vuoto |
| `username` | utente del UI di Kuma (serve un utente, non la API key). **Vuoto = `KUMA_USERNAME`** | vuoto |
| `password` | password. **Vuota = `KUMA_PASSWORD`** | vuoto |
| `timeout_sec` | timeout di connessione e delle chiamate socket.io | `10` |
| `resume_delay_sec` | margine fra `compose start` e riapertura dei monitor (vedi nota sul timing) | `60` |

Le credenziali **non stanno nel repo**: `username` e `password` sono vuoti nel
template e i valori veri stanno nel `.env` accanto al `docker-compose.yml` sul
server (`KUMA_USERNAME` / `KUMA_PASSWORD`). Il compose lo passa al container con
`env_file: .env`; il `.env` e' in `.gitignore` e non va committato. Se una delle
due manca, il downscaler non si connette e lo scrive nel log (`credenziali
mancanti`): nessun tentativo a vuoto.

La API key creata nel UI di Kuma **non** funziona qui: vale solo per `/metrics`.
L'API di scrittura e' socket.io e vuole utente + password (Kuma 2 senza 2FA: con
il 2FA il login scriptato chiederebbe il TOTP a ogni connessione).

**Il timing reale non e' 60s secchi.** Il timer non e' uno `sleep`: `resume_at`
viene scritto nello stato e la riapertura la fa la riconciliazione del primo giro
successivo. Quel giro pero' arriva dopo il `time.sleep(restart_delay_sec)` del
recupero (default 300s) piu' l'intervallo del loop: con i default i monitor
tornano attivi a **~360s** dallo start, non a 60s. `resume_delay_sec` e' il
margine aggiunto dopo il riavvio, non il tempo totale di silenzio.

Se Kuma non risponde, il giro prosegue **senza aprire ne' chiudere niente** e lo
scrive nel log: meglio il rumore di oggi che un alert silenziato.

### `incidents`

| Chiave | Significato | Default |
|---|---|---|
| `enabled` | cattura log e metriche dell'incidente | `true` |
| `dir` | cartella degli snapshot | `/mnt/applicazioni/yml/docker/emergency-stop/incidents` |
| `telegram_report` | report finale via Telegram | `true` |
| `pre_incident_min` | minuti PRIMA dell'inizio da catturare | `10` |
| `pre_incident_lines` | se in quella finestra non c'e' nulla: ultime N righe | `10` |
| `log_max_lines` | tetto righe per container a ogni giro di cattura | `2000` |

### `retention`

| Chiave | Significato | Default |
|---|---|---|
| `enabled` | pulizia automatica dei log | `true` |
| `log_days` | `emergency-stop-YYYY-MM-DD.log` piu' vecchi di N giorni | `30` |
| `incident_days` | cartelle `incidents/<timestamp>` piu' vecchie di N giorni | `30` |
| `max_total_mb` | tetto complessivo in MB; oltre, spariscono prima i piu' vecchi (`0` = nessun tetto) | `2048` |

La retention gira a ogni giro del loop (60s) e si basa sulla **data nel nome**
dei file e delle cartelle, non sul mtime. In `DRY_RUN` non cancella: elenca
solo cosa toglierebbe. Non tocca mai il log del giorno in scrittura ne' la
cartella dell'incidente in corso, nemmeno quando applica il tetto di spazio.

Le chiavi assenti in un config vecchio prendono i `DEFAULTS` di
`downscaler/config.py`: un config scritto da una versione precedente non fa
crashare il container.

## File di servizio

Un file per servizio in `services/<nome>.yaml`:

```yaml
name: example-web
compose_dir: /mnt/applicazioni/yml/docker/example-web
compose_file: docker-compose.yml
service_name:
  - example-web-app-1
kuma_monitors:
  - example-web
can_stop: true
can_restart: true
one_shot: false
priority: 60
note: "servizio applicativo normale; i monitor in Kuma vanno silenziati durante lo stop"
```

| Campo | Significato | Default |
|---|---|---|
| `name` | nome del servizio. Deve corrispondere al **nome esatto** del container | obbligatorio |
| `compose_dir` | directory del compose (path assoluto dell'host) | obbligatorio |
| `compose_file` | nome del compose | `docker-compose.yml` |
| `service_name` | container da considerare (uno o piu') | `name` |
| `can_stop` | il downscaler puo' fermarlo | `true` |
| `can_restart` | il downscaler puo' riaccenderlo | `true` |
| `one_shot` | batch da cron, nessun container residente | `false` |
| `priority` | ordine di stop (piu' basso = fermato prima) | `100` |
| `kuma_monitors` | nomi **esatti** dei monitor Uptime Kuma da silenziare quando il servizio si ferma | vuoto (mai toccato) |
| `note` | libera, documenta la scelta | vuota |

### Regole sui campi

- **`priority` decide l'ordine di stop, non l'importanza.** Piu' basso = fermato
  per primo. Il ripristino avviene in ordine inverso.
- **`can_stop: false` esclude un servizio**, qualunque priority abbia.
- **`can_stop` e `can_restart` sono separati:**
  - `can_stop: false` -> non lo tira giu', ma l'health-check puo' riaccenderlo;
  - `can_restart: false` -> puo' tirarlo giu', ma l'health-check non lo riaccende.
    Resta fermo fino a un intervento manuale: quando esce dalla coda del
    recupero i suoi monitor tornano a notificare (e' voluto: un servizio che il
    downscaler non puo' riaccendere deve farsi vedere, non restare muto).
  - Un solo `enabled: false` creerebbe un buco: il servizio finirebbe in
    `stopped_services` e non verrebbe mai piu' riacceso.
- **`one_shot`** e' per i servizi da cron (es. `example-batch`, `example-cleanup`): non hanno un
  container residente, quindi l'health-check non deve riavviarli ogni 60s.

### `kuma_monitors`

- **Solo mappatura esplicita.** Senza il campo il servizio non viene mai
  toccato: i `can_stop: false` restano fuori per default, senza doverlo
  ricordare. Non si deduce il servizio dal nome del container ne' dall'URL del
  monitor: un rename silenzierebbe il monitor sbagliato.
- **I nomi sono quelli esatti del monitor in Kuma.** Un nome che non esiste e'
  un errore nel log e quel monitor non viene silenziato (la finestra non si
  apre se non c'e' nessun id valido). Due monitor con lo stesso nome non si
  silenziano: e' ambiguo.
- **Ordine:** la finestra si apre PRIMA di `compose stop`. Se lo stop fallisce
  si richiude subito, perche' il servizio e' ancora su e deve notificare.
- **Riavvio:** `compose start` -> attesa `kuma.resume_delay_sec` (60s) ->
  riapertura dei monitor al primo giro che trova la scadenza passata. Se lo
  start fallisce non si aspetta: e' giu' davvero e l'alert deve partire.
- **Nessuna pausa di monitor:** il downscaler non chiama mai `pause_monitor` /
  `resume_monitor`. Una pausa messa a mano resta com'e'.
- **Una finestra per incidente:** contiene i monitor di tutti i servizi fermati,
  si restringe man mano che tornano su e viene cancellata quando resta vuota.

## Servizi esclusi

I servizi non in `services/` non vengono toccati. Restano esclusi:

- **il task tracker** — sempre su per preferenza
- **il database condiviso** — serve a piu' servizi, deve restare su
- **`emergency-stop` e il suo agente** — non si spengono da soli
- **`docker`/`images`/`scripts`/`services.json` e simili** — nessun container attivo o non servizi applicativi

**Servizi con piu' container nello stesso compose** (es. `example-reader` con sfw,
nsfw e vpn) vanno giu' insieme: il match resta esatto sul singolo container.
