# Emergency Stop

Sistema di salvataggio/paracadute per il home-lab: quando il server soffre
(iowait o load troppo alti), spegne automaticamente i servizi non critici in
ordine di priorita', poi li riaccende gradualmente dopo 5 minuti di calma.

Prima di fermare un servizio apre una finestra di manutenzione in Uptime Kuma
sui **soli** monitor elencati in `kuma_monitors` nel suo file di servizio, e la
chiude quando il servizio torna su: gli altri servizi continuano a monitorare e
a notificare. Dettagli in `docs/CONFIGURATION.md` (sezione `kuma`).

- Stack: Python (immagine `python:3.15-alpine`), PyYAML, requests
- Immagine: `filippogrande/downscaler:latest` (buildata da Forgejo Actions)
- Test: `pytest --tb=short -q`

## Avvio

```bash
docker compose up -d
docker logs -f emergency-stop
```

Il primo avvio e' sicuro: `DRY_RUN: "true"` nel compose, non spegne nulla.

## Note di deploy

Tre cose che bloccano il servizio se non sono rispettate (verificate 24/10/26):

1. **`/mnt/applicazioni` va montato `rw`** - la cartella degli incidenti
   (`incidents.dir` in `config.yaml`) sta sotto quel mount. Con `:ro` lo
   snapshot d'incidente muore con `EROFS` dentro `_close_incident` e il
   container parte in restart loop.
2. **La directory `logs/` deve esistere nella cartella di deploy** - il compose
   monta `./logs:/app/logs`: il log e' un file per giorno
   (`emergency-stop-YYYY-MM-DD.log`). Il vecchio bind sul singolo file
   `/var/log/emergency-stop.log` non si usa piu': un file montato non si puo'
   ruotare. Migrazione: `mkdir -p logs && sudo mv /var/log/emergency-stop.log logs/emergency-stop-legacy.log`.
3. **Dopo aver editato il compose serve `docker compose down && docker compose up -d`** -
   `up -d` da solo stampa `Started` e riusa il container vecchio con la vecchia
   configurazione.

`docker-compose.yml` nel repo e' il template; quello in
`/mnt/applicazioni/yml/docker/emergency-stop/` e' quello reale ed e' tenuto a
mano (`DRY_RUN=false`). Ogni modifica va fatta su entrambi.

I valori che sono segreti (credenziali di Uptime Kuma, token del bot) **non**
vanno nel compose ne' in `config.yaml`: stanno nel `.env` accanto al compose, che
il container legge con `env_file: .env`. Copialo dal template e dagli i permessi:

```bash
cp .env.example .env && chmod 600 .env
```

`.env` e' in `.gitignore`: non finisce mai nel repo. Le variabili esportate nella
shell dell'host non entrano nel container.

## Struttura

| Cartella | Contenuto |
|---|---|
| `emergency-stop.py` | entry point: `main()`, argomenti, wrapper |
| `downscaler/` | la logica: config, servizi, monitoring, docker, stato, incidenti, kuma |
| `tests/` | test, un file per modulo |
| `examples/services/` | tre file di servizio d'esempio con nomi generici (web, batch, db) |
| `docs/` | la documentazione (mappa, architettura, operazioni) |

## Indice

| Vuoi... | Apri |
|---|---|
| Trovare una funzione o un file | `docs/REFERENCE.md` |
| Capire come funziona | `docs/ARCHITECTURE.md` |
| Conoscere le regole | `docs/CONVENTIONS.md` |
| Configurare soglie o servizi | `docs/CONFIGURATION.md` |
| Validare, aggiornare, aggiungere un servizio | `docs/OPERATIONS.md` |
| Risolvere un problema noto | `docs/TROUBLESHOOTING.md` |
| Installare o aggiornare | `docs/DEPLOY.md` |
