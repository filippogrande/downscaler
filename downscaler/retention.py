"""Retention dei log: cancellazione per eta' e tetto complessivo di spazio.

Due categorie, entrambe con la **data nel nome** (mai il mtime: un file toccato
oggi non deve sembrare nuovo):

- `emergency-stop-YYYY-MM-DD.log` in `LOG_DIR` — i log del downscaler;
- `incidents/YYYY-MM-DD_HH-MM-SS/` — le cartelle di un incidente.

`cleanup()` e' idempotente e costa un `stat()` per elemento piu' una scansione
non ricorsiva delle cartelle d'incidente (i loro file stanno tutti al primo
livello): si chiama a ogni giro del loop, quindi la pulizia del giorno e' gia'
fatta al primo controllo dopo mezzanotte. In `DRY_RUN` non cancella niente:
elenca soltanto cosa toglierebbe.
"""

from __future__ import annotations

import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from downscaler import config as config_mod

log = config_mod.log

# Stesso valore dei DEFAULTS di config.py e di incidents.py: due default
# diversi per la stessa cartella significherebbero file in un path effimero.
DEFAULT_INCIDENTS_DIR = "/mnt/applicazioni/yml/docker/emergency-stop/incidents"
DEFAULT_DAYS = 30
_MB = 1024 * 1024

LOG_FILE_RE = re.compile(rf"^{re.escape(config_mod.LOG_PREFIX)}-(\d{{4}}-\d{{2}}-\d{{2}})\.log$")
# Il suffisso `_2`, `_3`... nasce dalla collisione all'ora solare (due incidenti
# con lo stesso stamp): resta una cartella d'incidente e va cancellata come le altre.
INCIDENT_DIR_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})(?:_\d+)?$")


@dataclass(frozen=True)
class _Item:
    """Un elemento cancellabile: path, data letta dal nome, byte e soglia in giorni."""

    path: Path
    when: datetime
    size: int
    days: int


def _naive(when: datetime) -> datetime:
    """I nomi sono scritti con l'ora locale del container: il confronto resta naive."""
    return when.replace(tzinfo=None)


def _log_when(name: str) -> datetime | None:
    """Data di un file di log del downscaler, o None se il nome non la contiene."""
    match = LOG_FILE_RE.match(name)
    if match is None:
        return None
    try:
        return datetime.combine(date.fromisoformat(match.group(1)), datetime.min.time())
    except ValueError:
        return None


def _incident_when(name: str) -> datetime | None:
    """Data di una cartella d'incidente, o None se il nome non la contiene."""
    match = INCIDENT_DIR_RE.match(name)
    if match is None:
        return None
    day, hour, minute, second = match.groups()
    stamp = f"{day} {hour}:{minute}:{second}"
    try:
        return datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _size(path: Path) -> int:
    """Byte di un file, o somma dei byte dei file al primo livello di una directory.

    Non ricorsiva di proposito: i file di un incidente stanno tutti nella
    cartella, e un `rglob` a ogni giro pesa su una macchina gia' in sofferenza
    I/O.
    """
    if path.is_file():
        return path.stat().st_size
    return sum(child.stat().st_size for child in path.iterdir() if child.is_file())


def _remove(path: Path) -> bool:
    """Cancella file o directory. False (con errore in log) se non riesce."""
    try:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    except OSError as e:
        log.error(f"Retention: impossibile rimuovere {path}: {e}")
        return False
    return True


def _delete(path: Path, reason: str, dry_run: bool) -> bool:
    """Cancella (o annuncia, in dry-run) un elemento e ritorna se e' andata."""
    if dry_run:
        log.info(f"Retention [dry-run]: rimuoverei {path} ({reason})")
        return True
    if not _remove(path):
        return False
    log.info(f"Retention: rimosso {path} ({reason})")
    return True


def _collect(
    root: Path,
    matcher: Callable[[str], datetime | None],
    days: int,
    directories: bool = False,
) -> list[_Item]:
    """Elementi con data riconoscibile dentro `root`; il resto non si tocca."""
    if not root.is_dir():
        return []
    try:
        children = sorted(root.iterdir())
    except OSError as e:
        log.error(f"Retention: impossibile leggere {root}: {e}")
        return []
    items = []
    for child in children:
        if directories and not child.is_dir():
            continue
        when = matcher(child.name)
        if when is None:
            continue
        try:
            items.append(_Item(child, when, _size(child), days))
        except OSError as e:
            log.warning(f"Retention: impossibile leggere {child}: {e}")
    return items


def _enforce_cap(items: list[_Item], total: int, max_total_mb: int, dry_run: bool) -> list[Path]:
    """Cancella i piu' vecchi finche' il totale rientra nel tetto (0 = nessun tetto).

    `total` e' lo spazio occupato da TUTTO cio' che resta, compresi i path
    protetti: altrimenti il tetto dichiarato non sarebbe un tetto. I protetti
    non si cancellano mai, quindi se da soli sforano lo si dice nel log.
    """
    if max_total_mb <= 0:
        return []
    limit = max_total_mb * _MB
    if total <= limit:
        return []
    removed = []
    for item in sorted(items, key=lambda entry: entry.when):
        if total <= limit:
            break
        if _delete(item.path, f"oltre il tetto di {max_total_mb} MB", dry_run):
            removed.append(item.path)
            total -= item.size
    if total > limit:
        log.warning(
            f"Retention: restano {total / _MB:.1f} MB su un tetto di {max_total_mb} MB - "
            "il log del giorno e la cartella dell'incidente in corso non sono cancellabili"
        )
    return removed


def cleanup(config: dict, now: datetime, dry_run: bool = False, keep: tuple[Path, ...] = ()) -> list[Path]:
    """Cancella log e incidenti oltre le soglie; ritorna i path tolti (o da togliere).

    `keep` sono i path che non si devono toccare in nessun caso: il log del
    giorno in scrittura e la cartella dell'incidente in corso. Senza, il tetto
    di spazio cancellerebbe il file aperto dal FileHandler (le scritture
    finirebbero su un inode senza nome) o la cartella che si sta riempiendo.
    """
    retention = config.get("retention") or {}
    if not retention.get("enabled", True):
        return []
    incidents_dir = Path((config.get("incidents") or {}).get("dir") or DEFAULT_INCIDENTS_DIR)
    reference = _naive(now)
    intoccabili = {Path(path) for path in keep}
    items = _collect(config_mod.LOG_DIR, _log_when, retention.get("log_days", DEFAULT_DAYS))
    items += _collect(incidents_dir, _incident_when, retention.get("incident_days", DEFAULT_DAYS), directories=True)

    removed: list[Path] = []
    kept: list[_Item] = []
    for item in items:
        protetto = item.path in intoccabili
        if not protetto and item.when < reference - timedelta(days=item.days):
            if _delete(item.path, f"piu' vecchio di {item.days} giorni", dry_run):
                removed.append(item.path)
                continue
        kept.append(item)

    # Il tetto vale sullo spazio occupato: i protetti contano nel totale, ma non
    # si toccano (vedi _enforce_cap: se sforano da soli lo dice il log).
    total = sum(item.size for item in kept)
    candidati = [item for item in kept if item.path not in intoccabili]
    removed += _enforce_cap(candidati, total, retention.get("max_total_mb") or 0, dry_run)
    return removed
