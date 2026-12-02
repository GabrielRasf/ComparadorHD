"""Configuração persistente (config.json)."""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from typing import List, Optional


def default_data_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "ComparadorHD")


@dataclass
class Config:
    main_drive: str = ""
    source_drives: List[str] = field(default_factory=list)
    data_dir: str = field(default_factory=default_data_dir)
    # Pastas de sistema ignoradas na raiz das unidades (registradas como "ignoradas").
    ignore_root_names: List[str] = field(default_factory=lambda: [
        "$RECYCLE.BIN", "System Volume Information", "RECYCLER"])
    chunk_size: int = 4 * 1024 * 1024
    reserve_bytes: int = 1 * 1024 ** 3        # margem mínima de espaço livre após a cópia
    per_file_reserve_bytes: int = 64 * 1024 ** 2
    parallel_drives: int = 1                  # 1 = sequencial (mais seguro p/ HDs mecânicos)
    dark_mode: Optional[bool] = None          # None = segue o tema do Windows

    @staticmethod
    def bootstrap_path() -> str:
        return os.path.join(default_data_dir(), "config.json")

    @classmethod
    def load(cls, path: str | None = None) -> "Config":
        path = path or cls.bootstrap_path()
        cfg = cls()
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            for k, v in raw.items():
                if hasattr(cfg, k):
                    setattr(cfg, k, v)
        except (OSError, ValueError):
            pass
        return cfg

    def save(self, path: str | None = None) -> None:
        path = path or self.bootstrap_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(asdict(self), fh, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
