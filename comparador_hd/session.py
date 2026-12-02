"""Sessão: reúne configuração, catálogo, log e diário (usada pela CLI e pela interface)."""
from __future__ import annotations

import logging
from typing import Optional

from .catalog import Catalog
from .config import Config
from .logsetup import OperationJournal, setup_logging


class Session:
    def __init__(self, cfg: Config, extra_log_handler: Optional[logging.Handler] = None) -> None:
        self.cfg = cfg
        self.log = setup_logging(cfg.data_dir, extra_log_handler)
        self.ops = OperationJournal(cfg.data_dir)
        self.catalog = Catalog(cfg.data_dir)

    def close(self) -> None:
        self.catalog.close()
        self.ops.close()
