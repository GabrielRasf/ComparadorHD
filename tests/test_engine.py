import csv
import ctypes
import os
import unittest
from unittest import mock

from comparador_hd import hasher
from comparador_hd.common import (CAT_AUSENTE, CAT_CONFLITO, CAT_DUP_CAMINHO, CAT_ERRO, CAT_IDENTICO,
                                  CAT_PASTA_VAZIA, CONFLICT_DIR, PART_SUFFIX, CancelToken, SpaceError)
from comparador_hd.copier import CopyAuthorization, authorize_copy, run_copy, verify_copied
from comparador_hd.pipeline import run_analysis, run_copy_phase, validate_environment
from comparador_hd.safe_fs import SafeWriter, SafetyError

from .helpers import Env, rd, tree_snapshot, write

MT = 1_600_000_000


class Scenario(Env):
    def build(self):
        # principal
        write(self.main_root, "a.txt", b"AAA")
        write(self.main_root, "b.txt", b"BBB-main")
        write(self.main_root, "outros/movido.bin", b"MOVED" * 100)
        # origem 1
        write(self.s1_root, "a.txt", b"AAA")                           # idêntico
        write(self.s1_root, "b.txt", b"BBB-src1")                       # conflito com principal
        write(self.s1_root, "novo/n.txt", b"NEW", MT)                   # ausente
        write(self.s1_root, "ocultos/.segredo", b"hidden")              # ausente (oculto)
        write(self.s1_root, "sub/movido.bin", b"MOVED" * 100)           # caminho diferente
        write(self.s1_root, "docs/d.txt", b"DUP-CONTENT")               # duplicado entre origens
        os.makedirs(os.path.join(self.s1_root, "pasta_vazia"))
        # origem 2
        write(self.s2_root, "novo/n.txt", b"NEW")                       # mesmo caminho/conteúdo da origem 1
        write(self.s2_root, "b.txt", b"BBB-src2")                       # outro conflito
        write(self.s2_root, "copia/d2.txt", b"DUP-CONTENT")             # duplicado, outro caminho
        write(self.s2_root, "so2.txt", b"")                             # arquivo vazio
        try:
            ctypes.windll.kernel32.SetFileAttributesW(os.path.join(self.s1_root, "ocultos", ".segredo"), 0x2)
        except Exception:
            pass


class TestAnalysis(Scenario):
    def test_classification(self):
        self.build()
        before = [tree_snapshot(r) for r in (self.main_root, self.s1_root, self.s2_root)]
        paths = self.analyze()
        after = [tree_snapshot(r) for r in (self.main_root, self.s1_root, self.s2_root)]
        self.assertEqual(before, after, "A análise não pode alterar nenhuma unidade")

        p1 = self.plan_by_path(self.s1.key)
        p2 = self.plan_by_path(self.s2.key)
        self.assertEqual(p1["a.txt"]["category"], CAT_IDENTICO)
        self.assertEqual(p1["b.txt"]["category"], CAT_CONFLITO)
        self.assertTrue(p1["b.txt"]["dest_rel"].startswith(CONFLICT_DIR + os.sep + self.s1.tag()))
        self.assertEqual(p1[os.path.join("novo", "n.txt")]["category"], CAT_AUSENTE)
        self.assertEqual(p1[os.path.join("ocultos", ".segredo")]["category"], CAT_AUSENTE)
        mv = p1[os.path.join("sub", "movido.bin")]
        self.assertEqual(mv["category"], CAT_AUSENTE)
        self.assertEqual(mv["path_diff"], 1)
        self.assertEqual(mv["action"], "copy")           # preserva caminho original: copia
        self.assertEqual(p1["pasta_vazia"]["category"], CAT_PASTA_VAZIA)
        self.assertEqual(p2[os.path.join("novo", "n.txt")]["category"], CAT_DUP_CAMINHO)
        self.assertEqual(p2[os.path.join("novo", "n.txt")]["action"], "none")
        self.assertEqual(p2["b.txt"]["category"], CAT_CONFLITO)
        self.assertNotEqual(p2["b.txt"]["dest_rel"], p1["b.txt"]["dest_rel"])
        # duplicados entre HDs (SHA-256): d.txt/d2.txt (+ movido.bin no principal e origem 1)
        self.assertEqual(p1[os.path.join("docs", "d.txt")]["dup"], 1)
        self.assertEqual(p2[os.path.join("copia", "d2.txt")]["dup"], 1)
        self.assertEqual(p1[os.path.join("docs", "d.txt")]["action"], "copy")
        self.assertEqual(p2[os.path.join("copia", "d2.txt")]["action"], "copy")   # nunca elimina duplicados

        s = paths["summary"]
        self.assertEqual(s["cat1_identicos"], 1)
        self.assertEqual(s["cat3_conflitos"], 2)
        self.assertEqual(s["cat5_caminhos_diferentes"], 1)
        self.assertGreaterEqual(s["cat4_duplicados_entre_hds_grupos"], 2)
        self.assertTrue(os.path.isfile(paths["resumo_txt"]))
        self.assertFalse(s["consolidacao_completa"])
        # CSV legível
        with open(paths["arquivos"], encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f, delimiter=";"))
        self.assertTrue(any(r["nome"] == ".segredo" and r["oculto"] in ("sim", "não") for r in rows))
        self.assertTrue(all(len(r["sha256"]) == 64 for r in rows if r["tipo"] == "file" and r["status_leitura"] == "ok"))

    def test_analysis_does_not_copy_and_copy_blocked_without_auth(self):
        self.build()
        self.analyze()
        self.assertFalse(os.path.exists(os.path.join(self.main_root, "novo")))
        with self.assertRaises(PermissionError):
            authorize_copy(self.catalog, "copiar", True)
        with self.assertRaises(PermissionError):
            authorize_copy(self.catalog, "COPIAR", False)
        with self.assertRaises(PermissionError):
            CopyAuthorization(object(), "1")
        with self.assertRaises(PermissionError):
            run_copy(None, self.catalog, self.main, [self.s1, self.s2], self.cfg, self.cancel,
                     self.progress, self.ops, self.log)

    def test_copy_requires_completed_analysis(self):
        self.build()
        with self.assertRaises(PermissionError):
            authorize_copy(self.catalog, "COPIAR", True)

    def test_hash_cache_reuse_and_invalidation(self):
        self.build()
        self.analyze()
        calls = []
        orig = hasher.sha256_file
        with mock.patch.object(hasher, "sha256_file", side_effect=lambda *a, **k: calls.append(a[0]) or orig(*a, **k)):
            self.analyze()
            self.assertEqual(calls, [], "Cache válido: nenhum arquivo deve ser relido")
            write(self.s1_root, "a.txt", b"AAA-changed", MT + 5)
            self.analyze()
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].endswith("a.txt"))

    def test_unreadable_file_is_category_6_and_never_copied(self):
        self.build()
        orig = hasher.sha256_file

        def fake(path, chunk, cancel=None, on_bytes=None):
            if path.endswith("n.txt") and "ORIGEM1" in path:
                raise PermissionError("acesso negado (simulado)")
            return orig(path, chunk, cancel, on_bytes)
        with mock.patch.object(hasher, "sha256_file", side_effect=fake):
            paths = self.analyze()
        p1 = self.plan_by_path(self.s1.key)
        row = p1[os.path.join("novo", "n.txt")]
        self.assertEqual(row["category"], CAT_ERRO)
        self.assertEqual(row["action"], "none")
        self.assertEqual(paths["summary"]["cat6_nao_lidos"], 1)
        # origem 2 tem mesmo caminho/conteúdo e passa a ser a ausente
        self.assertEqual(self.plan_by_path(self.s2.key)[os.path.join("novo", "n.txt")]["category"], CAT_AUSENTE)

    def test_files_vanishing_during_analysis_block_copy_and_are_flagged(self):
        self.build()
        orig = hasher.sha256_file

        def fake(path, chunk, cancel=None, on_bytes=None):
            if path.endswith("movido.bin") and "PRINCIPAL" in path:
                raise FileNotFoundError(2, "No such file or directory", path)
            return orig(path, chunk, cancel, on_bytes)
        with mock.patch.object(hasher, "sha256_file", side_effect=fake):
            paths = self.analyze()
        self.assertEqual(paths["summary"]["sumiram_durante_analise"], 1)
        with open(paths["resumo_txt"], encoding="utf-8-sig") as f:
            self.assertIn("SUMIRAM", f.read())
        with self.assertRaises(PermissionError) as cm:
            authorize_copy(self.catalog, "COPIAR", True)
        self.assertIn("sumiram", str(cm.exception))
        # refazendo a análise com o disco estável, a cópia é liberada
        self.analyze()
        authorize_copy(self.catalog, "COPIAR", True)

    def test_parallel_reading_gives_same_result_and_aggregated_progress(self):
        self.build()
        base = self.analyze()["summary"]
        for n in (2, 3):
            self.cfg.parallel_drives = n
            self.events.clear()
            s = self.analyze()["summary"]
            for k in ("cat1_identicos", "cat2_ausentes", "cat3_conflitos", "cat5_caminhos_diferentes",
                      "a_copiar_arquivos", "examinados_total"):
                self.assertEqual(s[k], base[k], k)
        # força re-hash para validar o progresso agregado
        self.catalog.execute("UPDATE files SET sha256=NULL"); self.catalog.commit()
        self.events.clear()
        self.analyze()
        hs = [e for e in self.events if e.phase == "hash"]
        self.assertTrue(hs)
        self.assertTrue(all(e.bytes_done <= e.bytes_total for e in hs))
        # uma linha por unidade, sempre todas visíveis (varredura e hash)
        self.assertTrue(all(len(e.lines) == 3 for e in hs))
        sc = [e for e in self.events if e.phase == "varredura"]
        self.assertTrue(sc and all(len(e.lines) == 3 for e in sc))
        last = sc[-1].lines
        self.assertTrue(all("concluído" in ln for ln in last), last)
        for d in (self.main, self.s1, self.s2):
            self.assertTrue(any(d.display() in ln for ln in hs[-1].lines))
        self.assertTrue(all("concluído" in ln for ln in hs[-1].lines), hs[-1].lines)

    def test_data_dir_inside_drive_is_rejected(self):
        self.cfg.data_dir = os.path.join(self.s1_root, "dados")
        with self.assertRaises(SafetyError):
            validate_environment(self.cfg, self.main, [self.s1])


class TestCopy(Scenario):
    def _copy(self, **kw):
        auth = authorize_copy(self.catalog, "COPIAR", True)
        return run_copy_phase(auth, self.cfg, self.main, [self.s1, self.s2], self.catalog, self.cancel,
                              self.progress, self.ops, self.log, **kw)

    def test_full_copy_verified(self):
        self.build()
        self.analyze()
        src_before = [tree_snapshot(self.s1_root), tree_snapshot(self.s2_root)]
        main_a_before = rd(os.path.join(self.main_root, "a.txt"))
        main_b_before = rd(os.path.join(self.main_root, "b.txt"))
        res, paths = self._copy()
        self.assertEqual(res.failed, 0, res.errors)
        self.assertEqual([tree_snapshot(self.s1_root), tree_snapshot(self.s2_root)], src_before)
        # existentes intactos
        self.assertEqual(rd(os.path.join(self.main_root, "a.txt")), main_a_before)
        self.assertEqual(rd(os.path.join(self.main_root, "b.txt")), main_b_before)
        # estrutura preservada
        self.assertEqual(rd(os.path.join(self.main_root, "novo", "n.txt")), b"NEW")
        self.assertEqual(os.stat(os.path.join(self.main_root, "novo", "n.txt")).st_mtime, MT)
        self.assertTrue(os.path.isfile(os.path.join(self.main_root, "sub", "movido.bin")))
        self.assertTrue(os.path.isfile(os.path.join(self.main_root, "outros", "movido.bin")))
        self.assertTrue(os.path.isfile(os.path.join(self.main_root, "docs", "d.txt")))
        self.assertTrue(os.path.isfile(os.path.join(self.main_root, "copia", "d2.txt")))
        self.assertTrue(os.path.isfile(os.path.join(self.main_root, "ocultos", ".segredo")))
        self.assertTrue(os.path.isdir(os.path.join(self.main_root, "pasta_vazia")))
        self.assertTrue(os.path.isfile(os.path.join(self.main_root, "so2.txt")))
        # conflitos preservados com identificação da unidade
        c1 = os.path.join(self.main_root, CONFLICT_DIR, self.s1.tag(), "b.txt")
        c2 = os.path.join(self.main_root, CONFLICT_DIR, self.s2.tag(), "b.txt")
        self.assertEqual(rd(c1), b"BBB-src1")
        self.assertEqual(rd(c2), b"BBB-src2")
        # sem temporários
        for dp, _d, fns in os.walk(self.main_root):
            self.assertFalse([f for f in fns if f.endswith(PART_SUFFIX)])
        # nova análise: tudo idêntico, nada a copiar, consolidação completa
        paths2 = self.analyze()
        s = paths2["summary"]
        self.assertEqual(s["cat2_ausentes"], 0)
        self.assertEqual(s["cat3_conflitos"], 0)
        self.assertEqual(s["a_copiar_arquivos"], 0)
        self.assertTrue(s["consolidacao_completa"])
        self.assertTrue(os.path.isfile(self.ops.path))

    def test_space_insufficient_blocks_before_copy(self):
        self.build()
        self.analyze()
        res, _ = self._copy(free_space_fn=lambda root: 10)
        self.assertEqual(res.verified, 0)
        self.assertIn("NÃO iniciada", res.stopped_reason)
        self.assertFalse(os.path.exists(os.path.join(self.main_root, "novo")))

    def test_space_runs_out_midway_stops(self):
        self.build()
        self.analyze()
        state = {"n": 0}

        def free(root):
            state["n"] += 1
            return 10 ** 9 if state["n"] <= 3 else 0   # acaba depois de alguns arquivos
        res, _ = self._copy(free_space_fn=free)
        self.assertIn("Espaço insuficiente", res.stopped_reason)
        self.assertLess(res.verified, 8)
        for dp, _d, fns in os.walk(self.main_root):
            self.assertFalse([f for f in fns if f.endswith(PART_SUFFIX)])

    def test_resume_after_interruption_no_duplicates(self):
        self.build()
        self.analyze()
        auth = authorize_copy(self.catalog, "COPIAR", True)
        cancel = CancelToken()
        count = {"n": 0}

        def prog(ev):
            if ev.phase == "copia":
                count["n"] += 1
                if count["n"] == 3:
                    cancel.cancel()
        r1 = run_copy(auth, self.catalog, self.main, [self.s1, self.s2], self.cfg, cancel, prog, self.ops, self.log)
        self.assertEqual(r1.stopped_reason, "Cancelado pelo usuário")
        self.assertGreater(self.catalog.scalar("SELECT COUNT(*) FROM plan WHERE state='PENDENTE'"), 0)
        # simula queda no meio de um arquivo: resto .part registrado como COPIANDO
        row = self.catalog.query("SELECT p.*, f.* FROM plan p JOIN files f ON f.id=p.file_id "
                                 "WHERE p.action='copy' AND p.state='PENDENTE' LIMIT 1")[0]
        leftover = os.path.join(self.main_root, row["dest_rel"] + PART_SUFFIX)
        os.makedirs(os.path.dirname(leftover), exist_ok=True)
        with open(leftover, "wb") as f:
            f.write(b"parcial")
        self.catalog.set_state(row["file_id"], "COPIANDO")
        r2 = run_copy(auth, self.catalog, self.main, [self.s1, self.s2], self.cfg, CancelToken(),
                      self.progress, self.ops, self.log)
        self.assertEqual(r2.failed, 0, r2.errors)
        self.assertFalse(os.path.exists(leftover))
        self.assertEqual(self.catalog.scalar("SELECT COUNT(*) FROM plan WHERE action='copy' AND state<>'VERIFICADO'"), 0)
        # nenhum arquivo duplicado/versões espúrias
        names = sorted(os.path.relpath(os.path.join(dp, f), self.main_root)
                       for dp, _d, fns in os.walk(self.main_root) for f in fns)
        self.assertEqual(len(names), len(set(n.lower() for n in names)))
        self.assertFalse([n for n in names if "conflito" in n.lower() and "(conflito" in n.lower()])
        # terceira execução: nada a fazer
        r3 = run_copy(auth, self.catalog, self.main, [self.s1, self.s2], self.cfg, CancelToken(),
                      self.progress, self.ops, self.log)
        self.assertEqual(r3.verified + r3.already_present + r3.dirs_created, 0)

    def test_crash_after_rename_before_journal_is_recognized(self):
        self.build()
        self.analyze()
        # arquivo já no destino, idêntico, mas plano ainda PENDENTE (queda entre rename e registro)
        write(self.main_root, os.path.join("novo", "n.txt"), b"NEW")
        res, _ = self._copy()
        self.assertGreaterEqual(res.already_present, 1)
        self.assertEqual(res.failed, 0)
        self.assertEqual(rd(os.path.join(self.main_root, "novo", "n.txt")), b"NEW")

    def test_destination_appears_after_analysis_is_never_overwritten(self):
        self.build()
        self.analyze()
        write(self.main_root, os.path.join("novo", "n.txt"), b"SOMETHING ELSE")   # surgiu depois
        res, _ = self._copy()
        self.assertEqual(rd(os.path.join(self.main_root, "novo", "n.txt")), b"SOMETHING ELSE")
        conf = os.path.join(self.main_root, CONFLICT_DIR, self.s1.tag(), "novo", "n.txt")
        self.assertEqual(rd(conf), b"NEW")
        self.assertEqual(res.failed, 0, res.errors)

    def test_source_changed_after_analysis_fails_without_copy(self):
        self.build()
        self.analyze()
        write(self.s1_root, os.path.join("novo", "n.txt"), b"CHANGED!")
        res, paths = self._copy()
        self.assertEqual(res.failed, 1)
        self.assertFalse(os.path.exists(os.path.join(self.main_root, "novo", "n.txt")))
        self.assertFalse(paths["summary"]["consolidacao_completa"])
        with open(paths["erros"], encoding="utf-8-sig") as f:
            self.assertIn("alterada", f.read())

    def test_verification_failure_discards_part(self):
        self.build()
        self.analyze()
        from comparador_hd import copier
        real = copier.sha256_file

        def bad(path, chunk, cancel=None, on_bytes=None):
            if path.endswith(PART_SUFFIX) and "n.txt" in path:
                return "0" * 64, 3
            return real(path, chunk, cancel, on_bytes)
        with mock.patch.object(copier, "sha256_file", side_effect=bad):
            res, _ = self._copy()
        self.assertFalse(os.path.exists(os.path.join(self.main_root, "novo", "n.txt")))
        for dp, _d, fns in os.walk(self.main_root):
            self.assertFalse([f for f in fns if f.endswith(PART_SUFFIX)])
        self.assertGreaterEqual(res.failed, 1)

    def test_reverify_detects_corruption(self):
        self.build()
        self.analyze()
        res, _ = self._copy()
        with open(os.path.join(self.main_root, "docs", "d.txt"), "wb") as f:
            f.write(b"CORROMPIDO")
        ok, bad = verify_copied(self.catalog, self.main, 4096, self.cancel, self.progress, self.ops, self.log)
        self.assertEqual(bad, 1)


class TestSafeFs(Env):
    def test_blocks_outside_and_sources_and_overwrite(self):
        w = SafeWriter(self.main_root, [self.s1_root])
        with self.assertRaises(SafetyError):
            w.check_dest(os.path.join(self.s1_root, "x.txt"))
        with self.assertRaises(SafetyError):
            w.check_dest(os.path.join(self.base, "fora.txt"))
        with self.assertRaises(SafetyError):
            w.check_dest(os.path.join(self.main_root, "..", "ORIGEM1", "x"))
        with self.assertRaises(SafetyError):
            w.dest_path("..\\x")
        with self.assertRaises(SafetyError):
            w.dest_path("C:\\x")
        with self.assertRaises(SafetyError):
            w.discard_part(os.path.join(self.main_root, "importante.txt"))
        final = write(self.main_root, "ja_existe.txt", b"x")
        part, fh = w.open_part(os.path.join(self.main_root, "novo.txt"))
        fh.write(b"y"); fh.close()
        with self.assertRaises(FileExistsError):
            w.commit_part(part, final)
        self.assertEqual(rd(final), b"x")
        w.discard_part(part)
        with self.assertRaises(SafetyError):
            SafeWriter(self.main_root, [self.main_root])


class TestStaticSafety(unittest.TestCase):
    """Garante, por inspeção do código, que nada apaga/renomeia/formata fora do módulo seguro."""

    def test_no_destructive_calls_outside_safe_fs(self):
        import re
        pkg = os.path.join(os.path.dirname(os.path.dirname(__file__)), "comparador_hd")
        bad = re.compile(r"os\.(remove|unlink|rmdir|removedirs|rename|renames|replace)\(|shutil\.(rmtree|move|copy|copy2|copyfile)\(|"
                         r"subprocess|diskpart|format\.com|os\.system|\.truncate\(")
        allowed = {"safe_fs.py": {"os.remove(", "os.rename("}, "config.py": {"os.replace("}}
        for fn in os.listdir(pkg):
            if not fn.endswith(".py"):
                continue
            text = rd(os.path.join(pkg, fn)).decode("utf-8")
            for m in bad.finditer(text):
                if m.group(0) in allowed.get(fn, set()):
                    continue
                self.fail(f"Chamada proibida em {fn}: {m.group(0)}")

    def test_open_modes_for_writing_only_in_expected_modules(self):
        import re
        pkg = os.path.join(os.path.dirname(os.path.dirname(__file__)), "comparador_hd")
        w_open = re.compile(r"open\([^)]*['\"](w|a|x|r\+|wb|ab|xb)b?['\"]")
        allowed = {"safe_fs.py", "reports.py", "config.py", "logsetup.py"}
        for fn in os.listdir(pkg):
            if fn.endswith(".py") and fn not in allowed:
                text = rd(os.path.join(pkg, fn)).decode("utf-8")
                self.assertIsNone(w_open.search(text), f"open() de escrita em {fn}")


if __name__ == "__main__":
    unittest.main()
