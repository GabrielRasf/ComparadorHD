"""Catálogo SQLite: arquivos varridos, hashes (cache), plano de cópia e diário de estado.

O banco vive na pasta de dados LOCAL (nunca em uma unidade de origem ou no HD principal).
"""
from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime
from typing import Any, Iterable, Iterator, List, Optional, Sequence

from .common import DriveSpec

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS drives(
  drive_key TEXT PRIMARY KEY, role TEXT, letter TEXT, root TEXT, label TEXT, serial TEXT,
  fs TEXT, priority INTEGER, total INTEGER, free INTEGER, scanned_at TEXT);
CREATE TABLE IF NOT EXISTS files(
  id INTEGER PRIMARY KEY,
  drive_key TEXT NOT NULL, rel_path TEXT NOT NULL, rel_key TEXT NOT NULL,
  name TEXT, ext TEXT,
  kind TEXT NOT NULL DEFAULT 'file',      -- file | emptydir | dir_error | ignored | partial
  size INTEGER, mtime_ns INTEGER, attrs INTEGER, hidden INTEGER DEFAULT 0, system INTEGER DEFAULT 0,
  sha256 TEXT,
  status TEXT NOT NULL DEFAULT 'ok',      -- ok | error | ignored
  error TEXT, scan_id INTEGER,
  UNIQUE(drive_key, rel_key));
CREATE INDEX IF NOT EXISTS idx_files_hash ON files(sha256);
CREATE INDEX IF NOT EXISTS idx_files_drive_hash ON files(drive_key, sha256);
CREATE INDEX IF NOT EXISTS idx_files_size ON files(size);
CREATE TABLE IF NOT EXISTS plan(
  file_id INTEGER PRIMARY KEY REFERENCES files(id),
  analysis_id INTEGER,
  category TEXT, path_diff INTEGER DEFAULT 0, dup INTEGER DEFAULT 0,
  action TEXT,                            -- copy | mkdir | none
  dest_rel TEXT, dest_key TEXT, note TEXT, main_sha256 TEXT,
  state TEXT DEFAULT 'PENDENTE', copy_error TEXT, dest_sha256 TEXT, updated_at TEXT);
CREATE INDEX IF NOT EXISTS idx_plan_dest ON plan(dest_key);
CREATE INDEX IF NOT EXISTS idx_plan_state ON plan(state);
"""


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class Catalog:
    def __init__(self, data_dir: str) -> None:
        os.makedirs(data_dir, exist_ok=True)
        self.path = os.path.join(data_dir, "catalogo.sqlite3")
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False, timeout=60)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # ------------------------------------------------------------ básicos
    def close(self) -> None:
        with self._lock:
            self.conn.commit()
            self.conn.close()

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self.conn.execute(sql, params)

    def query(self, sql: str, params: Sequence[Any] = ()) -> List[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    def one(self, sql: str, params: Sequence[Any] = ()) -> Optional[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(sql, params).fetchone()

    def scalar(self, sql: str, params: Sequence[Any] = (), default: Any = 0) -> Any:
        r = self.one(sql, params)
        return default if r is None or r[0] is None else r[0]

    def commit(self) -> None:
        with self._lock:
            self.conn.commit()

    def iterate_by_id(self, base_sql: str, params: Sequence[Any] = (), batch: int = 2000,
                      id_col: str = "id", row_key: Optional[str] = None) -> Iterator[sqlite3.Row]:
        """`base_sql` deve conter WHERE e NÃO ter ORDER/LIMIT; pagina por id crescente."""
        last = -1
        row_key = row_key or id_col
        while True:
            rows = self.query(f"{base_sql} AND {id_col} > ? ORDER BY {id_col} LIMIT {batch}",
                              (*params, last))
            if not rows:
                return
            for r in rows:
                yield r
            last = rows[-1][row_key]

    # ------------------------------------------------------------ meta
    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        r = self.one("SELECT value FROM meta WHERE key=?", (key,))
        return r[0] if r else default

    def set_meta(self, key: str, value: Any) -> None:
        with self._lock:
            self.conn.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                              "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
            self.conn.commit()

    # ------------------------------------------------------------ unidades
    def register_drive(self, spec: DriveSpec, total: int = 0, free: int = 0) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO drives(drive_key,role,letter,root,label,serial,fs,priority,total,free,scanned_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(drive_key) DO UPDATE SET "
                "role=excluded.role, letter=excluded.letter, root=excluded.root, label=excluded.label,"
                "serial=excluded.serial, fs=excluded.fs, priority=excluded.priority, total=excluded.total,"
                "free=excluded.free",
                (spec.key, spec.role, spec.letter, spec.root, spec.label, spec.serial, spec.fs,
                 spec.priority, total, free, None))
            self.conn.commit()

    def mark_drive_scanned(self, drive_key: str) -> None:
        self.execute("UPDATE drives SET scanned_at=? WHERE drive_key=?", (now(), drive_key))
        self.commit()

    def drives(self) -> List[sqlite3.Row]:
        return self.query("SELECT * FROM drives ORDER BY priority")

    def drive(self, drive_key: str) -> Optional[sqlite3.Row]:
        return self.one("SELECT * FROM drives WHERE drive_key=?", (drive_key,))

    def forget_other_drives(self, keep_keys: Iterable[str]) -> None:
        """Remove do catálogo unidades que não fazem mais parte da configuração atual."""
        keep = list(keep_keys)
        ph = ",".join("?" * len(keep)) or "''"
        with self._lock:
            self.conn.execute(f"DELETE FROM plan WHERE file_id IN (SELECT id FROM files WHERE drive_key NOT IN ({ph}))", keep)
            self.conn.execute(f"DELETE FROM files WHERE drive_key NOT IN ({ph})", keep)
            self.conn.execute(f"DELETE FROM drives WHERE drive_key NOT IN ({ph})", keep)
            self.conn.commit()

    # ------------------------------------------------------------ varredura
    def next_scan_id(self) -> int:
        n = int(self.get_meta("scan_id", "0") or 0) + 1
        self.set_meta("scan_id", n)
        return n

    def upsert_entries(self, drive_key: str, scan_id: int, entries: List[dict]) -> None:
        """Insere/atualiza; preserva o hash se tamanho e mtime não mudaram (cache validado)."""
        if not entries:
            return
        rows = [(drive_key, e["rel_path"], e["rel_key"], e.get("name"), e.get("ext"),
                 e.get("kind", "file"), e.get("size"), e.get("mtime_ns"), e.get("attrs"),
                 int(e.get("hidden", 0)), int(e.get("system", 0)), e.get("status", "ok"),
                 e.get("error"), scan_id) for e in entries]
        with self._lock:
            self.conn.executemany(
                "INSERT INTO files(drive_key,rel_path,rel_key,name,ext,kind,size,mtime_ns,attrs,hidden,"
                "system,status,error,scan_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(drive_key,rel_key) DO UPDATE SET "
                " sha256 = CASE WHEN files.size IS excluded.size AND files.mtime_ns IS excluded.mtime_ns "
                "               AND files.kind = excluded.kind AND excluded.status='ok' "
                "          THEN files.sha256 ELSE NULL END,"
                " rel_path=excluded.rel_path, name=excluded.name, ext=excluded.ext, kind=excluded.kind,"
                " size=excluded.size, mtime_ns=excluded.mtime_ns, attrs=excluded.attrs,"
                " hidden=excluded.hidden, system=excluded.system, status=excluded.status,"
                " error=excluded.error, scan_id=excluded.scan_id", rows)
            self.conn.commit()

    def purge_unseen(self, drive_key: str, scan_id: int) -> int:
        with self._lock:
            self.conn.execute("DELETE FROM plan WHERE file_id IN "
                              "(SELECT id FROM files WHERE drive_key=? AND scan_id<>?)", (drive_key, scan_id))
            cur = self.conn.execute("DELETE FROM files WHERE drive_key=? AND scan_id<>?", (drive_key, scan_id))
            self.conn.commit()
            return cur.rowcount

    # ------------------------------------------------------------ hash
    def pending_hash_stats(self, drive_key: str) -> tuple[int, int]:
        r = self.one("SELECT COUNT(*), COALESCE(SUM(size),0) FROM files WHERE drive_key=? AND kind='file' "
                     "AND status='ok' AND sha256 IS NULL", (drive_key,))
        return int(r[0]), int(r[1])

    def iter_pending_hash(self, drive_key: str) -> Iterator[sqlite3.Row]:
        return self.iterate_by_id("SELECT * FROM files WHERE drive_key=? AND kind='file' "
                                  "AND status='ok' AND sha256 IS NULL", (drive_key,), batch=500)

    def set_hash(self, file_id: int, sha: str) -> None:
        self.execute("UPDATE files SET sha256=? WHERE id=?", (sha, file_id))

    def set_file_error(self, file_id: int, error: str) -> None:
        self.execute("UPDATE files SET status='error', error=?, sha256=NULL WHERE id=?", (error, file_id))

    # ------------------------------------------------------------ plano
    def clear_plan(self) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM plan")
            self.conn.commit()

    def insert_plan(self, rows: List[tuple]) -> None:
        with self._lock:
            self.conn.executemany(
                "INSERT OR REPLACE INTO plan(file_id,analysis_id,category,path_diff,action,dest_rel,"
                "dest_key,note,main_sha256,state,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows)
            self.conn.commit()

    def set_state(self, file_id: int, state: str, error: Optional[str] = None,
                  dest_sha: Optional[str] = None, dest_rel: Optional[str] = None,
                  category: Optional[str] = None, note: Optional[str] = None) -> None:
        sets = ["state=?", "copy_error=?", "updated_at=?"]
        params: List[Any] = [state, error, now()]
        if dest_sha is not None:
            sets.append("dest_sha256=?"); params.append(dest_sha)
        if dest_rel is not None:
            from .common import rel_key
            sets.append("dest_rel=?"); params.append(dest_rel)
            sets.append("dest_key=?"); params.append(rel_key(dest_rel))
        if category is not None:
            sets.append("category=?"); params.append(category)
        if note is not None:
            sets.append("note=?"); params.append(note)
        params.append(file_id)
        with self._lock:
            self.conn.execute(f"UPDATE plan SET {', '.join(sets)} WHERE file_id=?", params)
            self.conn.commit()

    def dest_key_taken(self, dest_key: str, except_file_id: int = -1) -> bool:
        return self.one("SELECT 1 FROM plan WHERE dest_key=? AND action IN ('copy','mkdir') "
                        "AND file_id<>? AND state<>'FALHOU' LIMIT 1", (dest_key, except_file_id)) is not None

    def pending_copy_rows(self, include_failed: bool = True) -> List[sqlite3.Row]:
        states = "('PENDENTE','COPIANDO','FALHOU')" if include_failed else "('PENDENTE','COPIANDO')"
        return self.query(
            "SELECT p.*, f.drive_key, f.rel_path, f.size, f.mtime_ns, f.attrs, f.sha256, f.kind, d.priority "
            "FROM plan p JOIN files f ON f.id=p.file_id JOIN drives d ON d.drive_key=f.drive_key "
            f"WHERE p.action IN ('copy','mkdir') AND p.state IN {states} "
            "ORDER BY p.action DESC, d.priority, f.rel_key")

    def pending_bytes(self, cluster: int = 4096, include_failed: bool = True) -> tuple[int, int, int]:
        """(arquivos, bytes lógicos, bytes alocados estimados) ainda por copiar."""
        states = "('PENDENTE','COPIANDO','FALHOU')" if include_failed else "('PENDENTE','COPIANDO')"
        r = self.one(
            "SELECT COUNT(*), COALESCE(SUM(f.size),0), COALESCE(SUM(((f.size + ? - 1)/?)*?),0) "
            "FROM plan p JOIN files f ON f.id=p.file_id "
            f"WHERE p.action='copy' AND p.state IN {states}", (cluster, cluster, cluster))
        return int(r[0]), int(r[1]), int(r[2])

    def recompute_flags(self) -> None:
        """Marca duplicidade por SHA-256 entre HDs diferentes (ignora arquivos de 0 bytes)."""
        with self._lock:
            self.conn.execute("UPDATE plan SET dup=0")
            self.conn.execute(
                "UPDATE plan SET dup=1 WHERE file_id IN ("
                " SELECT f.id FROM files f WHERE f.sha256 IN ("
                "   SELECT sha256 FROM files WHERE sha256 IS NOT NULL AND size>0 AND kind='file' "
                "   GROUP BY sha256 HAVING COUNT(DISTINCT drive_key)>1))")
            self.conn.commit()
