"""Cópia segura, verificada e retomável.

Fluxo por arquivo: [destino livre?] -> grava em '<destino>.cmphd.part' (modo exclusivo) calculando
SHA-256 da origem durante a leitura -> fsync -> relê o .part e confere SHA-256 -> rename atômico
(sem sobrescrita) -> restaura data/atributos -> registra VERIFICADO no banco.
"""
from __future__ import annotations

import errno
import hashlib
import logging
import os
import shutil
from dataclasses import dataclass, field
from typing import Callable, List, Optional

from .catalog import Catalog
from .common import (CAT_CONFLITO, CONFIRM_WORD, PART_SUFFIX, ST_COPIANDO, ST_FALHOU, ST_PENDENTE, ST_VERIFICADO,
                     CancelToken, Cancelled, DriveSpec, ProgressEvent, SpaceError, human_size, to_long)
from .classifier import conflict_rel
from .common import rel_key
from .drives import cluster_size, probe_serial
from .hasher import sha256_file
from .logsetup import OperationJournal
from .planner import vanished_count
from .safe_fs import SafetyError, SafeWriter

_TOKEN = object()


class CopyAuthorization:
    """Só pode ser criada por `authorize_copy` (confirmação explícita do usuário)."""

    def __init__(self, token: object, analysis_id: str) -> None:
        if token is not _TOKEN:
            raise PermissionError("Autorização de cópia só pode ser criada por authorize_copy().")
        self.analysis_id = analysis_id


def authorize_copy(catalog: Catalog, typed_text: str, reviewed_report: bool) -> CopyAuthorization:
    if not reviewed_report:
        raise PermissionError("É necessário confirmar que o relatório da análise foi revisado.")
    if (typed_text or "").strip() != CONFIRM_WORD:
        raise PermissionError(f"Confirmação inválida: digite exatamente {CONFIRM_WORD}.")
    aid = catalog.get_meta("analysis_id")
    if not aid or catalog.get_meta("analysis_complete") != aid:
        raise PermissionError("Nenhuma análise concluída: execute a análise antes de copiar.")
    gone = vanished_count(catalog)
    if gone:
        raise PermissionError(
            f"{gone} arquivo(s) sumiram durante a análise (algum HD foi alterado enquanto era analisado). "
            "Refaça a análise sem mexer nos HDs antes de copiar.")
    return CopyAuthorization(_TOKEN, aid)


@dataclass
class CopyResult:
    verified: int = 0
    already_present: int = 0
    dirs_created: int = 0
    failed: int = 0
    bytes_copied: int = 0
    stopped_reason: str = ""
    errors: List[str] = field(default_factory=list)


def verify_identity(catalog: Catalog, specs: List[DriveSpec]) -> None:
    """Garante que cada letra ainda aponta para o MESMO volume analisado (nº de série)."""
    for spec in specs:
        if not spec.check_identity:
            continue
        saved = catalog.drive(spec.key)
        if saved is None:
            raise SafetyError(f"Unidade {spec.display()} não consta na análise. Refaça a análise.")
        current = probe_serial(spec.root)
        if not current or current != saved["serial"]:
            raise SafetyError(
                f"A unidade {spec.letter} não corresponde mais ao volume analisado "
                f"(série atual '{current}', analisada '{saved['serial']}'). "
                "As letras mudaram ou o disco foi trocado: refaça a análise.")


def _free_default(root: str) -> int:
    return shutil.disk_usage(root).free


def run_copy(auth: CopyAuthorization, catalog: Catalog, main: DriveSpec, sources: List[DriveSpec],
             cfg, cancel: CancelToken, progress: Callable[[ProgressEvent], None],
             ops: OperationJournal, log: logging.Logger,
             free_space_fn: Callable[[str], int] = _free_default) -> CopyResult:
    if not isinstance(auth, CopyAuthorization):
        raise PermissionError("Cópia exige autorização explícita.")
    if catalog.get_meta("analysis_id") != auth.analysis_id:
        raise PermissionError("A análise mudou desde a confirmação. Confirme novamente.")

    result = CopyResult()
    specs_by_key = {s.key: s for s in sources}
    verify_identity(catalog, [main] + sources)
    writer = SafeWriter(main.root, [s.root for s in sources])

    rows = catalog.pending_copy_rows()
    cluster = cluster_size(main.root) if main.check_identity else 4096
    n_files, n_bytes, n_alloc = catalog.pending_bytes(cluster)
    free = free_space_fn(main.root)
    ops.record("COPY_START", analysis_id=auth.analysis_id, files=n_files, bytes=n_bytes,
               alloc_estimate=n_alloc, free=free)
    log.info("Cópia iniciada: %d arquivos, %s (alocado estimado %s), livre %s",
             n_files, human_size(n_bytes), human_size(n_alloc), human_size(free))
    if free < n_alloc + cfg.reserve_bytes:
        msg = (f"Espaço insuficiente no HD principal: necessário {human_size(n_alloc)} + margem "
               f"{human_size(cfg.reserve_bytes)}, disponível {human_size(free)}. Nada foi copiado.")
        ops.record("COPY_ABORT_SPACE", needed=n_alloc, free=free)
        log.error(msg)
        raise SpaceError(msg)

    done_files = 0
    try:
        for row in rows:
            cancel.check()
            spec = specs_by_key.get(row["drive_key"])
            if spec is None:
                continue
            try:
                _process_row(row, spec, main, writer, catalog, cfg, cancel, progress, ops, log, result,
                             free_space_fn, n_bytes, n_files, done_files)
            except (Cancelled, SpaceError):
                raise
            except Exception as exc:  # falha isolada: registra e segue
                msg = f"{row['rel_path']}: {exc}"
                result.failed += 1
                result.errors.append(msg)
                catalog.set_state(row["file_id"], ST_FALHOU, error=str(exc))
                ops.record("COPY_ERROR", drive=row["drive_key"], path=row["rel_path"], error=str(exc))
                log.error("Erro ao copiar %s", msg)
            done_files += 1
    except Cancelled:
        result.stopped_reason = "Cancelado pelo usuário"
    except SpaceError as exc:
        result.stopped_reason = f"Espaço insuficiente: {exc}"
        log.error("Cópia interrompida por falta de espaço: %s", exc)
    ops.record("COPY_END", verified=result.verified, already=result.already_present,
               failed=result.failed, bytes=result.bytes_copied, stopped=result.stopped_reason)
    log.info("Cópia finalizada: %d verificados, %d já presentes, %d falhas, %s. %s", result.verified,
             result.already_present, result.failed, human_size(result.bytes_copied), result.stopped_reason)
    return result


def _candidates(row, dest_rel: str, spec: DriveSpec):
    """Destino original e, se ocupado, versões em _CONFLITOS (sem sobrescrever nada)."""
    yield dest_rel
    n = 1
    while n < 1000:
        cand = conflict_rel(spec, row["rel_path"], n)
        if cand != dest_rel:
            yield cand
        n += 1


def _process_row(row, spec, main, writer: SafeWriter, catalog: Catalog, cfg, cancel, progress, ops, log,
                 result: CopyResult, free_space_fn, total_bytes, total_files, done_files) -> None:
    fid = row["file_id"]
    if row["action"] == "mkdir":
        final = writer.dest_path(row["dest_rel"])
        writer.make_dirs(final)
        catalog.set_state(fid, ST_VERIFICADO)
        result.dirs_created += 1
        ops.record("MKDIR", drive=row["drive_key"], dest=row["dest_rel"])
        return

    sha = row["sha256"]
    src = os.path.join(spec.root, row["rel_path"])
    was_copying = row["state"] == ST_COPIANDO
    catalog.set_state(fid, ST_COPIANDO)

    # ---- escolhe destino livre (nunca sobrescreve)
    chosen_rel: Optional[str] = None
    final = ""
    for i, rel in enumerate(_candidates(row, row["dest_rel"], spec)):
        final = writer.dest_path(rel)
        if i > 0 and catalog.dest_key_taken(rel_key(rel), fid):
            continue
        part_path = final + PART_SUFFIX
        if writer.exists(part_path) and was_copying and rel == row["dest_rel"]:
            writer.discard_part(part_path)          # sobra de execução interrompida (nosso)
            ops.record("PART_CLEANED", path=rel)
        if writer.exists(final):
            same = False
            if os.path.isfile(to_long(final)):
                try:
                    same = sha256_file(final, cfg.chunk_size, cancel)[0] == sha
                except OSError:
                    same = False
            if same:
                catalog.set_state(fid, ST_VERIFICADO, dest_sha=sha, dest_rel=rel,
                                  note="Já existia idêntico no destino (retomada)")
                result.already_present += 1
                ops.record("COPY_ALREADY_PRESENT", drive=row["drive_key"], path=row["rel_path"], dest=rel)
                return
            continue                                   # ocupado: tenta _CONFLITOS
        try:
            writer.make_dirs(os.path.dirname(final))
        except (FileExistsError, NotADirectoryError):
            continue                                   # um componente do caminho é arquivo
        chosen_rel = rel
        break
    if chosen_rel is None:
        raise RuntimeError("Não foi possível encontrar destino livre")
    if chosen_rel != row["dest_rel"]:
        catalog.set_state(fid, ST_COPIANDO, dest_rel=chosen_rel, category=CAT_CONFLITO,
                          note="Destino ocupado no momento da cópia; versão preservada em _CONFLITOS")
        ops.record("CONFLICT_REROUTE", drive=row["drive_key"], path=row["rel_path"], dest=chosen_rel)

    size = row["size"] or 0
    if free_space_fn(main.root) < size + cfg.per_file_reserve_bytes:
        raise SpaceError(f"sem espaço para {row['rel_path']} ({human_size(size)})")

    ops.record("COPY_FILE_START", drive=row["drive_key"], path=row["rel_path"], dest=chosen_rel, size=size)
    part, out = writer.open_part(final)
    h = hashlib.sha256()
    copied = 0
    try:
        try:
            with open(to_long(src), "rb", buffering=0) as inp:
                while True:
                    cancel.check()
                    buf = inp.read(cfg.chunk_size)
                    if not buf:
                        break
                    h.update(buf)
                    out.write(buf)
                    copied += len(buf)
                    progress(ProgressEvent("copia", spec.display(), files_done=done_files,
                                           files_total=total_files,
                                           bytes_done=result.bytes_copied + copied,
                                           bytes_total=total_bytes, current=row["rel_path"]))
            out.flush()
            os.fsync(out.fileno())
        finally:
            out.close()
    except Cancelled:
        writer.discard_part(part)
        catalog.set_state(fid, ST_PENDENTE)
        raise
    except OSError as exc:
        writer.discard_part(part)
        if exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) in (112, 39):
            catalog.set_state(fid, ST_PENDENTE)
            raise SpaceError(f"disco cheio ao gravar {row['rel_path']}") from exc
        raise

    src_hash = h.hexdigest()
    if src_hash != sha:
        writer.discard_part(part)
        raise RuntimeError(f"Origem alterada desde a análise (SHA atual {src_hash[:12]}…, analisado {sha[:12]}…)")
    part_hash, part_size = sha256_file(part, cfg.chunk_size, cancel)
    if part_hash != sha or part_size != copied:
        writer.discard_part(part)
        raise RuntimeError("Verificação pós-cópia falhou (SHA-256 do destino difere da origem)")
    try:
        writer.commit_part(part, final)
    except FileExistsError:
        writer.discard_part(part)
        raise RuntimeError("Destino passou a existir durante a cópia; nada foi sobrescrito")
    try:
        writer.apply_metadata(final, row["mtime_ns"], row["attrs"])
    except OSError as exc:
        log.warning("Cópia verificada, mas não foi possível restaurar data/atributos de %s: %s", final, exc)
        ops.record("META_WARNING", dest=chosen_rel, error=str(exc))
    catalog.set_state(fid, ST_VERIFICADO, dest_sha=part_hash)
    result.verified += 1
    result.bytes_copied += copied
    ops.record("COPY_VERIFIED", drive=row["drive_key"], path=row["rel_path"], dest=chosen_rel,
               size=copied, sha256=part_hash)


def verify_copied(catalog: Catalog, main: DriveSpec, chunk: int, cancel: CancelToken,
                  progress: Callable[[ProgressEvent], None], ops: OperationJournal,
                  log: logging.Logger) -> tuple[int, int]:
    """Releitura (somente leitura) de todos os arquivos copiados, conferindo o SHA-256 outra vez."""
    rows = catalog.query(
        "SELECT p.file_id, p.dest_rel, f.sha256, f.size FROM plan p JOIN files f ON f.id=p.file_id "
        "WHERE p.action='copy' AND p.state='VERIFICADO'")
    total = len(rows)
    ok = bad = 0
    for i, r in enumerate(rows, 1):
        cancel.check()
        path = os.path.join(main.root, r["dest_rel"])
        try:
            sha, _ = sha256_file(path, chunk, cancel)
            good = sha == r["sha256"]
            err = None if good else "SHA-256 divergente na reverificação"
        except OSError as exc:
            good, err = False, f"Ilegível na reverificação: {exc}"
        if good:
            ok += 1
        else:
            bad += 1
            catalog.set_state(r["file_id"], ST_FALHOU, error=err)
            ops.record("REVERIFY_FAIL", dest=r["dest_rel"], error=err)
            log.error("Reverificação falhou: %s (%s)", path, err)
        if i % 20 == 0:
            progress(ProgressEvent("verificacao", "Reverificando cópias", files_done=i, files_total=total,
                                   current=r["dest_rel"]))
    ops.record("REVERIFY_DONE", ok=ok, bad=bad)
    progress(ProgressEvent("verificacao", "Reverificação concluída", files_done=total, files_total=total))
    return ok, bad
