"""Orquestração: análise (somente leitura) e cópia (somente após autorização)."""
from __future__ import annotations

import logging
import os
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Dict, List, Optional

from .catalog import Catalog
from .classifier import classify
from .common import CancelToken, DriveSpec, ProgressEvent, SpaceError, strip_long
from .config import Config
from .copier import CopyAuthorization, CopyResult, run_copy, verify_copied
from .hasher import hash_pending
from .logsetup import OperationJournal
from .progress import MultiProgress
from .reports import generate_reports
from .safe_fs import SafetyError, _is_within, _norm
from .scanner import scan_drive

ProgressFn = Callable[[ProgressEvent], None]


def validate_environment(cfg: Config, main: DriveSpec, sources: List[DriveSpec]) -> None:
    """Regras de segurança de configuração (executadas antes de qualquer varredura)."""
    if any(s.key == main.key for s in sources):
        raise SafetyError("O HD principal não pode estar entre as origens.")
    data = _norm(cfg.data_dir)
    for sp in [main] + sources:
        if _is_within(data, _norm(sp.root)):
            raise SafetyError(
                f"A pasta de dados ({cfg.data_dir}) está dentro de {sp.display()}. "
                "Banco, logs e relatórios devem ficar em disco local fora das unidades analisadas.")
    for s in sources:
        if _is_within(_norm(main.root), _norm(s.root)) or _is_within(_norm(s.root), _norm(main.root)):
            raise SafetyError("HD principal e origem se sobrepõem.")


def run_analysis(cfg: Config, main: DriveSpec, sources: List[DriveSpec], catalog: Catalog,
                 cancel: CancelToken, progress: ProgressFn, ops: OperationJournal, log: logging.Logger,
                 free_space_fn: Optional[Callable[[str], int]] = None) -> Dict[str, object]:
    """ETAPAS 1 e 2 — nunca escreve em nenhuma unidade analisada."""
    validate_environment(cfg, main, sources)
    all_specs = [main] + sources
    catalog.forget_other_drives([s.key for s in all_specs])
    catalog.set_meta("analysis_complete", "")
    for sp in all_specs:
        try:
            du = shutil.disk_usage(sp.root)
            catalog.register_drive(sp, du.total, du.free)
        except OSError:
            catalog.register_drive(sp)
    ops.record("ANALYSIS_START", main=main.letter, sources=[s.letter for s in sources])
    log.info("=== ANÁLISE (somente leitura) === principal=%s origens=%s", main.display(),
             ", ".join(s.display() for s in sources))

    scan_id = catalog.next_scan_id()
    workers = max(1, int(cfg.parallel_drives))

    scan_mp = MultiProgress("varredura", all_specs, progress)
    scan_mp.begin()

    def _scan(sp: DriveSpec):
        return scan_drive(sp, catalog, scan_id, cancel, scan_mp.callback(sp), ops, log, cfg.ignore_root_names)

    if workers == 1:
        for sp in all_specs:
            _scan(sp)
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for f in [ex.submit(_scan, sp) for sp in all_specs]:
                f.result()

    # SHA-256 de TODOS os arquivos (origens e principal); cache validado por tamanho+mtime.
    hash_totals = {sp.key: catalog.pending_hash_stats(sp.key) for sp in all_specs}
    hash_mp = MultiProgress("hash", all_specs, progress, hash_totals)
    hash_mp.begin()
    if workers == 1:
        for sp in all_specs:
            hash_pending(sp, catalog, cfg.chunk_size, cancel, hash_mp.callback(sp), ops, log)
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for f in [ex.submit(hash_pending, sp, catalog, cfg.chunk_size, cancel, hash_mp.callback(sp),
                                ops, log) for sp in all_specs]:
                f.result()

    classify(catalog, main, sources, cancel, progress, ops, log)

    progress(ProgressEvent("relatorio", "Gerando relatórios"))
    paths = generate_reports(catalog, main, sources, cfg.reserve_bytes, cfg.data_dir, "analise", free_space_fn)
    catalog.set_meta("analysis_complete", catalog.get_meta("analysis_id"))
    catalog.set_meta("last_report_dir", paths["dir"])
    ops.record("ANALYSIS_DONE", report_dir=paths["dir"])
    log.info("Análise concluída. Relatórios em %s", paths["dir"])
    return paths


def run_copy_phase(auth: CopyAuthorization, cfg: Config, main: DriveSpec, sources: List[DriveSpec],
                   catalog: Catalog, cancel: CancelToken, progress: ProgressFn, ops: OperationJournal,
                   log: logging.Logger, free_space_fn: Optional[Callable[[str], int]] = None,
                   reverify: bool = True) -> tuple[CopyResult, Dict[str, object]]:
    """ETAPA 3 — exige CopyAuthorization (confirmação explícita)."""
    validate_environment(cfg, main, sources)
    ops.record("CONFIRMATION", analysis_id=auth.analysis_id)
    kwargs = {"free_space_fn": free_space_fn} if free_space_fn else {}
    result = CopyResult()
    notes: List[str] = []
    try:
        result = run_copy(auth, catalog, main, sources, cfg, cancel, progress, ops, log, **kwargs)
    except SpaceError as exc:
        result.stopped_reason = f"Cópia NÃO iniciada: {exc}"
    if result.stopped_reason:
        notes.append(result.stopped_reason)
    if reverify and not cancel.is_set() and result.verified:
        try:
            _ok, bad = verify_copied(catalog, main, cfg.chunk_size, cancel, progress, ops, log)
            if bad:
                notes.append(f"{bad} arquivo(s) falharam na reverificação final.")
        except Exception as exc:  # cancelamento etc.
            notes.append(f"Reverificação interrompida: {exc}")
    paths = generate_reports(catalog, main, sources, cfg.reserve_bytes, cfg.data_dir, "copia",
                             free_space_fn, notes)
    catalog.set_meta("last_report_dir", paths["dir"])
    return result, paths
