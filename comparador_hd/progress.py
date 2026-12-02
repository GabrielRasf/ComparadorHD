"""Agrega o progresso de várias unidades (varredura/hash) em um evento único com uma linha por unidade."""
from __future__ import annotations

import threading
from typing import Callable, Dict, List, Optional, Tuple

from .common import DriveSpec, ProgressEvent, human_size


class MultiProgress:
    def __init__(self, phase: str, specs: List[DriveSpec], out: Callable[[ProgressEvent], None],
                 totals: Optional[Dict[str, Tuple[int, int]]] = None) -> None:
        self.phase = phase
        self.specs = specs
        self.out = out
        self.lock = threading.Lock()
        self.state: Dict[str, dict] = {
            s.key: {"fd": 0, "bd": 0, "ft": (totals or {}).get(s.key, (0, 0))[0],
                    "bt": (totals or {}).get(s.key, (0, 0))[1], "cur": "", "st": "aguardando"}
            for s in specs}
        self.known_totals = totals is not None

    def begin(self) -> None:
        with self.lock:
            self._emit("")

    def callback(self, spec: DriveSpec) -> Callable[[ProgressEvent], None]:
        def cb(ev: ProgressEvent) -> None:
            with self.lock:
                st = self.state[spec.key]
                st["fd"], st["bd"] = ev.files_done, ev.bytes_done
                if ev.current:
                    st["cur"] = ev.current
                if not self.known_totals:
                    st["ft"], st["bt"] = ev.files_total, ev.bytes_total
                st["st"] = "concluído" if ev.drive_done else "em andamento"
                if ev.drive_done and st["bt"]:
                    st["bd"] = st["bt"]
                self._emit(ev.current)
        return cb

    def _emit(self, current: str) -> None:
        lines: List[str] = []
        fd = bd = ft = bt = 0
        for s in self.specs:
            st = self.state[s.key]
            fd += st["fd"]; bd += st["bd"]; ft += st["ft"]; bt += st["bt"]
            txt = f"{s.display():<26} {st['st']:<13} {st['fd']:>9,} arq.".replace(",", ".")
            txt += f"  {human_size(st['bd']):>10}"
            if st["bt"]:
                txt += f" / {human_size(st['bt'])}  ({100.0 * min(st['bd'], st['bt']) / st['bt']:5.1f}%)"
            if st["st"] == "em andamento" and st["cur"]:
                txt += "   …" + st["cur"][-45:]
            lines.append(txt)
        if not self.known_totals:
            ft = bt = 0
        self.out(ProgressEvent(self.phase, "", files_done=fd, files_total=ft, bytes_done=bd,
                               bytes_total=bt, current=current, lines=lines))
