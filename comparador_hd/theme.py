"""Tema claro/escuro para a interface (tkinter/ttk)."""
from __future__ import annotations

import ctypes
import os
import tkinter as tk
from tkinter import ttk
from typing import List

THEMES = {
    "light": dict(bg="#f0f0f0", fg="#000000", field="#ffffff", select="#0078d4", selfg="#ffffff",
                  muted="#555555", warn="#8a4b00", danger="#a00000"),
    "dark": dict(bg="#1e1e1e", fg="#e6e6e6", field="#2b2b2b", select="#0e639c", selfg="#ffffff",
                 muted="#9aa0a6", warn="#e0a458", danger="#ff6b6b", border="#454545", btn="#333333",
                 hover="#3d3d3d", trough="#2b2b2b", bar="#3fb950", disabled="#7a7a7a"),
}


def system_prefers_dark() -> bool:
    """True se o Windows está configurado com tema escuro para aplicativos."""
    if os.name != "nt":
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


def set_titlebar_dark(window: tk.Misc, dark: bool) -> None:
    """Barra de título escura no Windows 10/11 (silenciosamente ignorado se não suportado)."""
    if os.name != "nt":
        return
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())  # type: ignore[attr-defined]
        val = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (20; 19 em builds antigos)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val),  # type: ignore[attr-defined]
                                                          ctypes.sizeof(val)) == 0:
                break
    except Exception:
        pass


class ThemeManager:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.style = ttk.Style(root)
        self.default_theme = self.style.theme_use()
        self.dark = False
        self._texts: List[tk.Text] = []
        self._windows: List[tk.Misc] = []

    # ------------------------------------------------------------ registro
    def register_text(self, widget: tk.Text) -> None:
        self._texts.append(widget)
        self._style_text(widget)

    def register_window(self, win: tk.Misc) -> None:
        self._windows.append(win)
        self._style_window(win)

    def _colors(self) -> dict:
        return THEMES["dark" if self.dark else "light"]

    def _style_text(self, t: tk.Text) -> None:
        c = self._colors()
        try:
            t.configure(bg=c["field"], fg=c["fg"], insertbackground=c["fg"],
                        selectbackground=c["select"], selectforeground=c["selfg"])
        except tk.TclError:
            pass

    def _style_window(self, w: tk.Misc) -> None:
        try:
            w.configure(bg=self._colors()["bg"])
            set_titlebar_dark(w, self.dark)
        except tk.TclError:
            pass

    # ------------------------------------------------------------ aplicação
    def apply(self, dark: bool) -> None:
        self.dark = bool(dark)
        c = self._colors()
        st = self.style
        st.theme_use("clam" if self.dark else self.default_theme)
        for name, key in (("Muted", "muted"), ("Warn", "warn"), ("Danger", "danger")):
            st.configure(f"{name}.TLabel", foreground=c[key])
        if self.dark:
            self._configure_dark(c)
        self.root.option_add("*TCombobox*Listbox.background", c["field"])
        self.root.option_add("*TCombobox*Listbox.foreground", c["fg"])
        self.root.option_add("*TCombobox*Listbox.selectBackground", c["select"])
        self.root.option_add("*TCombobox*Listbox.selectForeground", c["selfg"])
        self._windows = [w for w in self._windows if self._alive(w)]
        self._style_window(self.root)
        for w in self._windows:
            self._style_window(w)
        for t in self._texts:
            self._style_text(t)

    @staticmethod
    def _alive(w: tk.Misc) -> bool:
        try:
            return bool(w.winfo_exists())
        except tk.TclError:
            return False

    def _configure_dark(self, c: dict) -> None:
        st = self.style
        bg, fg, field = c["bg"], c["fg"], c["field"]
        st.configure(".", background=bg, foreground=fg, fieldbackground=field, bordercolor=c["border"],
                     darkcolor=c["border"], lightcolor=c["border"], troughcolor=c["trough"],
                     focuscolor=c["select"], selectbackground=c["select"], selectforeground=c["selfg"],
                     insertcolor=fg)
        st.map(".", foreground=[("disabled", c["disabled"])])
        st.configure("TFrame", background=bg)
        st.configure("TLabel", background=bg, foreground=fg)
        st.configure("TLabelframe", background=bg, bordercolor=c["border"])
        st.configure("TLabelframe.Label", background=bg, foreground=fg)
        st.configure("TButton", background=c["btn"], foreground=fg, bordercolor=c["border"], padding=(10, 4))
        st.map("TButton", background=[("disabled", bg), ("pressed", c["select"]), ("active", c["hover"])],
               foreground=[("disabled", c["disabled"])])
        st.configure("TCheckbutton", background=bg, foreground=fg)
        st.map("TCheckbutton", background=[("active", bg)],
               indicatorcolor=[("selected", c["select"]), ("!selected", field)])
        for w in ("TEntry", "TCombobox", "TSpinbox"):
            st.configure(w, fieldbackground=field, foreground=fg, insertcolor=fg, arrowcolor=fg,
                         background=c["btn"], bordercolor=c["border"])
            st.map(w, fieldbackground=[("readonly", field), ("disabled", bg)],
                   foreground=[("disabled", c["disabled"])], selectbackground=[("!focus", c["select"])])
        st.configure("Treeview", background=field, fieldbackground=field, foreground=fg,
                     bordercolor=c["border"], rowheight=22)
        st.map("Treeview", background=[("selected", c["select"])], foreground=[("selected", c["selfg"])])
        st.configure("Treeview.Heading", background=c["btn"], foreground=fg, relief="flat",
                     bordercolor=c["border"])
        st.map("Treeview.Heading", background=[("active", c["hover"])])
        st.configure("TNotebook", background=bg, bordercolor=c["border"])
        st.configure("TNotebook.Tab", background=c["btn"], foreground=fg, padding=(12, 4),
                     bordercolor=c["border"])
        st.map("TNotebook.Tab", background=[("selected", field), ("active", c["hover"])],
               foreground=[("selected", fg)])
        for orient in ("Vertical", "Horizontal"):
            st.configure(f"{orient}.TScrollbar", background=c["btn"], troughcolor=c["trough"],
                         arrowcolor=fg, bordercolor=c["border"])
            st.map(f"{orient}.TScrollbar", background=[("active", c["hover"])])
        st.configure("Horizontal.TProgressbar", background=c["bar"], troughcolor=c["trough"],
                     bordercolor=c["border"], lightcolor=c["bar"], darkcolor=c["bar"])
