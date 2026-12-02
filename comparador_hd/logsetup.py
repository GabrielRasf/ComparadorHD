"""Log geral rotativo + diário de operações (JSON Lines, append-only)."""
from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime
from logging.handlers import RotatingFileHandler

LOGGER_NAME = "comparadorhd"


def setup_logging(data_dir: str, extra_handler: logging.Handler | None = None) -> logging.Logger:
    os.makedirs(os.path.join(data_dir, "logs"), exist_ok=True)
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.INFO)
    if not any(getattr(h, "_cmphd_file", False) for h in logger.handlers):
        fh = RotatingFileHandler(
            os.path.join(data_dir, "logs", "comparador.log"),
            maxBytes=10 * 1024 * 1024, backupCount=20, encoding="utf-8",
        )
        fh._cmphd_file = True  # type: ignore[attr-defined]
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(fh)
    if extra_handler is not None and extra_handler not in logger.handlers:
        logger.addHandler(extra_handler)
    return logger


class OperationJournal:
    """Registra TODAS as operações relevantes, uma por linha, em operacoes.jsonl."""

    def __init__(self, data_dir: str) -> None:
        os.makedirs(os.path.join(data_dir, "logs"), exist_ok=True)
        self.path = os.path.join(data_dir, "logs", "operacoes.jsonl")
        self._lock = threading.Lock()
        self._fh = open(self.path, "a", encoding="utf-8")

    def record(self, op: str, **fields) -> None:
        entry = {"ts": datetime.now().isoformat(timespec="milliseconds"), "op": op}
        entry.update(fields)
        line = json.dumps(entry, ensure_ascii=False, default=str)
        with self._lock:
            self._fh.write(line + "\n")
            self._fh.flush()

    def close(self) -> None:
        with self._lock:
            try:
                self._fh.close()
            except Exception:  # pragma: no cover
                pass
