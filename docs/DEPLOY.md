# DEPLOY — installazione e aggiornamento

<!-- Tipo: HOW-TO. Installare e aggiornare sul master. -->

## Installazione sul master

```bash
mkdir -p /mnt/applicazioni/yml/docker/emergency-stop/services
cd /mnt/applicazioni/yml/docker/emergency-stop

cp /mnt/applicazioni/emergency-stop-repo/docker-compose.yml .
cp /mnt/applicazioni/emergency-stop-repo/config.yaml .
# examples/services/ sono modelli generici: copiali in services/ e adattali
cp /mnt/applicazioni/emergency-stop-repo/examples/services/*.yaml services/

# .env con le credenziali (Uptime Kuma): il file VERO non e' nel repo
cp /mnt/applicazioni/emergency-stop-repo/.env.example .env
chmod 600 .env
# poi riempi KUMA_USERNAME / KUMA_PASSWORD. Il file DEVE esistere, anche
# vuoto: `env_file` e' obbligatorio, senza `.env` `docker compose up -d` esce
# con "env file ... not found" e il downscaler non parte affatto.
```

**Nessun build locale**: l'immagine la builda Forgejo Actions a ogni merge su `main`
(`.forgejo/workflows/release.yml`, multi-arch) e il compose fa solo **pull** da Docker Hub.

### La cartella di deploy

`/mnt/applicazioni/yml/docker/emergency-stop/`:

| File | Contenuto |
|---|---|
| `docker-compose.yml` | valori letterali, niente `${}`, nessun `build:` |
| `.env` | credenziali del container (`KUMA_USERNAME`, `KUMA_PASSWORD`), letto con `env_file`; mai nel repo |
| `config.yaml` | soglie, Glances, Telegram, incidenti, retention |
| `services/<nome>.yaml` | un file per servizio |
| `logs/` | un file di log per giorno (`emergency-stop-YYYY-MM-DD.log`) |

## Primo avvio

`docker-compose.yml` ha `DRY_RUN: "true"` scritto letteralmente: il container
gira, legge la metrica, stampa cosa farebbe e **non spegne niente**.

```bash
docker compose up -d
docker logs -f emergency-stop
```

Per farlo lavorare davvero:

```bash
# modifica DRY_RUN: "false" nel compose, poi
docker compose up -d
```

`config.yaml` e `services/` sono riletti a ogni giro (60s): modificarli **non**
richiede restart. Le variabili d'ambiente invece entrano nel container solo al
`up -d`: vale per `KUMA_USERNAME` / `KUMA_PASSWORD` (in `.env`) e per `DRY_RUN`.

**`DRY_RUN` sta nel compose, non nel `.env`**: `environment:` vince su `env_file`,
quindi un `DRY_RUN=false` messo in `.env` non avrebbe alcun effetto.

## Aggiornare l'immagine

```bash
docker compose pull && docker compose up -d
```

## Variante systemd (alternativa al compose)

Il repo contiene anche `emergency-stop.service` e `emergency-stop.timer`
(unita' one-shot chiamata ogni 60s) e `install.sh`, che crea un venv fuori dal
repo, installa le dipendenze e valida. `install.sh` **non** abilita il timer:
quello e' un passo separato, dopo aver visto un `--dry-run` pulito.

Su systemd non c'e' `env_file`: le variabili vanno nell'unita'
(`EnvironmentFile=/etc/emergency-stop/.env`) o esportate nel servizio.

## Dove vivono i dati

| Cosa | Path |
|---|---|
| Compose (host) | `/mnt/applicazioni/yml/docker/emergency-stop/docker-compose.yml` |
| Credenziali (host) | `/mnt/applicazioni/yml/docker/emergency-stop/.env` (chmod 600) |
| Servizi (host) | `/mnt/applicazioni/yml/docker/emergency-stop/services/*.yaml` |
| Log (host) | `/mnt/applicazioni/yml/docker/emergency-stop/logs/emergency-stop-YYYY-MM-DD.log` |
| Incidenti (host) | `/mnt/applicazioni/yml/docker/emergency-stop/incidents/<timestamp>/` |
| Stato (container) | `/app/state/state.json` |

### Passaggio dal vecchio log singolo

Prima il compose montava il FILE `/var/log/emergency-stop.log`. Ora monta la
directory `./logs` (necessario: un file bind-montato non si puo' ruotare).

```bash
cd /mnt/applicazioni/yml/docker/emergency-stop
mkdir -p logs
sudo mv /var/log/emergency-stop.log logs/emergency-stop-legacy.log
```

Il vecchio file non viene piu' scritto. Il nome `emergency-stop-legacy.log`
non contiene una data, quindi la retention **non** lo tocca: e' un archivio
manuale, cancellalo tu quando non serve piu'.
