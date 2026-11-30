#!/bin/sh
# Emergency Stop — entrypoint container.
#
# DRY_RUN=true  (default): stampa cosa farebbe, NON esegue nulla.
# DRY_RUN=false          : esegue davvero.
# L'intervallo del loop e' check_interval_sec in config.yaml (una sola fonte).
#
# Argomenti singoli (per test con `docker run --rm ...`):
#   --validate | --dry-run | --no-dry-run | --selftest
#   -> esegue una corsa singola e esce.
# Senza argomenti: loop infinito.

set -e

# Il log e' un FILE PER GIORNO dentro /app/logs, che il compose monta come
# directory: qui basta che la directory esista.
mkdir -p /app/logs

if [ "${DRY_RUN:-true}" = "true" ]; then
    echo "DRY_RUN=true (solo simulazione, nessuna azione reale)"
else
    echo "DRY_RUN=false (esegue davvero)"
fi

case "${1:-}" in
    --validate|--dry-run|--no-dry-run|--selftest)
        exec python3 /app/emergency-stop.py "$@"
        ;;
esac

# Loop infinito: esegue il check, aspetta, ricomincia.
# L'intervallo lo decide config.yaml (check_interval_sec): una sola fonte,
# qui non c'e' nulla da duplicare.
# Se il config non e' leggibile si torna a 60s, il default del repo: meglio
# un intervallo sbagliato che un loop che non parte.
INTERVAL=$(python3 -c "import yaml; print(yaml.safe_load(open('/app/config.yaml'))['monitor']['check_interval_sec'])") || INTERVAL=60
while true; do
    python3 /app/emergency-stop.py
    echo "[loop] prossimo check tra ${INTERVAL}s (DRY_RUN=${DRY_RUN:-true})"
    sleep "$INTERVAL"
done
