# OPERATIONS — operazioni ricorrenti

<!-- Tipo: HOW-TO. I passi per un obiettivo concreto. -->

## Validare la configurazione senza toccare nulla

```bash
# valida config, compose, nomi container, Glances — non tocca nulla
docker run --rm \
  -v "$PWD/config.yaml:/app/config.yaml:ro" \
  -v "$PWD/services:/app/services:ro" \
  -e DRY_RUN=true \
  filippogrande/downscaler:latest --validate

# senza Docker (solo file e nomi)
docker run --rm \
  -v "$PWD/config.yaml:/app/config.yaml:ro" \
  -v "$PWD/services:/app/services:ro" \
  filippogrande/downscaler:latest --validate --selftest
```

`--selftest` controlla solo che i path esistano: non serve il socket Docker.

## Provare cosa farebbe senza spegnere nulla

```bash
docker run --rm \
  -v /var/run/docker.sock:/var/run/docker.sock:rw \
  -v "$PWD/config.yaml:/app/config.yaml:ro" \
  -v "$PWD/services:/app/services:ro" \
  filippogrande/downscaler:latest --dry-run
```

`--dry-run` stampa i comandi e non scrive `state.json`. Utile anche con valori
simulati: `--simulate-iowait 96 --simulate-load 2`.

## Il `.env` del server

Il container non eredita l'ambiente dell'host: legge il file `.env` che sta
accanto al `docker-compose.yml` (`env_file: .env`). Quel file **non** sta nel
repo: e' in `.gitignore`.

```bash
cd /mnt/applicazioni/yml/docker/emergency-stop
cp .env.example .env && chmod 600 .env
# riempi nel .env i valori che sono segreti (KUMA_USERNAME, KUMA_PASSWORD, ...)
docker compose up -d   # ricrea il container per leggere il nuovo .env
```

Se una variabile non e' nel `.env`, il container non la vede: non basta
`export` nella shell dell'host.

## Farlo lavorare davvero

`docker-compose.yml` ha `DRY_RUN: "true"`. Per attivarlo:

```bash
# modifica DRY_RUN: "false" nel compose, poi
docker compose up -d
```

## Comandi di tutti i giorni

```bash
# log
docker logs -f emergency-stop

# stato
docker compose exec emergency-stop cat /app/state/state.json

# ricomincia (dopo un cambio a DRY_RUN o al .env)
docker compose restart emergency-stop

# aggiorna l'immagine dopo un nuovo merge su main
docker compose pull && docker compose up -d
```

## Aggiungere un servizio gestito

1. Crea `services/<nome>.yaml` partendo da un modello in `examples/services/`
   (web, batch, db), con `name`, `compose_dir` (path assoluto), `priority` e,
   se serve, `can_stop`/`can_restart`/`one_shot`.
2. Controlla che `name` corrisponda **esattamente** al nome del container:
   `docker ps --format '{{.Names}}'`.
3. Copialo nella cartella di deploy (`services/`).
4. Valida: `filippogrande/downscaler:latest --validate`.

Se un servizio deve restare escluso, usa `can_stop: false` — non un campo
`enabled: false`, che non esiste e creerebbe un buco.

## Attivare le finestre di manutenzione in Uptime Kuma

Serve un utente di Kuma (non la API key: quella vale solo per `/metrics`) e
Kuma 2 **senza 2FA** — con il 2FA il login scriptato chiederebbe il TOTP a ogni
connessione.

1. Nel `config.yaml` del deploy metti solo i parametri non segreti:

   ```yaml
   kuma:
     enabled: true
     url: "http://10.0.0.5:3001"
     username: ""          # vuoto: si legge da KUMA_USERNAME
     password: ""          # vuota: si legge da KUMA_PASSWORD
     resume_delay_sec: 60
   ```

2. Metti **utente e password** nel `.env` accanto al compose, non nel file
   committato:

   ```bash
   cd /mnt/applicazioni/yml/docker/emergency-stop
   cp .env.example .env && chmod 600 .env
   # poi riempi nel .env:
   #   KUMA_USERNAME=...
   #   KUMA_PASSWORD=...
   ```

   Il compose legge quel file con `env_file: .env`, quindi le variabili entrano
   nel container; `.env` e' in `.gitignore` e non va committato. Non basta
   esportare le variabili nella shell dell'host: il container non le vede.
3. Nel file di servizio aggiungi i monitor da silenziare, con il **nome esatto**
   che vedi in Kuma:

   ```yaml
   kuma_monitors:
     - ExampleMedia
     - example-media-api
   ```

4. Riavvia il container per far leggere il `.env` (`docker compose up -d`) e
   guarda il log: al primo stop deve comparire
   `Kuma: finestra di manutenzione #N aperta`, e alla riapertura
   `Kuma: finestra di manutenzione #N chiusa e cancellata`.

Se nel log compare `credenziali mancanti`, `KUMA_USERNAME` o `KUMA_PASSWORD`
non sono nel `.env`: nessuna connessione viene tentata.

Per provare senza aspettare un incidente vero: `DRY_RUN=true` scrive solo
`[dry-run] Kuma: aprirei la manutenzione per ...`, mentre
`--simulate-iowait 96 --simulate-load 2` alza le metriche senza carico reale (ma
in dry-run non tocca ne' Docker ne' Kuma).

Se un nome di monitor non esiste, il log dice
`il monitor 'X' di <servizio> non esiste` e quel monitor non viene silenziato:
correggi `kuma_monitors`, non il codice.

## Controllare le finestre di manutenzione aperte

```bash
# cosa crede il downscaler (id della finestra, servizi, scadenze)
docker compose exec emergency-stop cat /app/state/state.json | python3 -m json.tool | sed -n '/"kuma"/,/}/p'

# nel log: aperture, chiusure, "Kuma non raggiungibile", "finestra #N non esiste piu'"
grep -i kuma /mnt/applicazioni/yml/docker/emergency-stop/logs/emergency-stop-$(date +%F).log
```

Cosa puo' succedere e cosa fare:

- **Finestra aperta e servizi gia' su**: la riconciliazione la chiude al giro
  successivo (al massimo 60s). Se resta, guarda il log: con Kuma irraggiungibile
  il downscaler non tocca niente, per non rischiare di riaprire monitor a caso.
- **Finestra cancellata a mano dalla UI**: va bene. Il giro successivo scrive
  `la finestra #N non esiste piu' (cancellata a mano?): la dimentico` e smette di
  inseguirla.
- **Una pausa messa a mano su un monitor**: non viene mai toccata. Il downscaler
  non chiama `pause_monitor`/`resume_monitor`: silenzia solo con la finestra che
  ha aperto lui.
- **Monitor sbagliato silenziato**: e' un errore di `kuma_monitors`, non un
  rename indovinato dal downscaler. Correggi il file di servizio.

## Fermare il downscaler per lavorare su un servizio

Chi spegne un servizio a mano lo vede riacceso dall'health-check entro 60s.
Per lavorare su un servizio:

```bash
docker compose stop emergency-stop
```

## Log del downscaler e retention

Un file per giorno: `logs/emergency-stop-YYYY-MM-DD.log` (dentro il container
`/app/logs`). Insieme a stdout, dove finisce anche `docker logs`.

```bash
# il log di oggi
tail -f /mnt/applicazioni/yml/docker/emergency-stop/logs/emergency-stop-$(date +%F).log

# cosa c'e' e quanto pesa
du -sh /mnt/applicazioni/yml/docker/emergency-stop/logs /mnt/applicazioni/yml/docker/emergency-stop/incidents
```

La retention (`retention.*` in `config.yaml`) cancella da sola:

- i file di log piu' vecchi di `log_days` (30 giorni);
- le cartelle `incidents/<timestamp>` piu' vecchie di `incident_days` (30);
- i piu' vecchi quando il totale supera `max_total_mb` (2048 MB), contando
  anche il log del giorno e l'incidente in corso (che pero' non si toccano:
  se sforano da soli il log lo dichiara).

Gira a ogni giro del loop, non a un'ora fissa: il primo controllo dopo
mezzanotte fa la pulizia del giorno. La data si legge dal nome del file, non
dal mtime. Con `DRY_RUN=true` non cancella niente: nel log trovi le righe
`Retention [dry-run]: rimuoverei ...`.

Per vedere cosa cancellerebbe senza aspettare:

```bash
find /mnt/applicazioni/yml/docker/emergency-stop/logs -name 'emergency-stop-*.log' -mtime +30
find /mnt/applicazioni/yml/docker/emergency-stop/incidents -maxdepth 1 -type d -mtime +30
```

## Leggere uno snapshot d'incidente

```
incidents/<timestamp>/
  ├── <container>.log     <- pre-incidente (pre_incident_min) + tutto l'incidente, con timestamp
  ├── metrics.json        <- lista dei campioni: inizio e fine (iowait/load)
  └── summary.txt         <- durata, servizi fermati, container catturati
```

I `.log` contengono, per ogni container, la finestra di `pre_incident_min`
minuti prima dell'inizio e poi tutte le righe prodotte fino alla chiusura
dell'incidente: e' li' che si vede cosa stava facendo il servizio quando il
server ha iniziato a soffrire. La finestra viene scritta subito DOPO il primo
stop (il rimedio non aspetta la diagnosi) e i log dei servizi fermati ci sono
comunque, perche' si usa `docker compose stop`, non `down`.

I timestamp delle righe sono quelli di docker, quindi in **UTC**: per leggerli
con l'ora italiana aggiungi 1 ora (2 con l'ora legale). Il nome della cartella e
il log del downscaler sono invece in ora locale.

Una riga `[cattura fallita: ...]` dentro un `.log` significa che `docker logs`
non ha risposto per quel container in quel giro: il motivo e' scritto li' e il
tratto viene riletto appena il daemon risponde (il marker di quel container non
avanza).

Se un servizio scrive moltissimo, un singolo giro si ferma a
`incidents.log_max_lines` righe (default 2000) per container e nel log del
downscaler compare `Cattura <container>: N righe in questo giro, il resto al
prossimo`. Non si perde niente: le righe in eccesso arrivano al giro successivo.
Nella finestra iniziale, dove il "prossimo giro" non esiste, si tengono le
ultime `log_max_lines` righe e il file inizia con
`[... N righe precedenti non salvate: tetto di ... righe]`.
