"""Tipos e utilitários comuns (constantes, DriveSpec, progresso, cancelamento, caminhos)."""
from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass, field
from typing import List, Optional

PART_SUFFIX = ".cmphd.part"
CONFLICT_DIR = "_CONFLITOS"
CONFIRM_WORD = "COPIAR"

ATTR_READONLY = 0x01
ATTR_HIDDEN = 0x02
ATTR_SYSTEM = 0x04
ATTR_ARCHIVE = 0x20
ATTR_REPARSE = 0x400
COPY_ATTR_MASK = ATTR_READONLY | ATTR_HIDDEN | ATTR_SYSTEM | ATTR_ARCHIVE

# Categorias primárias do plano
CAT_IDENTICO = "IDENTICO"
CAT_AUSENTE = "AUSENTE"
CAT_CONFLITO = "CONFLITO"
CAT_DUP_CAMINHO = "DUPLICADO_MESMO_CAMINHO"
CAT_ERRO = "ERRO_LEITURA"
CAT_PASTA_VAZIA = "PASTA_VAZIA"

# Estados da cópia
ST_PENDENTE = "PENDENTE"
ST_COPIANDO = "COPIANDO"
ST_VERIFICADO = "VERIFICADO"
ST_FALHOU = "FALHOU"
ST_NA = "N/A"


class Cancelled(Exception):
    """Operação cancelada pelo usuário."""


class SpaceError(Exception):
    """Espaço insuficiente no HD principal."""


class CancelToken:
    def __init__(self) -> None:
        self._ev = threading.Event()

    def cancel(self) -> None:
        self._ev.set()

    def is_set(self) -> bool:
        return self._ev.is_set()

    def check(self) -> None:
        if self._ev.is_set():
            raise Cancelled()


@dataclass
class ProgressEvent:
    phase: str                 # varredura | hash | classificacao | copia | verificacao | relatorio
    message: str = ""
    files_done: int = 0
    files_total: int = 0       # 0 = desconhecido
    bytes_done: int = 0
    bytes_total: int = 0
    current: str = ""
    drive: str = ""            # unidade a que o evento se refere (varredura/hash)
    drive_done: bool = False   # a unidade terminou esta fase
    lines: List[str] = field(default_factory=list)  # uma linha por unidade (exibida na interface)


def _noop_progress(_ev: ProgressEvent) -> None:  # pragma: no cover
    return None


@dataclass
class DriveSpec:
    """Descreve uma unidade (origem ou principal). `root` é a raiz (ex.: 'E:\\')."""
    key: str
    role: str                  # 'main' | 'source'
    root: str
    letter: str = ""
    label: str = ""
    serial: str = ""
    fs: str = ""
    priority: int = 0
    check_identity: bool = True

    def tag(self) -> str:
        """Identificação usada em _CONFLITOS: letra_rotulo_serie."""
        parts = [self.letter.rstrip(":\\/") or "X", self.label or "SEMROTULO", self.serial or self.key]
        raw = "_".join(parts)
        return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", raw).strip(" .") or "UNIDADE"

    def display(self) -> str:
        lab = f" [{self.label}]" if self.label else ""
        return f"{self.letter or self.root}{lab}"


# ----------------------------------------------------------------- caminhos
def to_long(path: str) -> str:
    """Prefixo \\\\?\\ para suportar caminhos longos no Windows."""
    if os.name != "nt":
        return path
    p = os.path.abspath(path)
    if p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p


def strip_long(path: str) -> str:
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def rel_key(rel: str) -> str:
    """Chave de comparação de caminhos (NTFS não diferencia maiúsculas/minúsculas)."""
    return rel.replace("/", "\\").casefold()


def join_rel(root: str, rel: str) -> str:
    return os.path.join(root, rel) if rel else root


def human_size(n: float) -> str:
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024.0 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024.0
    return f"{n:.2f} TiB"


def split_ext(name: str) -> str:
    ext = os.path.splitext(name)[1]
    return ext.lower().lstrip(".")


def opt(v: Optional[str]) -> str:
    return "" if v is None else str(v)
