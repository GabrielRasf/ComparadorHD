"""Interface gráfica simples (tkinter)."""
from __future__ import annotations

import logging
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Callable, List, Optional

from .common import CONFIRM_WORD, CancelToken, ProgressEvent, human_size
from .config import Config
from .copier import authorize_copy, verify_copied
from .drives import DriveInfo, build_specs, list_drives, normalize_letter
from .pipeline import run_analysis, run_copy_phase
from .planner import compute_summary
from .reports import read_text, render_summary_text
from .session import Session
from .theme import ThemeManager, system_prefers_dark

PHASES = {"varredura": "Varrendo pastas", "hash": "Calculando SHA-256", "classificacao": "Classificando",
          "relatorio": "Gerando relatórios", "copia": "Copiando e verificando", "verificacao": "Reverificando cópias"}


class _QueueHandler(logging.Handler):
    def __init__(self, q: "queue.Queue") -> None:
        super().__init__()
        self.q = q
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.q.put(("log", self.format(record)))
        except Exception:  # pragma: no cover
            pass


class App:
    def __init__(self, root: tk.Tk, drive_provider: Callable[[], List[DriveInfo]] = list_drives,
                 spec_builder: Callable = build_specs, cfg: Optional[Config] = None) -> None:
        self.root = root
        self.drive_provider = drive_provider
        self.spec_builder = spec_builder
        self.cfg = cfg or Config.load()
        self.q: "queue.Queue" = queue.Queue()
        self._handler = _QueueHandler(self.q)
        self.session = Session(self.cfg, self._handler)
        self.cancel = CancelToken()
        self.busy = False
        self._latest: Optional[ProgressEvent] = None
        self._phase_start = (None, 0.0)
        self.drives: List[DriveInfo] = []
        self.checked: set[str] = set(self.cfg.source_drives)
        self.last_summary = None

        root.title("Comparador de HDs — consolidação segura")
        root.geometry("1100x760")
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.theme = ThemeManager(root)
        dark = self.cfg.dark_mode if self.cfg.dark_mode is not None else system_prefers_dark()
        self.dark_var = tk.BooleanVar(value=bool(dark))
        self._build()
        self.theme.apply(bool(dark))
        self.refresh_drives()
        self._refresh_copy_state()
        self.root.after(150, self._poll)

    # ------------------------------------------------------------------ UI
    def _build(self) -> None:
        pad = {"padx": 8, "pady": 4}
        hdr = ttk.Frame(self.root); hdr.pack(fill="x", padx=8, pady=(6, 0))
        ttk.Checkbutton(hdr, text="Modo escuro", variable=self.dark_var,
                        command=self.on_toggle_theme).pack(side="right")
        top = ttk.LabelFrame(self.root, text="1. Unidades (letras configuráveis)")
        top.pack(fill="x", **pad)

        row = ttk.Frame(top); row.pack(fill="x", padx=6, pady=4)
        ttk.Label(row, text="HD principal (destino, 4 TB):").pack(side="left")
        self.main_var = tk.StringVar(value=self.cfg.main_drive)
        self.main_combo = ttk.Combobox(row, textvariable=self.main_var, width=36)
        self.main_combo.pack(side="left", padx=6)
        ttk.Button(row, text="Atualizar unidades", command=self.refresh_drives).pack(side="left", padx=6)
        ttk.Label(row, text="(você pode digitar uma letra, ex.: D:)").pack(side="left")

        cols = ("usar", "letra", "rotulo", "tipo", "fs", "total", "livre", "serie")
        self.tree = ttk.Treeview(top, columns=cols, show="headings", height=6, selectmode="browse")
        for c, t, w in (("usar", "Origem", 60), ("letra", "Letra", 60), ("rotulo", "Rótulo", 200),
                        ("tipo", "Tipo", 90), ("fs", "FS", 70), ("total", "Total", 110),
                        ("livre", "Livre", 110), ("serie", "Série do volume", 120)):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor="w")
        self.tree.pack(fill="x", padx=6, pady=4)
        self.tree.bind("<Button-1>", self._on_tree_click)
        ttk.Label(top, text="Clique na linha para marcar/desmarcar como ORIGEM (ordem da lista = prioridade). "
                            "As origens são somente leitura.").pack(anchor="w", padx=6)
        extra = ttk.Frame(top); extra.pack(fill="x", padx=6, pady=4)
        ttk.Label(extra, text="Outras origens (letras separadas por vírgula):").pack(side="left")
        self.extra_var = tk.StringVar()
        ttk.Entry(extra, textvariable=self.extra_var, width=20).pack(side="left", padx=6)
        ttk.Label(extra, text="Pasta de dados local (banco, logs, relatórios):").pack(side="left", padx=(16, 4))
        self.data_var = tk.StringVar(value=self.cfg.data_dir)
        ttk.Entry(extra, textvariable=self.data_var, width=44, state="readonly").pack(side="left")
        ttk.Button(extra, text="Alterar…", command=self._pick_data_dir).pack(side="left", padx=4)

        opts = ttk.Frame(top); opts.pack(fill="x", padx=6, pady=(0, 6))
        ttk.Label(opts, text="Leitura simultânea de HDs na análise:").pack(side="left")
        self.par_var = tk.IntVar(value=max(1, min(4, int(self.cfg.parallel_drives or 1))))
        ttk.Spinbox(opts, from_=1, to=4, width=4, textvariable=self.par_var, state="readonly").pack(side="left", padx=6)
        ttk.Label(opts, style="Muted.TLabel",
                  text="1 = um HD por vez (mais seguro). 2–4 só se cada HD estiver em porta USB 3.0 própria, sem hub. "
                       "A cópia é sempre sequencial.").pack(side="left")

        act = ttk.LabelFrame(self.root, text="2. Ações")
        act.pack(fill="x", **pad)
        self.btn_analyze = ttk.Button(act, text="Analisar (somente leitura)", command=self.on_analyze)
        self.btn_analyze.pack(side="left", padx=6, pady=6)
        self.btn_copy = ttk.Button(act, text="Iniciar / retomar cópia…", command=self.on_copy)
        self.btn_copy.pack(side="left", padx=6)
        self.btn_verify = ttk.Button(act, text="Reverificar cópias", command=self.on_verify)
        self.btn_verify.pack(side="left", padx=6)
        self.btn_cancel = ttk.Button(act, text="Cancelar", command=self.on_cancel, state="disabled")
        self.btn_cancel.pack(side="left", padx=6)
        ttk.Button(act, text="Abrir pasta de relatórios", command=self.open_reports).pack(side="right", padx=6)
        self.copy_hint = tk.StringVar()
        ttk.Label(act, textvariable=self.copy_hint, style="Warn.TLabel").pack(side="left", padx=12)

        prog = ttk.LabelFrame(self.root, text="3. Progresso")
        prog.pack(fill="x", **pad)
        self.pbar = ttk.Progressbar(prog, mode="determinate", maximum=1000)
        self.pbar.pack(fill="x", padx=6, pady=(6, 2))
        self.phase_var = tk.StringVar(value="Pronto. A primeira execução deve ser a análise.")
        self.detail_var = tk.StringVar()
        self.current_var = tk.StringVar()
        self.lines_var = tk.StringVar()
        ttk.Label(prog, textvariable=self.phase_var, font=("Segoe UI", 10, "bold")).pack(anchor="w", padx=6)
        ttk.Label(prog, textvariable=self.lines_var, font=("Consolas", 9), justify="left").pack(anchor="w", padx=6)
        ttk.Label(prog, textvariable=self.detail_var).pack(anchor="w", padx=6)
        ttk.Label(prog, textvariable=self.current_var, style="Muted.TLabel").pack(anchor="w", padx=6, pady=(0, 4))

        nb = ttk.Notebook(self.root)
        nb.pack(fill="both", expand=True, **pad)
        self.report_text = self._text_tab(nb, "4. Relatório final")
        self.log_text = self._text_tab(nb, "Log")
        self._show_report("Nenhuma análise executada ainda.\n\nFluxo: Analisar → revisar o relatório → "
                          "Iniciar cópia (exige confirmação explícita).")

    def _text_tab(self, nb: ttk.Notebook, title: str) -> tk.Text:
        fr = ttk.Frame(nb); nb.add(fr, text=title)
        t = tk.Text(fr, wrap="none", font=("Consolas", 10), state="disabled")
        self.theme.register_text(t)
        sy = ttk.Scrollbar(fr, orient="vertical", command=t.yview); t.configure(yscrollcommand=sy.set)
        sy.pack(side="right", fill="y"); t.pack(fill="both", expand=True)
        return t

    def _show_report(self, text: str) -> None:
        self.report_text.configure(state="normal")
        self.report_text.delete("1.0", "end"); self.report_text.insert("1.0", text)
        self.report_text.configure(state="disabled")

    def _append_log(self, line: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line + "\n")
        if int(self.log_text.index("end-1c").split(".")[0]) > 5000:
            self.log_text.delete("1.0", "1000.0")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    # ------------------------------------------------------------------ unidades
    def refresh_drives(self) -> None:
        try:
            self.drives = self.drive_provider()
        except Exception as exc:
            self.drives = []
            self._append_log(f"Falha ao listar unidades: {exc}")
        self.main_combo["values"] = [f"{d.letter}  {d.label}  ({human_size(d.total)})" for d in self.drives]
        self._redraw_tree()

    def _redraw_tree(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for d in self.drives:
            self.tree.insert("", "end", iid=d.letter, values=(
                "☑" if d.letter in self.checked else "☐", d.letter, d.label, d.type_name, d.fs,
                human_size(d.total), human_size(d.free), d.serial))

    def _on_tree_click(self, ev) -> None:
        iid = self.tree.identify_row(ev.y)
        if not iid:
            return
        if iid in self.checked:
            self.checked.discard(iid)
        else:
            self.checked.add(iid)
        self._redraw_tree()

    def on_toggle_theme(self) -> None:
        dark = bool(self.dark_var.get())
        self.theme.apply(dark)
        self.cfg.dark_mode = dark
        try:
            self.cfg.save()
        except OSError as exc:
            self._append_log(f"Não foi possível salvar o tema: {exc}")

    def _pick_data_dir(self) -> None:
        if self.busy:
            return
        d = filedialog.askdirectory(title="Pasta de dados (disco local, fora dos HDs analisados)")
        if d:
            d = os.path.normpath(d)
            self.cfg.data_dir = d
            self.data_var.set(d)
            self.session.close()
            self.session = Session(self.cfg, self._handler)
            self._refresh_copy_state()

    def _selection(self):
        main_text = self.main_var.get().strip()
        if not main_text:
            raise ValueError("Informe o HD principal.")
        main_letter = normalize_letter(main_text.split()[0])
        letters = [d.letter for d in self.drives if d.letter in self.checked]
        for part in self.extra_var.get().replace(";", ",").split(","):
            if part.strip():
                l = normalize_letter(part)
                if l not in letters:
                    letters.append(l)
        specs = self.spec_builder(main_letter, letters)
        return specs[0], specs[1:]

    # ------------------------------------------------------------------ execução
    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        st = "disabled" if busy else "normal"
        for b in (self.btn_analyze, self.btn_copy, self.btn_verify):
            b.configure(state=st)
        self.btn_cancel.configure(state="normal" if busy else "disabled")
        if not busy:
            self._refresh_copy_state()

    def _refresh_copy_state(self) -> None:
        cat = self.session.catalog
        ok = bool(cat.get_meta("analysis_id")) and cat.get_meta("analysis_complete") == cat.get_meta("analysis_id")
        if self.busy:
            return
        self.btn_copy.configure(state="normal" if ok else "disabled")
        self.btn_verify.configure(state="normal" if ok else "disabled")
        self.copy_hint.set("" if ok else "Cópia bloqueada: execute a análise primeiro.")

    def _run_bg(self, title: str, fn: Callable[[], object]) -> None:
        self.cancel = CancelToken()
        self._set_busy(True)
        self._latest = None
        self.pbar["value"] = 0
        self.phase_var.set(title)
        self.lines_var.set("")
        self.detail_var.set("")
        self.current_var.set("")

        def target() -> None:
            try:
                res = fn()
                self.q.put(("done", res))
            except Exception as exc:
                from .common import Cancelled
                if isinstance(exc, Cancelled):
                    self.q.put(("cancelled", None))
                else:
                    self.session.log.exception("Erro na operação")
                    self.q.put(("error", f"{type(exc).__name__}: {exc}"))
        threading.Thread(target=target, daemon=True).start()

    def _progress(self, ev: ProgressEvent) -> None:
        self._latest = ev

    def on_analyze(self) -> None:
        try:
            main, sources = self._selection()
        except Exception as exc:
            messagebox.showerror("Seleção inválida", str(exc)); return
        if not sources:
            messagebox.showerror("Seleção inválida", "Marque ao menos uma unidade de origem."); return
        self.cfg.main_drive = main.letter
        self.cfg.source_drives = [s.letter for s in sources]
        try:
            self.cfg.parallel_drives = max(1, min(4, int(self.par_var.get())))
        except (ValueError, tk.TclError):
            self.cfg.parallel_drives = 1
        self.cfg.save()
        self._current = (main, sources)
        s = self.session

        def work():
            return run_analysis(self.cfg, main, sources, s.catalog, self.cancel, self._progress, s.ops, s.log)
        self._run_bg("Analisando (somente leitura)…", work)
        self._after = "analysis"

    def on_copy(self) -> None:
        try:
            main, sources = self._selection()
        except Exception as exc:
            messagebox.showerror("Seleção inválida", str(exc)); return
        s = self.session
        summary = compute_summary(s.catalog, main, sources, self.cfg.reserve_bytes)
        text = render_summary_text(summary, "confirmação", [], "")
        auth = self._confirm_dialog(text, bool(summary["espaco_suficiente"]))
        if auth is None:
            return
        self._current = (main, sources)

        def work():
            return run_copy_phase(auth, self.cfg, main, sources, s.catalog, self.cancel, self._progress,
                                  s.ops, s.log)
        self._run_bg("Copiando (cada arquivo é verificado por SHA-256)…", work)
        self._after = "copy"

    def on_verify(self) -> None:
        try:
            main, sources = self._selection()
        except Exception as exc:
            messagebox.showerror("Seleção inválida", str(exc)); return
        s = self.session
        self._run_bg("Reverificando cópias…", lambda: verify_copied(
            s.catalog, main, self.cfg.chunk_size, self.cancel, self._progress, s.ops, s.log))
        self._after = "verify"

    def on_cancel(self) -> None:
        self.cancel.cancel()
        self.phase_var.set("Cancelando… (aguardando o arquivo atual terminar com segurança)")

    def open_reports(self) -> None:
        d = os.path.join(self.cfg.data_dir, "relatorios")
        os.makedirs(d, exist_ok=True)
        os.startfile(d)  # type: ignore[attr-defined]

    # ------------------------------------------------------------------ confirmação
    def _confirm_dialog(self, summary_text: str, space_ok: bool):
        dlg = tk.Toplevel(self.root)
        dlg.title("Confirmação explícita da cópia")
        dlg.geometry("820x640"); dlg.transient(self.root); dlg.grab_set()
        self.theme.register_window(dlg)
        ttk.Label(dlg, text="ATENÇÃO: os arquivos ausentes serão COPIADOS para o HD principal.\n"
                            "Nada será apagado, movido ou sobrescrito. As origens são somente leitura.",
                  font=("Segoe UI", 10, "bold"), style="Danger.TLabel").pack(anchor="w", padx=10, pady=8)
        t = tk.Text(dlg, height=24, font=("Consolas", 9)); t.insert("1.0", summary_text)
        self.theme.register_text(t)
        t.configure(state="disabled"); t.pack(fill="both", expand=True, padx=10)
        reviewed = tk.BooleanVar(value=False)
        typed = tk.StringVar()
        ttk.Checkbutton(dlg, text="Li e revisei os relatórios da análise.", variable=reviewed).pack(anchor="w", padx=10, pady=4)
        fr = ttk.Frame(dlg); fr.pack(fill="x", padx=10, pady=4)
        ttk.Label(fr, text=f"Digite {CONFIRM_WORD} para autorizar:").pack(side="left")
        ttk.Entry(fr, textvariable=typed, width=14).pack(side="left", padx=6)
        if not space_ok:
            ttk.Label(dlg, text="Espaço insuficiente: a cópia será bloqueada pelo programa.",
                      style="Danger.TLabel").pack(anchor="w", padx=10)
        result = {"auth": None}

        def ok() -> None:
            try:
                result["auth"] = authorize_copy(self.session.catalog, typed.get(), reviewed.get())
                dlg.destroy()
            except PermissionError as exc:
                messagebox.showwarning("Não autorizado", str(exc), parent=dlg)
        bf = ttk.Frame(dlg); bf.pack(fill="x", padx=10, pady=10)
        ttk.Button(bf, text="Confirmar e copiar", command=ok).pack(side="right", padx=4)
        ttk.Button(bf, text="Cancelar", command=dlg.destroy).pack(side="right")
        self.root.wait_window(dlg)
        return result["auth"]

    # ------------------------------------------------------------------ loop de eventos
    def _poll(self) -> None:
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self._append_log(payload)
                elif kind == "done":
                    self._finish(payload)
                elif kind == "cancelled":
                    self._set_busy(False)
                    self.phase_var.set("Operação cancelada. É seguro retomar depois.")
                elif kind == "error":
                    self._set_busy(False)
                    self.phase_var.set("Erro — veja o log.")
                    messagebox.showerror("Erro", payload)
        except queue.Empty:
            pass
        ev = self._latest
        if ev is not None and self.busy:
            self._render_progress(ev)
        self.root.after(150, self._poll)

    def _render_progress(self, ev: ProgressEvent) -> None:
        name = PHASES.get(ev.phase, ev.phase)
        if self._phase_start[0] != ev.phase:
            self._phase_start = (ev.phase, time.time())
        elapsed = max(0.001, time.time() - self._phase_start[1])
        frac = None
        if ev.bytes_total:
            frac = ev.bytes_done / ev.bytes_total
        elif ev.files_total:
            frac = ev.files_done / ev.files_total
        if frac is None:
            self.pbar.configure(mode="indeterminate"); self.pbar.start(60)
        else:
            self.pbar.stop(); self.pbar.configure(mode="determinate")
            self.pbar["value"] = max(0, min(1000, frac * 1000))
        bits = [f"{name}: {ev.message}"] if ev.message else [name]
        bits.append(f"{ev.files_done:,}".replace(",", ".") + (f" / {ev.files_total:,}".replace(",", ".") if ev.files_total else "") + " arquivos")
        if ev.bytes_total:
            speed = ev.bytes_done / elapsed
            eta = (ev.bytes_total - ev.bytes_done) / speed if speed > 0 else 0
            bits.append(f"{human_size(ev.bytes_done)} / {human_size(ev.bytes_total)}")
            bits.append(f"{human_size(speed)}/s")
            bits.append(f"restam ~{int(eta // 3600)}h{int(eta % 3600 // 60):02d}m")
        title = f"{100 * frac:.1f}%  —  {name}." if frac is not None else f"{name}."
        self.phase_var.set(title)
        if ev.lines:                       # uma linha por unidade, sempre todas visíveis
            self.lines_var.set("\n".join(ev.lines))
            bits = bits[1:]                # remove o rótulo da fase (já está no título)
            self.current_var.set("")
        else:
            self.lines_var.set("")
            self.current_var.set(ev.current)
        self.detail_var.set("Total: " + "   |   ".join(bits) if ev.lines else "   |   ".join(bits))

    def _finish(self, res) -> None:
        self._set_busy(False)
        self.pbar.stop(); self.pbar.configure(mode="determinate")
        self.lines_var.set("")
        what = getattr(self, "_after", "")
        if what == "analysis":
            self.pbar["value"] = 1000
            self._show_report(read_text(res["resumo_txt"]))
            self.phase_var.set("Análise concluída — NENHUMA cópia foi feita. Revise o relatório.")
            self.detail_var.set("Relatórios: " + res["dir"])
        elif what == "copy":
            result, paths = res
            self.pbar["value"] = 1000
            self._show_report(read_text(paths["resumo_txt"]))
            self.phase_var.set("Cópia finalizada. " + (result.stopped_reason or "Veja o relatório final."))
            self.detail_var.set("Relatórios: " + paths["dir"])
        elif what == "verify":
            ok, bad = res
            self.phase_var.set(f"Reverificação: {ok} OK, {bad} divergentes.")
        self._refresh_copy_state()

    def _on_close(self) -> None:
        if self.busy:
            if not messagebox.askyesno("Operação em andamento",
                                       "Há uma operação em andamento. Cancelar e sair?\n"
                                       "(É seguro retomar depois.)"):
                return
            self.cancel.cancel()
            time.sleep(0.5)
        self.session.close()
        self.root.destroy()


def run_gui() -> None:
    root = tk.Tk()
    App(root)
    root.mainloop()
