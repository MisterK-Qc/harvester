"""
Journal des transferts : une ligne lisible par événement (job MKV, fichier
remuxé, téléchargement FTP) dans <config>/logs/transfers.log.

Séparé de app.log (bruit des schedulers) pour répondre vite à « où le
transfert s'est-il arrêté ? » après une coupure. Rotation quotidienne,
30 jours conservés. N'interrompt jamais un transfert : toute erreur
d'écriture est ignorée.

Format :
  2026-12-23 04:40:33 | MKV | FICHIER  | job-iua7hqalo5k | 579/703 | S16E35 ... → /mnt/user/Plex/...
"""
import logging
import os
import threading
from logging.handlers import TimedRotatingFileHandler

from app.config_paths import LOG_DIR

TRANSFERS_LOG_FILE = os.path.join(LOG_DIR, "transfers.log")
_RETENTION_DAYS = 30

_logger = None
_init_lock = threading.Lock()


def _get_logger():
    global _logger
    if _logger is not None:
        return _logger
    with _init_lock:
        if _logger is None:
            lg = logging.getLogger("harvester.transfers")
            lg.setLevel(logging.INFO)
            lg.propagate = False  # pas de doublon dans app.log
            if not lg.handlers:
                os.makedirs(LOG_DIR, exist_ok=True)
                h = TimedRotatingFileHandler(
                    TRANSFERS_LOG_FILE, when="midnight", interval=1,
                    backupCount=_RETENTION_DAYS, encoding="utf-8",
                )
                h.suffix = "%Y-%m-%d"
                h.setFormatter(logging.Formatter("%(asctime)s | %(message)s", "%Y-%m-%d %H:%M:%S"))
                lg.addHandler(h)
            _logger = lg
    return _logger


def human_size(num) -> str:
    try:
        num = float(num)
    except (TypeError, ValueError):
        return "?"
    for unit in ("o", "Ko", "Mo", "Go", "To"):
        if abs(num) < 1024 or unit == "To":
            return f"{num:.0f} {unit}" if unit == "o" else f"{num:.2f} {unit}"
        num /= 1024
    return f"{num:.2f} To"


def human_duration(seconds) -> str:
    try:
        s = int(seconds)
    except (TypeError, ValueError):
        return "?"
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m{s:02d}s" if h else f"{m}m{s:02d}s"


def journal(kind: str, event: str, job_id: str = "", progress: str = "", detail: str = "") -> None:
    """kind : MKV | FTP. event : court mot-clé en majuscules (JOB, FICHIER, OK, ERREUR…)."""
    try:
        _get_logger().info(" | ".join([
            f"{kind:<3}", f"{event:<9}", job_id or "-", progress or "-", (detail or "").replace("\n", " "),
        ]))
    except Exception:
        pass
