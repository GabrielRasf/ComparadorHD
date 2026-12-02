"""Interface de linha de comando (alternativa à interface gráfica)."""
from __future__ import annotations

import argparse
import sys

from .common import CONFIRM_WORD, CancelToken, ProgressEvent, human_size
from .config import Config
from .copier import authorize_copy
from .drives import build_specs, list_drives
from .pipeline import run_analysis, run_copy_phase
from .reports import read_text
from .session import Session


def _printer():
    last = {"t": 0.0}
    import time

    def p(ev: ProgressEvent) -> None:
        now = time.time()
        if now - last["t"] < 1.0:
            return
        last["t"] = now
        pct = ""
        if ev.bytes_total:
            pct = f" {100.0 * ev.bytes_done / ev.bytes_total:5.1f}%"
        elif ev.files_total:
            pct = f" {100.0 * ev.files_done / ev.files_total:5.1f}%"
        print(f"[{ev.phase}]{pct} {ev.files_done} arq. {ev.message} {ev.current[-60:]}", flush=True)
    return p


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="comparador_hd", description="Consolidação segura de HDs")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("gui", help="abre a interface gráfica (padrão)")
    sub.add_parser("drives", help="lista as unidades detectadas (somente metadados)")
    for name in ("analisar", "copiar", "reverificar"):
        sp = sub.add_parser(name)
        sp.add_argument("--principal", required=True, help="letra do HD principal, ex.: D:")
        sp.add_argument("--origens", required=True, nargs="+", help="letras das origens, ex.: E: F:")
        sp.add_argument("--dados", help="pasta local para banco/logs/relatórios")
        sp.add_argument("--paralelo", type=int, choices=range(1, 5), metavar="1-4",
                        help="HDs lidos simultaneamente na análise (padrão: valor salvo, 1)")
        if name == "copiar":
            sp.add_argument("--confirmo", required=True, help=f"digite {CONFIRM_WORD} para autorizar")
            sp.add_argument("--revisei-relatorio", action="store_true",
                            help="declara que o relatório da análise foi revisado")
    args = ap.parse_args(argv)

    if args.cmd in (None, "gui"):
        from .gui import run_gui
        run_gui()
        return 0
    if args.cmd == "drives":
        for d in list_drives():
            print(f"{d.letter} {d.type_name:10} {d.fs:6} série={d.serial} rótulo='{d.label}' "
                  f"total={human_size(d.total)} livre={human_size(d.free)}")
        return 0

    cfg = Config.load()
    if args.dados:
        cfg.data_dir = args.dados
    if args.paralelo:
        cfg.parallel_drives = args.paralelo
    main_spec, *src_specs = build_specs(args.principal, args.origens)
    cfg.main_drive, cfg.source_drives = main_spec.letter, [s.letter for s in src_specs]
    sess = Session(cfg)
    cancel = CancelToken()
    try:
        if args.cmd == "analisar":
            paths = run_analysis(cfg, main_spec, src_specs, sess.catalog, cancel, _printer(), sess.ops, sess.log)
            print(read_text(paths["resumo_txt"]))
            print("Relatórios:", paths["dir"])
            print("Nenhuma cópia foi feita. Revise os relatórios antes de usar o comando 'copiar'.")
            return 0
        if args.cmd == "copiar":
            auth = authorize_copy(sess.catalog, args.confirmo, args.revisei_relatorio)
            result, paths = run_copy_phase(auth, cfg, main_spec, src_specs, sess.catalog, cancel, _printer(),
                                           sess.ops, sess.log)
            print(read_text(paths["resumo_txt"]))
            return 0 if not result.failed and not result.stopped_reason else 2
        if args.cmd == "reverificar":
            from .copier import verify_copied
            ok, bad = verify_copied(sess.catalog, main_spec, cfg.chunk_size, cancel, _printer(), sess.ops, sess.log)
            print(f"Reverificação: {ok} OK, {bad} divergentes")
            return 0 if not bad else 2
    except PermissionError as exc:
        print("BLOQUEADO:", exc, file=sys.stderr)
        return 3
    finally:
        sess.close()
    return 0
