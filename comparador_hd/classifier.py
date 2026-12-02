"""Classificação e geração do plano de cópia (NÃO executa nenhuma cópia).

Regras (por arquivo de origem, caminho relativo P e SHA-256 H):
  * P existe no principal com hash H            -> IDENTICO            (nada a copiar)
  * P existe no principal com hash diferente    -> CONFLITO            (copia p/ _CONFLITOS\\<unidade>\\P)
  * P não existe no principal                   -> AUSENTE             (copia p/ P)
      - se H existe no principal em outro caminho: marca path_diff (categoria 5) e COPIA MESMO ASSIM
        (preserva a estrutura original; nunca elimina duplicados)
  * P já planejado por outra origem com hash H  -> DUPLICADO_MESMO_CAMINHO (mesmo destino, mesmo conteúdo)
  * P já planejado por outra origem, hash dif.  -> CONFLITO
  * falha de leitura                            -> ERRO_LEITURA
  * pasta vazia                                 -> PASTA_VAZIA (recria a pasta)
"""
from __future__ import annotations

import logging
import os
from typing import Callable, Dict, List, Tuple

from .catalog import Catalog, now
from .common import (CAT_AUSENTE, CAT_CONFLITO, CAT_DUP_CAMINHO, CAT_ERRO, CAT_IDENTICO,
                     CAT_PASTA_VAZIA, CONFLICT_DIR, ST_NA, ST_PENDENTE, CancelToken, DriveSpec,
                     ProgressEvent, rel_key)
from .logsetup import OperationJournal


def conflict_rel(spec: DriveSpec, rel: str, n: int = 1) -> str:
    """Caminho dentro do HD principal para uma versão em conflito (n>1 gera sufixo)."""
    if n > 1:
        base, ext = os.path.splitext(rel)
        rel = f"{base} (conflito {n}){ext}"
    return os.path.join(CONFLICT_DIR, spec.tag(), rel)


def classify(catalog: Catalog, main: DriveSpec, sources: List[DriveSpec], cancel: CancelToken,
             progress: Callable[[ProgressEvent], None], ops: OperationJournal,
             log: logging.Logger) -> int:
    analysis_id = int(catalog.get_meta("analysis_id", "0") or 0) + 1
    catalog.clear_plan()
    claims: Dict[str, Tuple[str, str]] = {}      # dest_key -> (sha, drive_key)
    rows: List[tuple] = []
    count = 0
    ts = now()

    def main_row(key: str):
        return catalog.one("SELECT sha256, status FROM files WHERE drive_key=? AND rel_key=? "
                           "AND kind IN ('file','partial')", (main.key, key))

    def main_has_hash(sha: str) -> bool:
        return catalog.one("SELECT 1 FROM files WHERE drive_key=? AND sha256=? LIMIT 1",
                           (main.key, sha)) is not None

    def place_conflict(spec: DriveSpec, rel: str, sha: str) -> Tuple[str, str]:
        """('new'|'same', dest_rel) respeitando o que já existe no principal e no plano."""
        n = 1
        while True:
            cand = conflict_rel(spec, rel, n)
            key = rel_key(cand)
            mr = main_row(key)
            if mr is not None:
                if mr["sha256"] == sha and mr["status"] == "ok":
                    return "same", cand
                n += 1
                continue
            cl = claims.get(key)
            if cl is not None:
                if cl[0] == sha:
                    return "same", cand
                n += 1
                continue
            return "new", cand

    def flush() -> None:
        nonlocal rows
        catalog.insert_plan(rows)
        rows = []

    for spec in sources:
        for r in catalog.iterate_by_id(
                "SELECT * FROM files WHERE drive_key=? AND kind IN ('file','emptydir','dir_error')",
                (spec.key,)):
            cancel.check()
            fid, rel, key, sha = r["id"], r["rel_path"], r["rel_key"], r["sha256"]
            count += 1
            if r["status"] == "error" or (r["kind"] == "file" and not sha):
                rows.append((fid, analysis_id, CAT_ERRO, 0, "none", None, None, r["error"], None,
                             ST_NA, ts))
            elif r["kind"] == "emptydir":
                rows.append((fid, analysis_id, CAT_PASTA_VAZIA, 0, "mkdir", rel, key,
                             "Pasta vazia da origem", None, ST_PENDENTE, ts))
            else:
                mr = main_row(key)
                if mr is not None and mr["status"] == "ok" and mr["sha256"] == sha:
                    rows.append((fid, analysis_id, CAT_IDENTICO, 0, "none", rel, key,
                                 "Já existe no principal, mesmo caminho e SHA-256", sha, ST_NA, ts))
                elif mr is not None:
                    note = ("Mesmo caminho, conteúdo diferente" if mr["status"] == "ok"
                            else "Mesmo caminho; arquivo do principal ilegível (preservado por segurança)")
                    kind, dest = place_conflict(spec, rel, sha)
                    if kind == "same":
                        rows.append((fid, analysis_id, CAT_IDENTICO, 0, "none", dest, rel_key(dest),
                                     "Versão em conflito já preservada em _CONFLITOS", sha, ST_NA, ts))
                    else:
                        claims[rel_key(dest)] = (sha, spec.key)
                        rows.append((fid, analysis_id, CAT_CONFLITO, 0, "copy", dest, rel_key(dest),
                                     note, mr["sha256"], ST_PENDENTE, ts))
                else:
                    cl = claims.get(key)
                    if cl is None:
                        claims[key] = (sha, spec.key)
                        pd = 1 if (r["size"] or 0) > 0 and main_has_hash(sha) else 0
                        note = ("Ausente neste caminho; conteúdo já existe em outro caminho do principal"
                                if pd else "Ausente no principal")
                        rows.append((fid, analysis_id, CAT_AUSENTE, pd, "copy", rel, key, note, None,
                                     ST_PENDENTE, ts))
                    elif cl[0] == sha:
                        rows.append((fid, analysis_id, CAT_DUP_CAMINHO, 0, "none", rel, key,
                                     "Mesmo caminho e conteúdo de outra origem já planejada", sha, ST_NA, ts))
                    else:
                        kind, dest = place_conflict(spec, rel, sha)
                        if kind == "same":
                            rows.append((fid, analysis_id, CAT_DUP_CAMINHO, 0, "none", dest, rel_key(dest),
                                         "Versão em conflito já planejada", sha, ST_NA, ts))
                        else:
                            claims[rel_key(dest)] = (sha, spec.key)
                            rows.append((fid, analysis_id, CAT_CONFLITO, 0, "copy", dest, rel_key(dest),
                                         "Mesmo caminho em outra origem, conteúdo diferente", None,
                                         ST_PENDENTE, ts))
            if len(rows) >= 1000:
                flush()
                progress(ProgressEvent("classificacao", spec.display(), files_done=count))
    flush()
    catalog.recompute_flags()
    catalog.set_meta("analysis_id", analysis_id)
    log.info("Classificação concluída: %d itens (análise #%d)", count, analysis_id)
    ops.record("CLASSIFY_DONE", analysis_id=analysis_id, items=count)
    progress(ProgressEvent("classificacao", "concluída", files_done=count, files_total=count))
    return analysis_id
