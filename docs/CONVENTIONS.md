# CONVENTIONS — regole di codice e di repo

<!-- Tipo: HOW-TO. Le regole da rispettare prima di scrivere codice. -->

## Regole di base

- **Max 50 righe/funzione** — VINCOLANTE. Funzioni piu' lunghe vanno divise per
  coesione semantica.
- **Max 500 righe/file** — VINCOLANTE. File piu' lunghi vanno divisi in moduli
  piu' piccoli per coesione semantica (mai tagliare a meta' per fare numero).
- **No fallback silenziati** — niente `return []`/`{}`/`nil`/`mock` per mascherare
  errori. Errore esplicito e visibile.
- **No file di test temporanei** — verifica sulla build reale, non su frammenti
  usa-e-getta.
- **Aggiornare la documentazione nella stessa PR** — se cambi codice, aggiorna
  i doc nello stesso branch.

## Convenzione del compose

- TUTTO l'`environment` sta nel `docker-compose.yml` come valori letterali:
  niente `${...}`, niente `env_file`.
- Nessun `build:`: l'immagine arriva da Docker Hub.
- I path nei file di servizio sono path **assoluti dell'host**: il compose deve
  montare `/mnt/applicazioni`.

## Convenzione dei documenti

- Ogni doc e' **uno solo** dei quattro tipi: reference, explanation, how-to,
  tutorial. Dichiarato in testa.
- `docs/REFERENCE.md` e' la mappa: richiesta -> file -> entry point. Nessun
  numero di riga, nessun elenco di directory.
- `AGENTS.md` in root e' l'unico file letto sempre: sotto le 150 righe, un link per
  il resto.
- Un doc che non descrive piu' la realta' va corretto o cancellato NELLA STESSA PR
  che lo invalida. Mai stub, mai note "in realta' ora e' diverso".

## Sicurezza

- **Nessun segreto nel repo** — usa `.env.example` per i nomi delle variabili.
- **Dipendenze pinnate** — Python: `>=` o `==` (no nomi nudi).

## Dipendenze e CI (Forgejo + Renovate)

- Le dipendenze le aggiorna **Renovate** self-hosted, con configurazione
  globale fuori dal repo (`autodiscover` su `Filippo/*`): niente file
  `dependabot.yml` né `renovate.json` nel repo.
- Le modifiche a un manifest (`requirements.txt`, `Dockerfile`,
  `docker-compose.yml`, workflow) arrivano come PR `chore(deps): ...`; si
  mergeano solo con la CI verde.
- La CI gira su Forgejo Actions: workflow in `.forgejo/workflows/`
  (`ci.yml` per le PR, `release.yml` su main, `audit.yml` manuale,
  `mirror.yml` verso GitHub).

## Task tracking

- Task tracked nel task tracker del proprietario (fuori dal repo). Chiudi solo quando il fix e' mergiato E verificato.

## PR

- Una PR = un cambiamento logico.
- Titolo in conventional commit: `feat:`, `fix:`, `chore:`, `ci:`, `docs:`.
