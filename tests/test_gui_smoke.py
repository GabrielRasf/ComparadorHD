"""Fumaça da interface com unidades SINTÉTICAS (nenhuma unidade real é consultada)."""
import os
import tkinter as tk
import unittest
from unittest import mock

from comparador_hd.config import Config
from comparador_hd.copier import authorize_copy
from comparador_hd.gui import App

from .helpers import rd
from .test_engine import Scenario


class TestGuiSmoke(Scenario):
    def _pump(self, root, app, timeout=30):
        import time
        t0 = time.time()
        while app.busy and time.time() - t0 < timeout:
            root.update()
            time.sleep(0.02)
        root.update()
        self.assertFalse(app.busy, "operação não terminou")

    def test_analyze_then_copy_via_gui(self):
        self.build()
        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("sem display")
        root.withdraw()
        cfg = Config(data_dir=os.path.join(self.base, "DADOS_GUI"), chunk_size=4096, reserve_bytes=0,
                     per_file_reserve_bytes=0)
        cfg_path = os.path.join(self.base, "config.json")
        builder = lambda main, srcs: [self.main, self.s1, self.s2]
        with mock.patch.object(Config, "bootstrap_path", staticmethod(lambda: cfg_path)):
            app = App(root, drive_provider=lambda: [], spec_builder=builder, cfg=cfg)
            try:
                self.assertEqual(str(app.btn_copy["state"]), "disabled", "cópia bloqueada antes da análise")
                app.main_var.set("D:")
                app.extra_var.set("E:, F:")
                app.par_var.set(3)
                app.on_analyze()
                self._pump(root, app)
                self.assertEqual(str(app.btn_copy["state"]), "normal")
                self.assertEqual(cfg.parallel_drives, 3)
                self.assertEqual(Config.load(cfg_path).parallel_drives, 3, "valor deve ser salvo")
                self.assertFalse(os.path.exists(os.path.join(self.main_root, "novo")))
                self.assertIn("RELATÓRIO", app.report_text.get("1.0", "end"))

                def fake_dialog(text, ok):
                    return authorize_copy(app.session.catalog, "COPIAR", True)
                app._confirm_dialog = fake_dialog
                app.on_copy()
                self._pump(root, app)
                self.assertEqual(rd(os.path.join(self.main_root, "novo", "n.txt")), b"NEW")
                self.assertIn("COPIA", app.report_text.get("1.0", "end"))
            finally:
                app._on_close()


class TestTheme(Scenario):
    def test_dark_mode_toggle_persists_and_restyles(self):
        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("sem display")
        root.withdraw()
        cfg = Config(data_dir=os.path.join(self.base, "DADOS_TEMA"), dark_mode=False)
        cfg_path = os.path.join(self.base, "config_tema.json")
        with mock.patch.object(Config, "bootstrap_path", staticmethod(lambda: cfg_path)):
            app = App(root, drive_provider=lambda: [], spec_builder=lambda m, s: [], cfg=cfg)
            try:
                light_bg = str(app.report_text.cget("bg"))
                self.assertFalse(app.theme.dark)
                app.dark_var.set(True)
                app.on_toggle_theme()
                self.assertTrue(app.theme.dark)
                dark_bg = str(app.report_text.cget("bg"))
                self.assertNotEqual(light_bg, dark_bg)
                self.assertEqual(dark_bg, "#2b2b2b")
                self.assertEqual(str(root.cget("bg")), "#1e1e1e")
                self.assertIs(Config.load(cfg_path).dark_mode, True)
                app.dark_var.set(False)
                app.on_toggle_theme()
                self.assertEqual(str(app.report_text.cget("bg")), light_bg)
                self.assertIs(Config.load(cfg_path).dark_mode, False)
            finally:
                app._on_close()


if __name__ == "__main__":
    unittest.main()
