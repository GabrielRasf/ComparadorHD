"""SHA-256 em blocos (leitura somente), com cache validado por (tamanho, mtime)."""
from __future__ import annotations

import hashlib
import logging
import os
import time
from typing import Callable, Optional, Tuple

from .catalog import Catalog
from .common import CancelToken, DriveSpec, ProgressEvent, to_long
from .logsetup import OperationJournal


VANISHED_MSG = "Arquivo desapareceu durante a análise (movido, renomeado ou apagado por outro programa)"


def sha256_file(path: str, chunk: int, cancel: Optional[CancelToken] = None,
                on_bytes: Optional[Callable[[int], None]] = None) -> Tuple[str, int]:
    """Retorna (hexdigest, bytes_lidos). Abre SEMPRE em modo somente leitura binário."""
    h = hashlib.sha256()
    total = 0
    with open(to_long(path), "rb", buffering=0) as fh:
        while True:
            if cancel is not None:
                cancel.check()
            buf = fh.read(chunk)
            if not buf:
                break
            h.update(buf)
            total += len(buf)
            if on_bytes:
                on_bytes(len(buf))
    return h.hexdigest(), total


def hash_pending(spec: DriveSpec, catalog: Catalog, chunk: int, cancel: CancelToken,
                 progress: Callable[[ProgressEvent], None], ops: OperationJournal,
                 log: logging.Logger) -> Tuple[int, int, int]:
    """Calcula SHA-256 de todos os arquivos sem hash válido desta unidade.

    O progresso é por unidade (arquivos/bytes desta unidade). Retorna (arquivos, bytes, erros).
    """
    n_files, n_bytes = catalog.pending_hash_stats(spec.key)
    done_files = done_bytes = errors = 0
    state = {"last": 0.0, "cur": ""}
    log.info("Hash SHA-256 de %s: %d arquivos pendentes (%d bytes)", spec.display(), n_files, n_bytes)
    ops.record("HASH_START", drive=spec.key, files=n_files, bytes=n_bytes)

    def emit(force: bool = False, done: bool = False) -> None:
        now = time.monotonic()
        if force or now - state["last"] >= 0.5:
            state["last"] = now
            progress(ProgressEvent("hash", spec.display(), files_done=done_files, files_total=n_files,
                                   bytes_done=min(done_bytes, n_bytes) if n_bytes else done_bytes,
                                   bytes_total=n_bytes, current=state["cur"], drive=spec.display(),
                                   drive_done=done))

    emit(force=True)
    for row in catalog.iter_pending_hash(spec.key):
        cancel.check()
        path = os.path.join(spec.root, row["rel_path"])
        state["cur"] = row["rel_path"]

        def on_bytes(n: int) -> None:
            nonlocal done_bytes
            done_bytes += n
            emit()

        before = done_bytes
        try:
            sha, read = sha256_file(path, chunk, cancel, on_bytes)
            if read != (row["size"] or 0):
                done_bytes = before + (row["size"] or 0)
                catalog.set_file_error(row["id"], f"Tamanho mudou durante a leitura ({row['size']} -> {read})")
                errors += 1
                ops.record("HASH_ERROR", drive=spec.key, path=row["rel_path"], error="tamanho mudou")
            else:
                catalog.set_hash(row["id"], sha)
        except OSError as exc:
            errors += 1
            if isinstance(exc, FileNotFoundError):
                msg = VANISHED_MSG + f" [{exc}]"
            else:
                msg = f"Não foi possível ler: {exc}"
            catalog.set_file_error(row["id"], msg)
            log.warning("Falha de leitura: %s: %s", path, exc)
            ops.record("HASH_ERROR", drive=spec.key, path=row["rel_path"], error=str(exc))
            done_bytes = before + (row["size"] or 0)  # contabiliza como processado
        done_files += 1
        if done_files % 25 == 0:
            catalog.commit()
        emit()
    catalog.commit()
    emit(force=True, done=True)
    ops.record("HASH_DONE", drive=spec.key, files=n_files, errors=errors)
    return n_files, n_bytes, errors
