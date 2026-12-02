"""Varredura recursiva SOMENTE LEITURA de uma unidade, gravando metadados no catálogo."""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Callable, List

from .catalog import Catalog
from .common import (ATTR_HIDDEN, ATTR_REPARSE, ATTR_SYSTEM, PART_SUFFIX, CancelToken, DriveSpec,
                     ProgressEvent, rel_key, split_ext, to_long)
from .logsetup import OperationJournal

BATCH = 2000


@dataclass
class ScanStats:
    files: int = 0
    bytes: int = 0
    dirs: int = 0
    hidden: int = 0
    errors: int = 0
    ignored: int = 0
    empty_dirs: int = 0


def scan_drive(spec: DriveSpec, catalog: Catalog, scan_id: int, cancel: CancelToken,
               progress: Callable[[ProgressEvent], None], ops: OperationJournal,
               log: logging.Logger, ignore_root_names: List[str]) -> ScanStats:
    ignore = {n.casefold() for n in ignore_root_names}
    stats = ScanStats()
    batch: List[dict] = []
    stack: List[str] = [""]          # caminhos relativos de diretórios pendentes
    last_emit = [0.0]
    progress(ProgressEvent("varredura", spec.display(), drive=spec.display()))
    log.info("Varredura iniciada: %s (%s)", spec.display(), spec.root)
    ops.record("SCAN_START", drive=spec.key, letter=spec.letter, root=spec.root, role=spec.role)

    def flush() -> None:
        nonlocal batch
        catalog.upsert_entries(spec.key, scan_id, batch)
        batch = []

    def add(**e) -> None:
        batch.append(e)
        if len(batch) >= BATCH:
            flush()

    while stack:
        cancel.check()
        rel_dir = stack.pop()
        abs_dir = os.path.join(spec.root, rel_dir) if rel_dir else spec.root
        try:
            it = os.scandir(to_long(abs_dir))
        except OSError as exc:
            stats.errors += 1
            msg = f"Pasta ilegível: {exc}"
            log.warning("%s: %s", abs_dir, msg)
            ops.record("SCAN_ERROR", drive=spec.key, path=rel_dir, error=str(exc))
            add(rel_path=rel_dir or "\\", rel_key=rel_key(rel_dir or "\\"), name=os.path.basename(rel_dir),
                kind="dir_error", status="error", error=msg)
            continue
        stats.dirs += 1
        n_children = 0
        with it:
            while True:
                try:
                    entry = next(it)
                except StopIteration:
                    break
                except OSError as exc:
                    stats.errors += 1
                    add(rel_path=rel_dir or "\\", rel_key=rel_key((rel_dir or "\\") + "\\<<erro-leitura>>"),
                        name="", kind="dir_error", status="error", error=f"Erro ao listar pasta: {exc}")
                    break
                n_children += 1
                name = entry.name
                rel = os.path.join(rel_dir, name) if rel_dir else name
                try:
                    st = entry.stat(follow_symlinks=False)
                    attrs = getattr(st, "st_file_attributes", 0)
                    is_dir = entry.is_dir(follow_symlinks=False)
                    is_file = entry.is_file(follow_symlinks=False)
                except OSError as exc:
                    stats.errors += 1
                    ops.record("SCAN_ERROR", drive=spec.key, path=rel, error=str(exc))
                    add(rel_path=rel, rel_key=rel_key(rel), name=name, ext=split_ext(name), kind="file",
                        status="error", error=f"Falha ao obter atributos: {exc}")
                    continue
                if attrs & ATTR_REPARSE:
                    stats.ignored += 1
                    add(rel_path=rel, rel_key=rel_key(rel), name=name, kind="ignored", status="ignored",
                        attrs=attrs, error="Link/junction/ponto de reanálise (não seguido)")
                    continue
                if is_dir:
                    if not rel_dir and name.casefold() in ignore:
                        stats.ignored += 1
                        add(rel_path=rel, rel_key=rel_key(rel), name=name, kind="ignored", status="ignored",
                            attrs=attrs, error="Pasta de sistema ignorada")
                        continue
                    stack.append(rel)
                    continue
                if not is_file:
                    stats.ignored += 1
                    add(rel_path=rel, rel_key=rel_key(rel), name=name, kind="ignored", status="ignored",
                        attrs=attrs, error="Tipo de entrada não suportado")
                    continue
                hidden = 1 if attrs & ATTR_HIDDEN else 0
                system = 1 if attrs & ATTR_SYSTEM else 0
                kind = "partial" if (spec.role == "main" and name.endswith(PART_SUFFIX)) else "file"
                stats.files += 1
                stats.bytes += st.st_size
                stats.hidden += hidden
                add(rel_path=rel, rel_key=rel_key(rel), name=name, ext=split_ext(name), kind=kind,
                    size=st.st_size, mtime_ns=st.st_mtime_ns, attrs=attrs, hidden=hidden, system=system)
                if time.monotonic() - last_emit[0] >= 0.5:
                    last_emit[0] = time.monotonic()
                    progress(ProgressEvent("varredura", f"{spec.display()}", files_done=stats.files,
                                           bytes_done=stats.bytes, current=rel, drive=spec.display()))
                    cancel.check()
        if n_children == 0 and rel_dir:
            stats.empty_dirs += 1
            add(rel_path=rel_dir, rel_key=rel_key(rel_dir), name=os.path.basename(rel_dir),
                kind="emptydir", size=0)
    flush()
    removed = catalog.purge_unseen(spec.key, scan_id)
    catalog.mark_drive_scanned(spec.key)
    progress(ProgressEvent("varredura", f"{spec.display()} concluída", files_done=stats.files,
                           bytes_done=stats.bytes, drive=spec.display(), drive_done=True))
    log.info("Varredura concluída: %s — %d arquivos, %d bytes, %d erros, %d ignorados, %d removidos do cache",
             spec.display(), stats.files, stats.bytes, stats.errors, stats.ignored, removed)
    ops.record("SCAN_DONE", drive=spec.key, files=stats.files, bytes=stats.bytes, errors=stats.errors,
               ignored=stats.ignored, hidden=stats.hidden, stale_removed=removed)
    return stats
