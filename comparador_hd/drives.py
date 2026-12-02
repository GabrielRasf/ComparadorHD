"""Detecção de unidades Windows (somente metadados, via WinAPI; não lê arquivos)."""
from __future__ import annotations

import ctypes
import os
import shutil
from dataclasses import dataclass
from typing import List, Optional

from .common import DriveSpec

DRIVE_TYPES = {0: "Desconhecido", 1: "Inexistente", 2: "Removível", 3: "Fixo",
               4: "Rede", 5: "CD/DVD", 6: "RAM"}


@dataclass
class DriveInfo:
    letter: str          # 'E:'
    root: str            # 'E:\\'
    label: str
    serial: str          # hex 8 dígitos
    fs: str
    dtype: int
    total: int
    free: int

    @property
    def type_name(self) -> str:
        return DRIVE_TYPES.get(self.dtype, str(self.dtype))


def system_drive() -> str:
    return os.environ.get("SystemDrive", "C:").upper()[:2]


def normalize_letter(text: str) -> str:
    t = text.strip().rstrip("\\/").upper()
    if len(t) == 1:
        t += ":"
    if len(t) != 2 or not t[0].isalpha() or t[1] != ":":
        raise ValueError(f"Letra de unidade inválida: {text!r}")
    return t


def get_drive_info(letter: str) -> Optional[DriveInfo]:
    """Metadados da unidade. Retorna None se não existir/pronta."""
    if os.name != "nt":
        return None
    letter = normalize_letter(letter)
    root = letter + "\\"
    k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    old = k32.SetErrorMode(1)  # SEM_FAILCRITICALERRORS: sem pop-ups em unidades vazias
    try:
        dtype = k32.GetDriveTypeW(root)
        if dtype in (0, 1):
            return None
        label = ctypes.create_unicode_buffer(261)
        fsname = ctypes.create_unicode_buffer(261)
        serial = ctypes.c_uint32(0)
        maxlen = ctypes.c_uint32(0)
        flags = ctypes.c_uint32(0)
        ok = k32.GetVolumeInformationW(root, label, 261, ctypes.byref(serial),
                                       ctypes.byref(maxlen), ctypes.byref(flags), fsname, 261)
        if not ok:
            return None
        try:
            du = shutil.disk_usage(root)
            total, free = du.total, du.free
        except OSError:
            total = free = 0
        return DriveInfo(letter, root, label.value, f"{serial.value:08X}", fsname.value,
                         dtype, total, free)
    finally:
        k32.SetErrorMode(old)


def list_drives() -> List[DriveInfo]:
    if os.name != "nt":
        return []
    k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    mask = k32.GetLogicalDrives()
    out: List[DriveInfo] = []
    for i in range(26):
        if mask & (1 << i):
            info = get_drive_info(chr(65 + i) + ":")
            if info and info.dtype in (2, 3, 4):
                out.append(info)
    return out


def cluster_size(root: str) -> int:
    """Tamanho de cluster (para estimar o espaço real ocupado). Padrão 4096."""
    if os.name != "nt":
        return 4096
    try:
        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        spc = ctypes.c_uint32(); bps = ctypes.c_uint32()
        fc = ctypes.c_uint32(); tc = ctypes.c_uint32()
        if k32.GetDiskFreeSpaceW(root, ctypes.byref(spc), ctypes.byref(bps),
                                 ctypes.byref(fc), ctypes.byref(tc)):
            return max(512, spc.value * bps.value)
    except Exception:
        pass
    return 4096


def probe_serial(root: str) -> str:
    """Número de série atual do volume em `root` ('' se indisponível)."""
    info = get_drive_info(root[:2]) if os.name == "nt" and len(root) >= 2 else None
    return info.serial if info else ""


def build_specs(main_letter: str, source_letters: List[str]) -> List[DriveSpec]:
    """Cria DriveSpecs (principal primeiro, depois origens na ordem de prioridade).

    Validações de segurança: principal != origem, sem repetidas, principal != unidade do Windows.
    """
    main_letter = normalize_letter(main_letter)
    sources = [normalize_letter(s) for s in source_letters]
    if not sources:
        raise ValueError("Selecione ao menos uma unidade de origem.")
    if len(set(sources)) != len(sources):
        raise ValueError("Há unidades de origem repetidas.")
    if main_letter in sources:
        raise ValueError("O HD principal não pode ser também uma unidade de origem.")
    if main_letter == system_drive():
        raise ValueError(f"A unidade do Windows ({main_letter}) não pode ser o HD principal.")

    specs: List[DriveSpec] = []
    for prio, (letter, role) in enumerate([(main_letter, "main")] + [(s, "source") for s in sources]):
        info = get_drive_info(letter)
        if info is None:
            raise ValueError(f"Unidade {letter} não encontrada ou não está pronta.")
        specs.append(DriveSpec(key=info.serial, role=role, root=info.root, letter=letter,
                               label=info.label, serial=info.serial, fs=info.fs,
                               priority=prio))
    keys = [s.key for s in specs]
    if len(set(keys)) != len(keys):
        # Clones têm o mesmo número de série: desambigua com a letra.
        for s in specs:
            s.key = f"{s.letter.rstrip(':')}-{s.serial}"
    return specs
