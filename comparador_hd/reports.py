"""Relatórios CSV (UTF-8 com BOM, separador ';' para Excel pt-BR) e TXT."""
from __future__ import annotations

import csv
import os
from datetime import datetime
from typing import Callable, Dict, List

from .catalog import Catalog
from .common import DriveSpec, human_size
from .planner import compute_summary

DELIM = ";"


def read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8-sig") as fh:
        return fh.read()


def _iso(ns) -> str:
    if not ns:
        return ""
    try:
        return datetime.fromtimestamp(ns / 1e9).isoformat(sep=" ", timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return ""


def _writer(path: str, header: List[str]):
    fh = open(path, "w", newline="", encoding="utf-8-sig")
    w = csv.writer(fh, delimiter=DELIM, quoting=csv.QUOTE_MINIMAL)
    w.writerow(header)
    return fh, w


def _paged(catalog: Catalog, sql: str, params=()):
    return catalog.iterate_by_id(sql, params, batch=5000, id_col="f.id", row_key="fid")


def generate_reports(catalog: Catalog, main: DriveSpec, sources: List[DriveSpec], reserve_bytes: int,
                     data_dir: str, phase: str, free_space_fn: Callable[[str], int] | None = None,
                     extra_notes: List[str] | None = None) -> Dict[str, str]:
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    out = os.path.join(data_dir, "relatorios", f"{stamp}_{phase}")
    os.makedirs(out, exist_ok=True)
    summary = compute_summary(catalog, main, sources, reserve_bytes, free_space_fn)
    paths: Dict[str, str] = {}

    drives = {d["drive_key"]: d for d in catalog.drives()}

    def drv(row) -> tuple:
        d = drives.get(row["drive_key"])
        return (d["letter"], d["role"], d["label"], d["serial"], d["root"]) if d else ("", "", "", "", "")

    # ------------------------------------------------------------ arquivos.csv
    p = os.path.join(out, "arquivos.csv"); paths["arquivos"] = p
    fh, w = _writer(p, ["unidade", "papel", "rotulo", "serie_volume", "caminho_relativo", "caminho_completo",
                        "nome", "extensao", "tamanho_bytes", "data_modificacao", "oculto", "sistema", "sha256",
                        "tipo", "status_leitura", "categoria", "caminho_diferente", "duplicado_entre_hds",
                        "acao", "destino_no_principal", "estado_copia", "sha256_destino", "observacao", "erro"])
    with fh:
        sql = ("SELECT f.id AS fid, f.*, p.category, p.path_diff, p.dup, p.action, p.dest_rel, p.state, "
               "p.dest_sha256, p.note, p.copy_error FROM files f LEFT JOIN plan p ON p.file_id=f.id WHERE 1=1")
        for r in _paged(catalog, sql):
            letter, role, label, serial, root = drv(r)
            w.writerow([letter, role, label, serial, r["rel_path"], os.path.join(root, r["rel_path"]),
                        r["name"], r["ext"], r["size"], _iso(r["mtime_ns"]),
                        "sim" if r["hidden"] else "não", "sim" if r["system"] else "não", r["sha256"] or "",
                        r["kind"], r["status"], r["category"] or ("(HD principal)" if role == "main" else ""),
                        "sim" if r["path_diff"] else "", "sim" if r["dup"] else "",
                        r["action"] or "", r["dest_rel"] or "", r["state"] or "", r["dest_sha256"] or "",
                        r["note"] or "", r["error"] or r["copy_error"] or ""])

    # ------------------------------------------------------------ erros.csv
    p = os.path.join(out, "erros.csv"); paths["erros"] = p
    fh, w = _writer(p, ["origem_do_erro", "unidade", "caminho_relativo", "tipo", "erro"])
    with fh:
        for r in catalog.query("SELECT * FROM files WHERE status='error' ORDER BY drive_key, rel_key"):
            letter, role, *_ = drv(r)
            w.writerow(["leitura/varredura", letter, r["rel_path"], r["kind"], r["error"]])
        for r in catalog.query("SELECT f.drive_key, f.rel_path, p.copy_error FROM plan p JOIN files f ON f.id=p.file_id "
                               "WHERE p.state='FALHOU'"):
            w.writerow(["cópia", drv(r)[0], r["rel_path"], "file", r["copy_error"]])

    # ------------------------------------------------------------ conflitos.csv
    p = os.path.join(out, "conflitos.csv"); paths["conflitos"] = p
    fh, w = _writer(p, ["unidade_origem", "rotulo", "serie_volume", "caminho_origem", "tamanho_bytes",
                        "sha256_origem", "sha256_principal", "destino_em_conflitos", "estado_copia", "observacao"])
    with fh:
        for r in catalog.query(
                "SELECT f.*, p.main_sha256, p.dest_rel, p.state, p.note FROM plan p JOIN files f ON f.id=p.file_id "
                "WHERE p.category='CONFLITO' ORDER BY f.drive_key, f.rel_key"):
            letter, _role, label, serial, _root = drv(r)
            w.writerow([letter, label, serial, r["rel_path"], r["size"], r["sha256"], r["main_sha256"] or "",
                        r["dest_rel"], r["state"], r["note"]])

    # ------------------------------------------------------------ duplicados.csv
    p = os.path.join(out, "duplicados.csv"); paths["duplicados"] = p
    fh, w = _writer(p, ["sha256", "tamanho_bytes", "unidade", "papel", "rotulo", "caminho_relativo"])
    with fh:
        for r in catalog.query(
                "SELECT f.* FROM files f WHERE f.kind='file' AND f.size>0 AND f.sha256 IN ("
                " SELECT sha256 FROM files WHERE sha256 IS NOT NULL AND size>0 AND kind='file' GROUP BY sha256 "
                " HAVING COUNT(DISTINCT drive_key)>1) ORDER BY f.sha256, f.drive_key, f.rel_key"):
            letter, role, label, _s, _r = drv(r)
            w.writerow([r["sha256"], r["size"], letter, role, label, r["rel_path"]])

    # ------------------------------------------------------------ caminhos_diferentes.csv
    p = os.path.join(out, "caminhos_diferentes.csv"); paths["caminhos_diferentes"] = p
    fh, w = _writer(p, ["unidade_origem", "caminho_origem", "tamanho_bytes", "sha256",
                        "exemplo_de_caminho_ja_no_principal", "acao"])
    with fh:
        for r in catalog.query(
                "SELECT f.*, p.action, (SELECT m.rel_path FROM files m WHERE m.drive_key=? AND m.sha256=f.sha256 "
                " LIMIT 1) AS main_path FROM plan p JOIN files f ON f.id=p.file_id WHERE p.path_diff=1 "
                "ORDER BY f.drive_key, f.rel_key", (main.key,)):
            w.writerow([drv(r)[0], r["rel_path"], r["size"], r["sha256"], r["main_path"], r["action"]])

    # ------------------------------------------------------------ resumo.csv / resumo.txt
    labels = _labels()
    p = os.path.join(out, "resumo.csv"); paths["resumo_csv"] = p
    fh, w = _writer(p, ["metrica", "valor"])
    with fh:
        for k, v in summary.items():
            w.writerow([labels.get(k, k), v])
    p = os.path.join(out, "resumo.txt"); paths["resumo_txt"] = p
    with open(p, "w", encoding="utf-8-sig") as f:
        f.write(render_summary_text(summary, phase, extra_notes or [], out))
    paths["dir"] = out
    paths["summary"] = summary  # type: ignore[assignment]
    return paths


def _labels() -> Dict[str, str]:
    return {
        "examinados_total": "Total de arquivos examinados", "examinados_origens": "Arquivos examinados nas origens",
        "examinados_principal": "Arquivos examinados no HD principal",
        "cat1_identicos": "1. Idênticos já existentes no HD principal", "cat2_ausentes": "2. Ausentes no HD principal",
        "cat3_conflitos": "3. Mesmo nome/caminho, conteúdo diferente (conflitos)",
        "cat4_duplicados_entre_hds_arquivos": "4. Arquivos duplicados (SHA-256) em HDs diferentes",
        "cat4_duplicados_entre_hds_grupos": "4. Grupos de duplicados entre HDs",
        "cat5_caminhos_diferentes": "5. Conteúdo já no principal, porém em caminho diferente",
        "cat6_nao_lidos": "6. Não puderam ser lidos (origens)",
        "copiados_verificados": "Arquivos copiados e verificados", "falhas_copia": "Falhas de cópia",
        "disponivel_principal_bytes": "Espaço disponível no HD principal (bytes)",
        "necessario_pendente_alocado": "Espaço necessário pendente, estimado em clusters (bytes)",
        "a_copiar_bytes": "Espaço total a copiar (bytes lógicos)", "erros_total": "Erros encontrados",
    }


def _n(v) -> str:
    return f"{int(v):,}".replace(",", ".")


def render_summary_text(s: Dict[str, object], phase: str, notes: List[str], out_dir: str) -> str:
    L: List[str] = []
    add = L.append
    add("=" * 78)
    add(f"COMPARADOR HD — RELATÓRIO ({phase.upper()}) — {datetime.now():%d/%m/%Y %H:%M:%S}")
    add("=" * 78)
    add(f"HD principal : {s['unidade_principal']}")
    add(f"Origens      : {s['unidades_origem']}")
    add("")
    add("1) EXAME")
    add(f"  Total de arquivos examinados ........ {_n(s['examinados_total'])}")
    add(f"    nas origens ....................... {_n(s['examinados_origens'])}  ({human_size(s['bytes_origens'])})")
    add(f"    no HD principal ................... {_n(s['examinados_principal'])}  ({human_size(s['bytes_principal'])})")
    add(f"  Arquivos ocultos (origens/principal)  {_n(s['ocultos_origens'])} / {_n(s['ocultos_principal'])}")
    add(f"  Itens ignorados (links, pastas de sistema): {_n(s['ignorados'])}")
    add("")
    add("2) CLASSIFICAÇÃO (arquivos das origens)")
    add(f"  1. Já existentes e idênticos ........ {_n(s['cat1_identicos'])}")
    add(f"  2. Ausentes no HD principal ......... {_n(s['cat2_ausentes'])}  ({human_size(s['ausentes_bytes'])})")
    add(f"  3. Conflitos (mesmo caminho, conteúdo diferente) {_n(s['cat3_conflitos'])}  ({human_size(s['conflitos_bytes'])})")
    add(f"  4. Duplicados entre HDs (SHA-256) ... {_n(s['cat4_duplicados_entre_hds_arquivos'])} arquivos em "
        f"{_n(s['cat4_duplicados_entre_hds_grupos'])} grupos (redundância: {human_size(s['cat4_bytes_redundantes'])})")
    add(f"  5. Conteúdo já presente, caminho diferente {_n(s['cat5_caminhos_diferentes'])}")
    add(f"  6. Não puderam ser lidos ............ {_n(s['cat6_nao_lidos'])}")
    add(f"  (mesmo caminho e conteúdo em 2+ origens, copiado uma vez: {_n(s['duplicados_mesmo_caminho'])};"
        f" pastas vazias a recriar: {_n(s['pastas_vazias'])})")
    add("")
    add("3) COPIA")
    add(f"  Arquivos planejados para cópia ...... {_n(s['a_copiar_arquivos'])}  ({human_size(s['a_copiar_bytes'])})")
    add(f"  Arquivos copiados e verificados ..... {_n(s['copiados_verificados'])}  ({human_size(s['copiados_bytes'])})")
    add(f"  Pendentes ........................... {_n(s['pendentes_copia'])}")
    add(f"  Falhas de cópia ..................... {_n(s['falhas_copia'])}")
    add("")
    add("4) ESPAÇO NO HD PRINCIPAL")
    add(f"  Necessário (pendente, em clusters) .. {human_size(s['necessario_pendente_alocado'])}"
        f"  ({_n(s['necessario_pendente_arquivos'])} arquivos, {human_size(s['necessario_pendente_bytes'])} lógicos)")
    add(f"  Margem de segurança ................. {human_size(s['margem_seguranca_bytes'])}")
    add(f"  Disponível .......................... {human_size(s['disponivel_principal_bytes'])}")
    add(f"  Situação ............................ {'SUFICIENTE' if s['espaco_suficiente'] else '*** INSUFICIENTE — a cópia será bloqueada ***'}")
    add("")
    add("5) ERROS")
    add(f"  Erros encontrados (total) ........... {_n(s['erros_total'])}")
    add(f"    origens não lidas ................. {_n(s['cat6_nao_lidos'])}")
    add(f"    HD principal não lido ............. {_n(s['nao_lidos_principal'])}")
    add(f"    falhas de cópia ................... {_n(s['falhas_copia'])}")
    if int(s["temporarios_no_principal"]):
        add(f"  Arquivos temporários (.cmphd.part) no principal: {_n(s['temporarios_no_principal'])} (restos de cópia interrompida)")
    add("")
    add("6) CONCLUSÃO")
    if int(s["sumiram_durante_analise"]):
        add(f"  *** ATENÇÃO: {_n(s['sumiram_durante_analise'])} arquivo(s) SUMIRAM durante a análise (movidos, renomeados")
        add("      ou apagados). Algum HD foi alterado enquanto era analisado, então este relatório NÃO é confiável.")
        add("      A cópia fica BLOQUEADA. Refaça a análise sem mexer nos HDs (não abra, mova ou apague nada neles).")
    if s["consolidacao_completa"] and int(s["copiados_verificados"]) + int(s["cat1_identicos"]) > 0:
        add("  O HD principal contém TODOS os arquivos lidos das origens (verificado por SHA-256).")
    else:
        add("  O HD principal AINDA NÃO contém todos os arquivos das origens.")
        if int(s["sem_cobertura"]):
            add(f"   - {_n(s['sem_cobertura'])} arquivo(s) ainda sem cópia verificada no principal.")
        if int(s["cat6_nao_lidos"]):
            add(f"   - {_n(s['cat6_nao_lidos'])} item(ns) não puderam ser lidos (veja erros.csv).")
        if int(s["falhas_copia"]):
            add(f"   - {_n(s['falhas_copia'])} falha(s) de cópia (veja erros.csv).")
    for n in notes:
        add(f"  Obs.: {n}")
    add("")
    add("Nenhum arquivo das origens foi alterado, apagado ou movido. Nada foi sobrescrito.")
    add(f"Arquivos de relatório: {out_dir}")
    return "\n".join(L) + "\n"
