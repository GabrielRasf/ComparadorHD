"""Resumo da análise/cópia: totais, espaço necessário x disponível, completude."""
from __future__ import annotations

import shutil
from typing import Callable, Dict, List

from .catalog import Catalog
from .common import (CAT_AUSENTE, CAT_CONFLITO, CAT_DUP_CAMINHO, CAT_ERRO, CAT_IDENTICO,
                     CAT_PASTA_VAZIA, DriveSpec)
from .drives import cluster_size


def vanished_count(catalog: Catalog) -> int:
    """Arquivos listados na varredura mas inexistentes na hora do hash: o disco mudou durante a análise."""
    return int(catalog.scalar("SELECT COUNT(*) FROM files WHERE status='error' AND "
                              "(error LIKE 'Arquivo desapareceu%' OR error LIKE '%[Errno 2]%' "
                              "OR error LIKE '%WinError 2]%' OR error LIKE '%WinError 3]%')"))


def compute_summary(catalog: Catalog, main: DriveSpec, sources: List[DriveSpec], reserve_bytes: int,
                    free_space_fn: Callable[[str], int] | None = None) -> Dict[str, object]:
    q = catalog.scalar
    mk = main.key
    src_keys = [s.key for s in sources]
    ph = ",".join("?" * len(src_keys))
    s: Dict[str, object] = {}

    s["unidades_origem"] = ", ".join(sp.display() for sp in sources)
    s["unidade_principal"] = main.display()
    s["examinados_origens"] = q(f"SELECT COUNT(*) FROM files WHERE kind='file' AND drive_key IN ({ph})", src_keys)
    s["examinados_principal"] = q("SELECT COUNT(*) FROM files WHERE kind='file' AND drive_key=?", (mk,))
    s["examinados_total"] = int(s["examinados_origens"]) + int(s["examinados_principal"])
    s["bytes_origens"] = q(f"SELECT SUM(size) FROM files WHERE kind='file' AND drive_key IN ({ph})", src_keys)
    s["bytes_principal"] = q("SELECT SUM(size) FROM files WHERE kind='file' AND drive_key=?", (mk,))
    s["ocultos_origens"] = q(f"SELECT COUNT(*) FROM files WHERE kind='file' AND hidden=1 AND drive_key IN ({ph})", src_keys)
    s["ocultos_principal"] = q("SELECT COUNT(*) FROM files WHERE kind='file' AND hidden=1 AND drive_key=?", (mk,))
    s["ignorados"] = q("SELECT COUNT(*) FROM files WHERE status='ignored'")
    s["temporarios_no_principal"] = q("SELECT COUNT(*) FROM files WHERE kind='partial' AND drive_key=?", (mk,))

    def cat(c: str) -> int:
        return int(q("SELECT COUNT(*) FROM plan WHERE category=?", (c,)))

    s["cat1_identicos"] = cat(CAT_IDENTICO)
    s["cat2_ausentes"] = cat(CAT_AUSENTE)
    s["cat3_conflitos"] = cat(CAT_CONFLITO)
    s["cat4_duplicados_entre_hds_arquivos"] = q("SELECT COUNT(*) FROM plan WHERE dup=1")
    dg = catalog.one(
        "SELECT COUNT(*), COALESCE(SUM(cnt_bytes),0) FROM ("
        " SELECT sha256, MAX(size)*(COUNT(*)-1) AS cnt_bytes FROM files WHERE sha256 IS NOT NULL AND size>0 "
        " AND kind='file' GROUP BY sha256 HAVING COUNT(DISTINCT drive_key)>1)")
    s["cat4_duplicados_entre_hds_grupos"] = int(dg[0])
    s["cat4_bytes_redundantes"] = int(dg[1])
    s["cat5_caminhos_diferentes"] = q("SELECT COUNT(*) FROM plan WHERE path_diff=1")
    s["cat6_nao_lidos"] = q(f"SELECT COUNT(*) FROM files WHERE status='error' AND drive_key IN ({ph})", src_keys)
    s["sumiram_durante_analise"] = vanished_count(catalog)
    s["nao_lidos_principal"] = q("SELECT COUNT(*) FROM files WHERE status='error' AND drive_key=?", (mk,))
    s["duplicados_mesmo_caminho"] = cat(CAT_DUP_CAMINHO)
    s["pastas_vazias"] = cat(CAT_PASTA_VAZIA)

    s["a_copiar_arquivos"] = q("SELECT COUNT(*) FROM plan WHERE action='copy'")
    s["a_copiar_bytes"] = q("SELECT SUM(f.size) FROM plan p JOIN files f ON f.id=p.file_id WHERE p.action='copy'")
    s["ausentes_bytes"] = q("SELECT SUM(f.size) FROM plan p JOIN files f ON f.id=p.file_id WHERE p.category=?",
                            (CAT_AUSENTE,))
    s["conflitos_bytes"] = q("SELECT SUM(f.size) FROM plan p JOIN files f ON f.id=p.file_id WHERE p.category=?",
                             (CAT_CONFLITO,))

    s["copiados_verificados"] = q("SELECT COUNT(*) FROM plan WHERE action='copy' AND state='VERIFICADO'")
    s["copiados_bytes"] = q("SELECT SUM(f.size) FROM plan p JOIN files f ON f.id=p.file_id "
                            "WHERE p.action='copy' AND p.state='VERIFICADO'")
    s["falhas_copia"] = q("SELECT COUNT(*) FROM plan WHERE state='FALHOU'")
    s["pendentes_copia"] = q("SELECT COUNT(*) FROM plan WHERE action='copy' AND state IN ('PENDENTE','COPIANDO')")

    cluster = cluster_size(main.root) if main.check_identity else 4096
    pf, pb, pa = catalog.pending_bytes(cluster)
    s["necessario_pendente_arquivos"] = pf
    s["necessario_pendente_bytes"] = pb
    s["necessario_pendente_alocado"] = pa
    s["margem_seguranca_bytes"] = reserve_bytes
    free_fn = free_space_fn or (lambda r: shutil.disk_usage(r).free)
    try:
        free = int(free_fn(main.root))
    except OSError:
        free = 0
    s["disponivel_principal_bytes"] = free
    s["espaco_suficiente"] = free >= pa + reserve_bytes

    uncovered = catalog.scalar(
        "SELECT COUNT(*) FROM plan p JOIN files f ON f.id=p.file_id WHERE f.kind='file' AND p.category<>? AND "
        "NOT (p.category=? OR (p.action='copy' AND p.state='VERIFICADO') OR "
        "(p.category=? AND EXISTS(SELECT 1 FROM plan p2 WHERE p2.dest_key=p.dest_key AND p2.action='copy' "
        " AND p2.state='VERIFICADO')))", (CAT_ERRO, CAT_IDENTICO, CAT_DUP_CAMINHO))
    s["sem_cobertura"] = uncovered
    s["erros_total"] = int(s["cat6_nao_lidos"]) + int(s["nao_lidos_principal"]) + int(s["falhas_copia"])
    s["consolidacao_completa"] = (uncovered == 0 and int(s["cat6_nao_lidos"]) == 0 and int(s["falhas_copia"]) == 0)
    return s
