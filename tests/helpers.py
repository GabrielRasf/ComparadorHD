"""Utilitários de teste: 'unidades' sintéticas em pastas temporárias (nunca unidades reais)."""
from __future__ import annotations

import hashlib
import os
import tempfile
import unittest

from comparador_hd.catalog import Catalog
from comparador_hd.common import CancelToken, DriveSpec
from comparador_hd.config import Config
from comparador_hd.logsetup import OperationJournal, setup_logging


def write(root: str, rel: str, data: bytes, mtime: int | None = None) -> str:
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data)
    if mtime:
        os.utime(p, (mtime, mtime))
    return p


def rd(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def tree_snapshot(root: str) -> dict:
    """{caminho_relativo: (sha256, mtime_ns)} + pastas, para provar que nada mudou."""
    snap = {}
    for dp, dns, fns in os.walk(root):
        for d in dns:
            snap[os.path.relpath(os.path.join(dp, d), root) + "\\"] = None
        for fn in fns:
            p = os.path.join(dp, fn)
            with open(p, "rb") as f:
                snap[os.path.relpath(p, root)] = (hashlib.sha256(f.read()).hexdigest(), os.stat(p).st_mtime_ns)
    return snap


class Env(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="cmphd_test_")
        self.base = self._tmp.name
        self.main_root = os.path.join(self.base, "PRINCIPAL")
        self.s1_root = os.path.join(self.base, "ORIGEM1")
        self.s2_root = os.path.join(self.base, "ORIGEM2")
        for r in (self.main_root, self.s1_root, self.s2_root):
            os.makedirs(r)
        self.data_dir = os.path.join(self.base, "DADOS")
        self.cfg = Config(data_dir=self.data_dir, chunk_size=4096, reserve_bytes=0,
                          per_file_reserve_bytes=0)
        self.main = DriveSpec("MAINKEY", "main", self.main_root, "D:", "Principal", "AAAA0001",
                              priority=0, check_identity=False)
        self.s1 = DriveSpec("SRC1KEY", "source", self.s1_root, "E:", "Fotos", "BBBB0002",
                            priority=1, check_identity=False)
        self.s2 = DriveSpec("SRC2KEY", "source", self.s2_root, "F:", "Backup", "CCCC0003",
                            priority=2, check_identity=False)
        self.log = setup_logging(self.data_dir)
        self.ops = OperationJournal(self.data_dir)
        self.catalog = Catalog(self.data_dir)
        self.cancel = CancelToken()
        self.events = []

    def tearDown(self) -> None:
        self.catalog.close()
        self.ops.close()
        import logging
        lg = logging.getLogger("comparadorhd")
        for h in list(lg.handlers):
            h.close()
            lg.removeHandler(h)
        self._tmp.cleanup()

    def progress(self, ev) -> None:
        self.events.append(ev)

    def analyze(self, sources=None, free=None):
        from comparador_hd.pipeline import run_analysis
        return run_analysis(self.cfg, self.main, sources or [self.s1, self.s2], self.catalog,
                            self.cancel, self.progress, self.ops, self.log, free)

    def plan_by_path(self, drive_key: str):
        rows = self.catalog.query(
            "SELECT f.rel_path, p.* FROM plan p JOIN files f ON f.id=p.file_id WHERE f.drive_key=?",
            (drive_key,))
        return {r["rel_path"]: r for r in rows}
