"""ÚNICO módulo autorizado a escrever/remover nos HDs.

Garantias aplicadas no código:
  * toda escrita é validada: o caminho precisa estar DENTRO da raiz do HD principal e FORA
    de qualquer unidade de origem;
  * nunca sobrescreve: arquivos são criados com modo exclusivo ('xb') e promovidos com
    os.rename (que falha se o destino existir no Windows);
  * a única remoção permitida é a de arquivos temporários '*.cmphd.part' criados por este programa;
  * não existe função para apagar/alterar arquivos das origens, formatar ou mexer em partições.
"""
from __future__ import annotations

import ctypes
import os
from typing import BinaryIO, List, Tuple

from .common import COPY_ATTR_MASK, PART_SUFFIX, strip_long, to_long


class SafetyError(Exception):
    """Operação bloqueada pelas regras de segurança."""


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(strip_long(path)))


def _is_within(child: str, parent: str) -> bool:
    p = parent.rstrip("\\/") + os.sep
    return child == parent.rstrip("\\/") or child.startswith(p)


class SafeWriter:
    def __init__(self, main_root: str, source_roots: List[str]) -> None:
        self.main_root_raw = main_root
        self.main_root = _norm(main_root)
        self.source_roots = [_norm(s) for s in source_roots]
        for s in self.source_roots:
            if _is_within(self.main_root, s) or _is_within(s, self.main_root):
                raise SafetyError(f"HD principal e origem se sobrepõem: {main_root} / {s}")

    # ---------------------------------------------------------- validações
    def validate_rel(self, rel: str) -> str:
        if not rel or os.path.isabs(rel) or rel.startswith(("\\", "/")) or ":" in rel:
            raise SafetyError(f"Caminho relativo inválido: {rel!r}")
        parts = [p for p in rel.replace("/", "\\").split("\\")]
        if any(p in ("", ".", "..") for p in parts):
            raise SafetyError(f"Caminho relativo inválido: {rel!r}")
        return rel

    def check_dest(self, path: str) -> str:
        n = _norm(path)
        if not _is_within(n, self.main_root):
            raise SafetyError(f"Escrita fora do HD principal bloqueada: {path}")
        for s in self.source_roots:
            if _is_within(n, s):
                raise SafetyError(f"Escrita em unidade de origem bloqueada: {path}")
        return path

    def dest_path(self, rel: str) -> str:
        """Monta e valida o caminho absoluto de destino."""
        self.validate_rel(rel)
        return self.check_dest(os.path.join(self.main_root_raw, rel))

    # ---------------------------------------------------------- consultas
    @staticmethod
    def exists(path: str) -> bool:
        return os.path.lexists(to_long(path))

    # ---------------------------------------------------------- escrita
    def make_dirs(self, path: str) -> None:
        self.check_dest(path)
        os.makedirs(to_long(path), exist_ok=True)

    def open_part(self, final_path: str) -> Tuple[str, BinaryIO]:
        """Cria (modo exclusivo) o arquivo temporário ao lado do destino final."""
        self.check_dest(final_path)
        part = final_path + PART_SUFFIX
        self.check_dest(part)
        fh = open(to_long(part), "xb")      # 'x' = falha se já existir
        return part, fh

    def commit_part(self, part: str, final_path: str) -> None:
        """Promove .part -> nome final SEM sobrescrever (FileExistsError se existir)."""
        self.check_dest(part)
        self.check_dest(final_path)
        if not part.endswith(PART_SUFFIX):
            raise SafetyError("commit_part só aceita arquivos temporários do programa")
        if os.path.lexists(to_long(final_path)):
            raise FileExistsError(final_path)
        os.rename(to_long(part), to_long(final_path))

    def discard_part(self, part: str) -> None:
        """Única remoção permitida: arquivo temporário criado por este programa."""
        self.check_dest(part)
        if not part.endswith(PART_SUFFIX):
            raise SafetyError("Remoção bloqueada: não é um arquivo temporário do programa")
        try:
            os.remove(to_long(part))
        except FileNotFoundError:
            pass

    def apply_metadata(self, final_path: str, mtime_ns: int, attrs: int) -> None:
        self.check_dest(final_path)
        lp = to_long(final_path)
        if mtime_ns:
            os.utime(lp, ns=(mtime_ns, mtime_ns))
        keep = (attrs or 0) & COPY_ATTR_MASK
        if os.name == "nt" and keep:
            ctypes.windll.kernel32.SetFileAttributesW(lp, keep)  # type: ignore[attr-defined]
