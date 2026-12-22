import argparse
import datetime
import importlib.util
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path


def _get_app_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "executable"):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


APP_DIR = _get_app_dir()
SOURCE_SCRIPT_PATH = Path(__file__).resolve()
LIBS_DIR = APP_DIR / "libs"
CONFIG_PATH = APP_DIR / "config.json"
DEFAULT_FAV_DIR = APP_DIR / "favorites"
GET_PIP_URL = "https://bootstrap.pypa.io/get-pip.py"

WINE_EXECUTABLE_SUFFIXES = {
    ".exe",
    ".bat",
    ".msi",
    ".msu",
    ".com",
    ".cmd",
    ".scr",
    ".cpl",
}

NATIVE_BLOCKED_SUFFIXES = {
    ".dll",
    ".so",
    ".dylib",
}


def _find_mako_renderer_launcher() -> str | None:
    """Return path to MAKO Renderer launcher if installed on the system, else None."""
    candidates: list[Path] = []
    for name in ("mako-launch", "mako-run"):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))
        for base in (Path.home() / ".local" / "bin", Path("/usr/local/bin"), Path("/usr/bin")):
            candidates.append(base / name)

    for candidate in candidates:
        try:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate.resolve())
        except OSError:
            continue
    return None



def _mako_config_path() -> Path:
    """Resolve MAKO's active configuration path."""
    explicit = os.environ.get("MAKO_CONFIG", "").strip()
    if explicit:
        return Path(explicit).expanduser()

    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    config_home = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return config_home / "mako-render" / "conf.toml"


def _ensure_mako_profile(profile_name: str) -> Path:
    """Create a basic MAKO profile for this app/game if it does not exist."""
    profile_name = str(profile_name).strip() or "Application"
    config_path = _mako_config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)

    existing_text = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    if not existing_text.strip():
        existing_text = "version = 2\n\n"
    elif not re.search(r"(?m)^version\s*=", existing_text):
        existing_text = "version = 2\n\n" + existing_text

    try:
        import tomllib
        parsed = tomllib.loads(existing_text)
    except Exception as exc:
        raise ValueError(f"MAKO config is not valid TOML: {exc}") from exc

    profiles = parsed.get("profile", [])
    profile_names = {
        str(item.get("name", ""))
        for item in profiles
        if isinstance(item, dict)
    } if isinstance(profiles, list) else set()

    # Keep existing profiles and their settings untouched.
    if profile_name not in profile_names:
        quoted_name = json.dumps(profile_name, ensure_ascii=False)
        separator = "" if existing_text.endswith("\n\n") else (
            "\n" if existing_text.endswith("\n") else "\n\n"
        )
        existing_text += (
            f"{separator}[[profile]]\n"
            f"name = {quoted_name}\n"
            "active_in = []\n"
            "frame_generation_provisioned = true\n"
            "frame_generation_enabled = true\n"
            "multiplier = 2\n"
        )

    config_path.write_text(existing_text, encoding="utf-8")
    return config_path


def _has_pip(python_exe: str, extra_env: dict[str, str] | None = None) -> bool:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [python_exe, "-m", "pip", "--version"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    return proc.returncode == 0


def _bootstrap_portable_pip(work_dir: Path) -> dict[str, str] | None:
    """Download get-pip.py and install pip into `work_dir/pip_pkg` without touching system Python."""
    pip_pkg_dir = work_dir / "pip_pkg"
    script_path = work_dir / "get-pip.py"
    pip_pkg_dir.mkdir(parents=True, exist_ok=True)

    print(f"pip not found in {sys.executable}; downloading portable pip into {work_dir}...")
    try:
        urllib.request.urlretrieve(GET_PIP_URL, script_path)
        subprocess.run(
            [
                sys.executable,
                str(script_path),
                "--target",
                str(pip_pkg_dir),
                "--no-warn-script-location",
            ],
            check=True,
        )
    except Exception as exc:
        print(f"Warning: could not bootstrap portable pip: {exc}")
        return None

    extra_env = {"PYTHONPATH": str(pip_pkg_dir)}
    if _has_pip(sys.executable, extra_env=extra_env):
        return extra_env
    return None


def _ensure_package_in_libs(import_name: str, packages: tuple[str, ...], label: str) -> None:
    """Ensure a Python package is importable, installing into `LIBS_DIR` if needed."""
    if LIBS_DIR.exists() and str(LIBS_DIR) not in sys.path:
        sys.path.insert(0, str(LIBS_DIR))

    if importlib.util.find_spec(import_name) is not None:
        return

    LIBS_DIR.mkdir(parents=True, exist_ok=True)
    extra_env: dict[str, str] | None = None

    if not _has_pip(sys.executable):
        with tempfile.TemporaryDirectory(prefix="padrun_pip_") as tmp_str:
            tmp_dir = Path(tmp_str)
            boot_env = _bootstrap_portable_pip(tmp_dir)
            if not boot_env:
                raise RuntimeError(
                    f"No `pip` available and automatic `get-pip.py` bootstrap failed while installing {label}. "
                    f"Install `python3-pip` via your package manager or place `{label}` into `{LIBS_DIR}`."
                )
            _install_packages_into_libs(packages, label, boot_env)
            if str(LIBS_DIR) not in sys.path:
                sys.path.insert(0, str(LIBS_DIR))
            return

    _install_packages_into_libs(packages, label, extra_env)
    if str(LIBS_DIR) not in sys.path:
        sys.path.insert(0, str(LIBS_DIR))


def ensure_portable_dependencies() -> None:
    """Ensure `pygame` (via `pygame-ce` or `pygame`) is installed inside `APP_DIR / 'libs'`."""
    _ensure_package_in_libs("pygame", ("pygame-ce", "pygame"), "pygame")


def _install_packages_into_libs(
    packages: tuple[str, ...],
    label: str,
    extra_env: dict[str, str] | None = None,
) -> None:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)

    for pkg in packages:
        print(f"Installing portable `{pkg}` ({label}) into {LIBS_DIR}...")
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--upgrade",
                "--target",
                str(LIBS_DIR),
                "--no-warn-script-location",
                pkg,
            ],
            env=env,
        )
        if proc.returncode == 0:
            importlib.invalidate_caches()
            return

    raise RuntimeError(f"Failed to install any of {packages} into {LIBS_DIR} using {sys.executable}.")


def build_portable_linux_executable(output_dir: Path | None = None) -> Path:
    """Build a standalone single-file Linux executable for padrun using PyInstaller."""
    if sys.platform != "linux":
        raise RuntimeError(
            f"Portable Linux executable generation is only supported on Linux (current platform: {sys.platform})."
        )

    ensure_portable_dependencies()
    _ensure_package_in_libs("PyInstaller", ("pyinstaller",), "PyInstaller")

    dist_dir = (output_dir or (APP_DIR / "dist")).expanduser().resolve()
    dist_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="padrun_build_") as tmp_str:
        tmp_dir = Path(tmp_str)
        work_path = tmp_dir / "build"
        spec_path = tmp_dir / "spec"

        cmd = [
            sys.executable,
            "-m",
            "PyInstaller",
            "--onefile",
            "--noconfirm",
            "--clean",
            "--name",
            "padrun",
            "--distpath",
            str(dist_dir),
            "--workpath",
            str(work_path),
            "--specpath",
            str(spec_path),
            "--collect-all",
            "pygame",
            "--hidden-import",
            "tkinter",
            "--hidden-import",
            "tkinter.filedialog",
            "--hidden-import",
            "tkinter.ttk",
        ]

        if LIBS_DIR.exists():
            cmd.extend(["--add-data", f"{LIBS_DIR}:libs"])

        cmd.append(str(SOURCE_SCRIPT_PATH))

        env = os.environ.copy()
        if str(LIBS_DIR) not in env.get("PYTHONPATH", ""):
            env["PYTHONPATH"] = f"{LIBS_DIR}:{env['PYTHONPATH']}" if env.get("PYTHONPATH") else str(LIBS_DIR)

        print(f"Building portable Linux executable into {dist_dir}...")
        subprocess.run(cmd, check=True, env=env)

    exe_path = dist_dir / "padrun"
    if not exe_path.exists():
        raise RuntimeError(f"PyInstaller completed without producing {exe_path}")

    current_mode = exe_path.stat().st_mode
    exe_path.chmod(current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    print(f"Portable Linux executable created: {exe_path}")
    return exe_path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="padrun — gamepad app and game launcher")
    parser.add_argument(
        "--build-linux",
        "--make-portable",
        "--build",
        action="store_true",
        dest="build_linux",
        help="Build a standalone portable Linux executable using PyInstaller and exit.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Target directory for the generated Linux executable (default: ./dist).",
    )
    return parser.parse_args(argv)


def _prepare_runtime() -> None:
    ensure_portable_dependencies()
    global tk, filedialog, ttk, pygame
    import tkinter as _tk
    from tkinter import filedialog as _filedialog, ttk as _ttk
    import pygame as _pygame

    tk = _tk
    filedialog = _filedialog
    ttk = _ttk
    pygame = _pygame


DEFAULT_BUTTONS = {
    "confirm": 0,
    "back": 1,
    "cycle_home_favorites": 3,
    "toggle_favorite_exe": 4,
    "page_up": 9,
    "page_down": 10,
    "settings": 6,
    "dpad_up": 11,
    "dpad_down": 12,
}

DEFAULT_PROFILE = {
    "mangohud": False,
    "mako_frame_gen": False,
    "wine_prefix": "",
    "runner_override": "",
    "wrapper": "",
    "env_vars": "",
    "launch_args": "",
}

DEFAULT_CONFIG = {
    "wine_binary": "wine",
    "custom_wine_binary": "",
    "default_wrapper": "",
    "favorites_dir": str(DEFAULT_FAV_DIR),
    "favorite_exes": [],
    "launch_profiles": {},
    "launch_log": {},
    "show_hidden": False,
    "deadzone": 0.45,
    "repeat_delay_ms": 380,
    "repeat_interval_ms": 110,
    "buttons": dict(DEFAULT_BUTTONS),
}

THEME = {
    "bg_app": "#12151c",
    "bg_surface": "#1a1f2b",
    "bg_elevated": "#232a3a",
    "bg_input": "#141821",
    "bg_select": "#2c5e8a",
    "fg_primary": "#eef2f8",
    "fg_muted": "#9aa6bc",
    "accent": "#4da3ff",
    "border": "#2b3345",
    "warning": "#f2b84b",
    "danger": "#e05a6d",
    "danger_bg": "#59212b",
    "success": "#4fd18b",
}


def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if CONFIG_PATH.exists():
        try:
            with CONFIG_PATH.open("r", encoding="utf-8") as f:
                user_cfg = json.load(f)
            cfg.update({k: v for k, v in user_cfg.items() if k != "buttons"})
            if isinstance(user_cfg.get("buttons"), dict):
                cfg["buttons"].update(user_cfg["buttons"])
        except Exception as exc:
            print(f"Warning: could not read {CONFIG_PATH}: {exc}")
    cfg["buttons"].pop("custom_wine_launch", None)
    if "toggle_favorite_exe" not in cfg["buttons"] and "add_favorite_exe" in cfg["buttons"]:
        cfg["buttons"]["toggle_favorite_exe"] = cfg["buttons"]["add_favorite_exe"]
    if not isinstance(cfg.get("favorite_exes"), list):
        cfg["favorite_exes"] = []
    if not isinstance(cfg.get("launch_profiles"), dict):
        cfg["launch_profiles"] = {}
    if not isinstance(cfg.get("launch_log"), dict):
        cfg["launch_log"] = {}
    save_config(cfg)
    return cfg


def save_config(cfg: dict) -> None:
    try:
        with CONFIG_PATH.open("w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except Exception as exc:
        print(f"Warning: could not write {CONFIG_PATH}: {exc}")


def _norm_path_str(p: Path | str) -> str:
    path_obj = Path(p)
    try:
        return str(path_obj.resolve())
    except Exception:
        return str(path_obj)


def _is_elf_binary(file_path: Path) -> bool:
    try:
        with file_path.open("rb") as f:
            return f.read(4) == b"\x7fELF"
    except OSError:
        return False


def _is_linux_launchable(file_path: Path) -> bool:
    suffix = file_path.suffix.lower()
    if suffix == ".appimage":
        return True
    if suffix in NATIVE_BLOCKED_SUFFIXES or suffix in WINE_EXECUTABLE_SUFFIXES:
        return False
    if os.access(file_path, os.X_OK):
        return True
    return _is_elf_binary(file_path)


def _is_wine_launchable(file_path: Path) -> bool:
    return file_path.suffix.lower() in WINE_EXECUTABLE_SUFFIXES


def _is_favorite_candidate(file_path: Path) -> bool:
    return _is_wine_launchable(file_path) or _is_linux_launchable(file_path)


def _format_timestamp(ts: float | None) -> str:
    if not ts:
        return "Never"
    dt = datetime.datetime.fromtimestamp(ts)
    return dt.strftime("%Y-%m-%d %H:%M")


class ControllerFileManager:
    def __init__(self, root, cfg: dict):
        self.root = root
        self.cfg = cfg
        self.favorites_dir = self._ensure_favorites_dir()
        self.current_dir = self.favorites_dir
        self.entries: list[tuple[str, Path, bool]] = []  # (display_name, path, is_dir)
        self.running_procs: dict[str, subprocess.Popen] = {}
        self.cycle_idx = 0
        self.last_nav_dir = 0
        self.next_repeat_ms = 0
        self.window_focused = True
        self.notice_win = None
        self.active_modal = None
        self.modal_focusables: list = []
        self.modal_focus_idx = 0
        self.ignore_buttons_until_ms = 0
        self.context_menu = None
        self.context_menu_open = False
        self.context_menu_opened_at_ms = 0

        self._init_pygame_controllers()
        self._setup_styles()
        self._build_ui()
        self._setup_text_editing_support()
        self._bind_events()
        self._load_directory(self.current_dir)
        self._poll_controller()
        self._poll_processes()

    def _now_ms(self) -> int:
        try:
            return pygame.time.get_ticks()
        except Exception:
            return int(datetime.datetime.now().timestamp() * 1000)

    def _is_text_input_widget(self, widget) -> bool:
        if widget is None:
            return False
        return isinstance(widget, (tk.Entry, ttk.Entry, tk.Text, tk.Spinbox))

    def _is_readonly_widget(self, widget) -> bool:
        try:
            state = str(widget.cget("state"))
            return state in {"readonly", "disabled"}
        except Exception:
            return False

    def _has_selection(self, widget) -> bool:
        try:
            if isinstance(widget, tk.Text):
                return bool(widget.tag_ranges("sel"))
            return bool(widget.selection_present())
        except Exception:
            return False

    def _has_clipboard_text(self) -> bool:
        try:
            content = self.root.clipboard_get()
            return bool(content)
        except Exception:
            return False

    def _dismiss_context_menu(self, _event=None, force: bool = False) -> None:
        if not force and self.context_menu_open and (self._now_ms() - self.context_menu_opened_at_ms) < 150:
            return
        if self.context_menu is not None:
            try:
                if self.context_menu.winfo_exists():
                    self.context_menu.destroy()
            except Exception:
                pass
            self.context_menu = None
        self.context_menu_open = False

    def _on_outside_click_dismiss_menu(self, event) -> None:
        if not self.context_menu_open or self.context_menu is None:
            return
        if (self._now_ms() - self.context_menu_opened_at_ms) < 150:
            return
        try:
            if not self.context_menu.winfo_exists():
                self.context_menu = None
                self.context_menu_open = False
                return
            x0 = self.context_menu.winfo_rootx()
            y0 = self.context_menu.winfo_rooty()
            x1 = x0 + self.context_menu.winfo_width()
            y1 = y0 + self.context_menu.winfo_height()
            if not (x0 <= event.x_root <= x1 and y0 <= event.y_root <= y1):
                self._dismiss_context_menu(force=True)
        except Exception:
            self._dismiss_context_menu(force=True)

    def _select_all_text(self, widget) -> str:
        self._dismiss_context_menu(force=True)
        if not self._is_text_input_widget(widget):
            return ""
        try:
            widget.focus_set()
            if isinstance(widget, tk.Text):
                widget.tag_add("sel", "1.0", "end-1c")
                widget.mark_set("insert", "end-1c")
                widget.see("insert")
            else:
                widget.selection_range(0, tk.END)
                widget.icursor(tk.END)
        except Exception:
            pass
        return "break"

    def _copy_text(self, widget) -> str:
        self._dismiss_context_menu(force=True)
        if not self._is_text_input_widget(widget):
            return ""
        try:
            text_to_copy = ""
            if isinstance(widget, tk.Text):
                if widget.tag_ranges("sel"):
                    text_to_copy = widget.get("sel.first", "sel.last")
            else:
                if widget.selection_present():
                    text_to_copy = widget.selection_get()
                else:
                    text_to_copy = widget.get()
            if text_to_copy:
                self.root.clipboard_clear()
                self.root.clipboard_append(text_to_copy)
        except Exception:
            pass
        return "break"

    def _cut_text(self, widget) -> str:
        self._dismiss_context_menu(force=True)
        if not self._is_text_input_widget(widget) or self._is_readonly_widget(widget):
            return ""
        try:
            if isinstance(widget, tk.Text):
                if widget.tag_ranges("sel"):
                    text_to_cut = widget.get("sel.first", "sel.last")
                    self.root.clipboard_clear()
                    self.root.clipboard_append(text_to_cut)
                    widget.delete("sel.first", "sel.last")
            else:
                if widget.selection_present():
                    text_to_cut = widget.selection_get()
                    self.root.clipboard_clear()
                    self.root.clipboard_append(text_to_cut)
                    widget.delete(tk.SEL_FIRST, tk.SEL_LAST)
        except Exception:
            pass
        return "break"

    def _paste_text(self, widget) -> str:
        self._dismiss_context_menu(force=True)
        if not self._is_text_input_widget(widget) or self._is_readonly_widget(widget):
            return ""
        try:
            clip_text = self.root.clipboard_get()
        except Exception:
            return "break"
        if not clip_text:
            return "break"
        try:
            widget.focus_set()
            if isinstance(widget, tk.Text):
                if widget.tag_ranges("sel"):
                    widget.delete("sel.first", "sel.last")
                widget.insert("insert", clip_text)
                widget.see("insert")
            else:
                if widget.selection_present():
                    widget.delete(tk.SEL_FIRST, tk.SEL_LAST)
                widget.insert(tk.INSERT, clip_text)
        except Exception:
            pass
        return "break"

    def _delete_text(self, widget) -> str:
        self._dismiss_context_menu(force=True)
        if not self._is_text_input_widget(widget) or self._is_readonly_widget(widget):
            return ""
        try:
            widget.focus_set()
            if isinstance(widget, tk.Text):
                if widget.tag_ranges("sel"):
                    widget.delete("sel.first", "sel.last")
                else:
                    widget.delete("insert")
            else:
                if widget.selection_present():
                    widget.delete(tk.SEL_FIRST, tk.SEL_LAST)
                else:
                    idx = widget.index(tk.INSERT)
                    widget.delete(idx)
        except Exception:
            pass
        return "break"

    def _show_text_context_menu(self, event) -> str:
        widget = event.widget
        if not self._is_text_input_widget(widget):
            return ""

        self._dismiss_context_menu(force=True)

        parent_win = widget.winfo_toplevel()
        popup = tk.Toplevel(parent_win)
        popup.overrideredirect(True)
        popup.configure(bg=THEME["border"])
        try:
            popup.transient(parent_win)
        except Exception:
            pass

        inner = tk.Frame(popup, bg=THEME["bg_elevated"], padx=2, pady=2)
        inner.pack(fill=tk.BOTH, expand=True)

        readonly = self._is_readonly_widget(widget)
        has_sel = self._has_selection(widget)
        has_clip = self._has_clipboard_text()

        items = [
            (
                "Cut           Ctrl+X",
                bool(has_sel and not readonly),
                lambda w=widget: self._cut_text(w),
            ),
            (
                "Copy          Ctrl+C",
                bool(has_sel or isinstance(widget, (tk.Entry, ttk.Entry, tk.Spinbox))),
                lambda w=widget: self._copy_text(w),
            ),
            (
                "Paste         Ctrl+V",
                bool(has_clip and not readonly),
                lambda w=widget: self._paste_text(w),
            ),
            (
                "Delete        Del",
                bool(not readonly),
                lambda w=widget: self._delete_text(w),
            ),
            None,
            (
                "Select All    Ctrl+A",
                True,
                lambda w=widget: self._select_all_text(w),
            ),
        ]

        for item in items:
            if item is None:
                tk.Frame(inner, bg=THEME["border"], height=1).pack(fill=tk.X, padx=4, pady=2)
                continue
            label_text, enabled, action_fn = item
            btn = tk.Button(
                inner,
                text=label_text,
                anchor=tk.W,
                takefocus=False,
                relief=tk.FLAT,
                bd=0,
                padx=12,
                pady=4,
                font=("Segoe UI", 9),
                bg=THEME["bg_elevated"],
                fg=THEME["fg_primary"] if enabled else THEME["fg_muted"],
                activebackground=THEME["bg_select"] if enabled else THEME["bg_elevated"],
                activeforeground="#ffffff" if enabled else THEME["fg_muted"],
                disabledforeground=THEME["fg_muted"],
                state=tk.NORMAL if enabled else tk.DISABLED,
                command=action_fn,
            )
            btn.pack(fill=tk.X)
            if enabled:
                btn.bind("<Enter>", lambda _e, b=btn: b.configure(bg=THEME["bg_select"], fg="#ffffff"))
                btn.bind("<Leave>", lambda _e, b=btn: b.configure(bg=THEME["bg_elevated"], fg=THEME["fg_primary"]))

        popup.update_idletasks()
        menu_w = max(165, popup.winfo_reqwidth())
        menu_h = popup.winfo_reqheight()
        screen_w = popup.winfo_screenwidth()
        screen_h = popup.winfo_screenheight()
        x_pos = min(max(0, int(event.x_root)), max(0, screen_w - menu_w - 4))
        y_pos = min(max(0, int(event.y_root)), max(0, screen_h - menu_h - 4))
        popup.geometry(f"{menu_w}x{menu_h}+{x_pos}+{y_pos}")
        popup.lift()

        self.context_menu = popup
        self.context_menu_open = True
        self.context_menu_opened_at_ms = self._now_ms()
        try:
            widget.focus_set()
        except Exception:
            pass
        return "break"

    def _setup_text_editing_support(self) -> None:
        for cls_name in ("TEntry", "Entry", "Text", "TSpinbox", "Spinbox"):
            self.root.bind_class(cls_name, "<Control-a>", lambda e: self._select_all_text(e.widget))
            self.root.bind_class(cls_name, "<Control-A>", lambda e: self._select_all_text(e.widget))
            self.root.bind_class(cls_name, "<Control-c>", lambda e: self._copy_text(e.widget))
            self.root.bind_class(cls_name, "<Control-C>", lambda e: self._copy_text(e.widget))
            self.root.bind_class(cls_name, "<Control-x>", lambda e: self._cut_text(e.widget))
            self.root.bind_class(cls_name, "<Control-X>", lambda e: self._cut_text(e.widget))
            self.root.bind_class(cls_name, "<Control-v>", lambda e: self._paste_text(e.widget))
            self.root.bind_class(cls_name, "<Control-V>", lambda e: self._paste_text(e.widget))
            self.root.bind_class(cls_name, "<<SelectAll>>", lambda e: self._select_all_text(e.widget))
            self.root.bind_class(cls_name, "<<Copy>>", lambda e: self._copy_text(e.widget))
            self.root.bind_class(cls_name, "<<Cut>>", lambda e: self._cut_text(e.widget))
            self.root.bind_class(cls_name, "<<Paste>>", lambda e: self._paste_text(e.widget))
            self.root.bind_class(cls_name, "<Button-3>", self._show_text_context_menu)
            self.root.bind_class(cls_name, "<ButtonRelease-3>", lambda _e: "break" if self.context_menu_open else None)

        self.root.bind_all("<Button-1>", self._on_outside_click_dismiss_menu, add="+")
        self.root.bind_all("<Escape>", lambda e: self._dismiss_context_menu(e, force=True), add="+")

    def _ensure_favorites_dir(self) -> Path:
        raw = str(self.cfg.get("favorites_dir", "") or "").strip()
        fav_dir = Path(raw).expanduser() if raw else DEFAULT_FAV_DIR
        try:
            fav_dir.mkdir(parents=True, exist_ok=True)
            resolved = fav_dir.resolve()
        except Exception:
            DEFAULT_FAV_DIR.mkdir(parents=True, exist_ok=True)
            resolved = DEFAULT_FAV_DIR.resolve()
        self.cfg["favorites_dir"] = str(resolved)
        save_config(self.cfg)
        return resolved

    def _get_favorite_exes(self) -> list[Path]:
        valid: list[Path] = []
        cleaned_strs: list[str] = []
        seen: set[str] = set()
        for raw in self.cfg.get("favorite_exes", []):
            if not raw:
                continue
            p = Path(raw)
            key = _norm_path_str(p)
            if key in seen:
                continue
            if p.is_file() and _is_favorite_candidate(p):
                seen.add(key)
                valid.append(p)
                cleaned_strs.append(key)
        if cleaned_strs != self.cfg.get("favorite_exes", []):
            self.cfg["favorite_exes"] = cleaned_strs
            save_config(self.cfg)
        return valid

    def _get_profile(self, path: Path) -> dict:
        key = _norm_path_str(path)
        raw_map = self.cfg.get("launch_profiles", {})
        prof = dict(DEFAULT_PROFILE)
        if isinstance(raw_map.get(key), dict):
            prof.update(raw_map[key])
        return prof

    def _save_profile(self, path: Path, prof: dict) -> None:
        key = _norm_path_str(path)
        clean = {
            "mangohud": bool(prof.get("mangohud", False)),
            "mako_frame_gen": bool(prof.get("mako_frame_gen", False)),
            "wine_prefix": str(prof.get("wine_prefix", "") or "").strip(),
            "runner_override": str(prof.get("runner_override", "") or "").strip(),
            "wrapper": str(prof.get("wrapper", "") or "").strip(),
            "env_vars": str(prof.get("env_vars", "") or "").strip(),
            "launch_args": str(prof.get("launch_args", "") or "").strip(),
        }
        profiles = self.cfg.setdefault("launch_profiles", {})
        is_default = (
            not clean["mangohud"]
            and not clean["mako_frame_gen"]
            and not clean["wine_prefix"]
            and not clean["runner_override"]
            and not clean["wrapper"]
            and not clean["env_vars"]
            and not clean["launch_args"]
        )
        if is_default:
            profiles.pop(key, None)
        else:
            profiles[key] = clean
        save_config(self.cfg)

    def _has_custom_profile(self, path: Path) -> bool:
        key = _norm_path_str(path)
        prof = self.cfg.get("launch_profiles", {}).get(key)
        if not isinstance(prof, dict):
            return False
        return any(
            [
                bool(prof.get("mangohud", False)),
                bool(prof.get("mako_frame_gen", False)),
                bool(str(prof.get("wine_prefix", "") or "").strip()),
                bool(str(prof.get("runner_override", "") or "").strip()),
                bool(str(prof.get("wrapper", "") or "").strip()),
                bool(str(prof.get("env_vars", "") or "").strip()),
                bool(str(prof.get("launch_args", "") or "").strip()),
            ]
        )

    def _record_launch(self, path: Path) -> None:
        key = _norm_path_str(path)
        logs = self.cfg.setdefault("launch_log", {})
        entry = logs.get(key) if isinstance(logs.get(key), dict) else {}
        count = int(entry.get("launches", 0) or 0) + 1
        logs[key] = {
            "last_played": datetime.datetime.now().timestamp(),
            "launches": count,
        }
        save_config(self.cfg)

    def _get_last_played_text(self, path: Path) -> str:
        key = _norm_path_str(path)
        entry = self.cfg.get("launch_log", {}).get(key)
        if not isinstance(entry, dict) or not entry.get("last_played"):
            return "Last played: Never"
        stamp = _format_timestamp(float(entry["last_played"]))
        runs = int(entry.get("launches", 1) or 1)
        return f"Last played: {stamp} ({runs}x)"

    def _cleanup_finished_processes(self) -> list[str]:
        finished_keys: list[str] = []
        for key, proc in list(self.running_procs.items()):
            if proc.poll() is not None:
                finished_keys.append(key)
                del self.running_procs[key]
        return finished_keys

    def _is_running(self, path: Path) -> bool:
        self._cleanup_finished_processes()
        return _norm_path_str(path) in self.running_procs

    def _poll_processes(self) -> None:
        finished = self._cleanup_finished_processes()
        if finished:
            self._load_directory(self.current_dir, select_path=self._selected_path())
        self.root.after(1000, self._poll_processes)

    def _selected_path(self) -> Path | None:
        entry = self._selected_entry()
        return entry[1] if entry else None

    def _init_pygame_controllers(self) -> None:
        os.environ.setdefault("SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS", "1")
        os.environ.setdefault("SDL_JOYSTICK_HIDAPI", "1")
        pygame.init()
        pygame.joystick.init()
        self.joysticks: list = []
        self._refresh_joysticks()

    def _refresh_joysticks(self) -> None:
        self.joysticks = []
        count = pygame.joystick.get_count()
        for idx in range(count):
            js = pygame.joystick.Joystick(idx)
            if not js.get_init():
                js.init()
            self.joysticks.append(js)

    def _active_controller_label(self) -> str:
        focus_tag = "" if self.window_focused else " [Unfocused - Pad Paused]"
        running_count = len(self.running_procs)
        run_tag = f"  •  Running: {running_count}" if running_count else ""
        if not self.joysticks:
            return f"No controller detected (XInput / DInput / DualSense / DS4 / Steam / Switch){focus_tag}{run_tag}"
        names = [js.get_name() for js in self.joysticks]
        return f"Pad ({len(self.joysticks)}): " + " | ".join(names[:2]) + focus_tag + run_tag

    def _is_app_focused(self) -> bool:
        """Return True when the root window or any open dialog of this app is active."""
        try:
            if self.active_modal is not None and self.active_modal.winfo_exists():
                self.window_focused = True
                return True
            if self.notice_win is not None and self.notice_win.winfo_exists():
                self.window_focused = True
                return True
            focused_widget = self.root.focus_displayof()
            if focused_widget is None:
                self.window_focused = False
                return False
            self.window_focused = bool(focused_widget.winfo_toplevel() == self.root)
            return self.window_focused
        except Exception:
            return bool(self.window_focused)

    def _on_focus_in(self, _event=None) -> None:
        self.window_focused = True
        self.last_nav_dir = 0
        self.ignore_buttons_until_ms = pygame.time.get_ticks() + 120
        if hasattr(self, "ctrl_var"):
            self.ctrl_var.set(self._active_controller_label())

    def _on_focus_out(self, _event=None) -> None:
        if not self.context_menu_open:
            self._dismiss_context_menu()
        self.root.after(40, self._sync_focus_state)

    def _sync_focus_state(self) -> None:
        if not self._is_app_focused():
            self.last_nav_dir = 0
            pygame.event.clear(pygame.JOYBUTTONDOWN)
        if hasattr(self, "ctrl_var"):
            self.ctrl_var.set(self._active_controller_label())

    def _register_modal_focusables(self, win, focusables: list, initial_idx: int = 0) -> None:
        self._dismiss_context_menu(force=True)
        self.active_modal = win
        self.modal_focusables = [w for w in focusables if w.winfo_exists()]
        self.modal_focus_idx = max(0, min(initial_idx, max(0, len(self.modal_focusables) - 1)))
        self.last_nav_dir = 0
        self.ignore_buttons_until_ms = pygame.time.get_ticks() + 180
        self._apply_modal_focus()

    def _clear_modal_focusables(self, win=None) -> None:
        self._dismiss_context_menu(force=True)
        if win is None or self.active_modal is win:
            self.active_modal = None
            self.modal_focusables = []
            self.modal_focus_idx = 0
            self.last_nav_dir = 0
            self.ignore_buttons_until_ms = pygame.time.get_ticks() + 180

    def _apply_modal_focus(self) -> None:
        if not self.modal_focusables:
            return
        self.modal_focusables = [w for w in self.modal_focusables if w.winfo_exists()]
        if not self.modal_focusables:
            return
        self.modal_focus_idx %= len(self.modal_focusables)
        target = self.modal_focusables[self.modal_focus_idx]
        try:
            target.focus_set()
        except Exception:
            pass

    def _move_modal_focus(self, delta: int) -> None:
        if not self.modal_focusables:
            return
        self.modal_focus_idx = (self.modal_focus_idx + delta) % len(self.modal_focusables)
        self._apply_modal_focus()

    def _activate_modal_focused(self) -> None:
        if not self.modal_focusables:
            return
        self.modal_focusables = [w for w in self.modal_focusables if w.winfo_exists()]
        if not self.modal_focusables:
            return
        widget = self.modal_focusables[self.modal_focus_idx]
        try:
            if isinstance(widget, (ttk.Checkbutton, ttk.Button, tk.Button, tk.Checkbutton)):
                widget.invoke()
            elif isinstance(widget, (ttk.Entry, tk.Entry)):
                self._move_modal_focus(1)
        except Exception:
            pass

    def _close_active_modal(self) -> None:
        self._dismiss_context_menu(force=True)
        if self.notice_win is not None and self.notice_win.winfo_exists():
            self.close_notice()
            return
        if self.active_modal is not None and self.active_modal.winfo_exists():
            win = self.active_modal
            self._clear_modal_focusables(win)
            try:
                win.destroy()
            except Exception:
                pass

    def _setup_styles(self) -> None:
        self.root.configure(bg=THEME["bg_app"])
        style = ttk.Style(self.root)
        style.theme_use("clam")

        style.configure("App.TFrame", background=THEME["bg_app"])
        style.configure("Card.TFrame", background=THEME["bg_surface"])
        style.configure(
            "Muted.TLabel",
            background=THEME["bg_app"],
            foreground=THEME["fg_muted"],
            font=("Segoe UI", 8),
        )
        style.configure(
            "Title.TLabel",
            background=THEME["bg_surface"],
            foreground=THEME["fg_primary"],
            font=("Segoe UI", 11, "bold"),
        )
        style.configure(
            "Status.TLabel",
            background=THEME["bg_elevated"],
            foreground=THEME["fg_primary"],
            font=("Segoe UI", 9),
            padding=(10, 6),
        )
        style.configure(
            "App.TEntry",
            fieldbackground=THEME["bg_input"],
            foreground=THEME["fg_primary"],
            insertcolor=THEME["accent"],
            bordercolor=THEME["border"],
            lightcolor=THEME["border"],
            darkcolor=THEME["border"],
            padding=(8, 6),
        )
        style.map(
            "App.TEntry",
            bordercolor=[("focus", THEME["accent"])],
            lightcolor=[("focus", THEME["accent"])],
        )
        style.configure(
            "App.TButton",
            background=THEME["bg_elevated"],
            foreground=THEME["fg_primary"],
            bordercolor=THEME["border"],
            lightcolor=THEME["border"],
            darkcolor=THEME["border"],
            font=("Segoe UI", 9),
            padding=(10, 5),
        )
        style.map(
            "App.TButton",
            background=[("active", THEME["bg_select"]), ("pressed", THEME["accent"]), ("focus", THEME["bg_select"])],
            foreground=[("active", "#ffffff"), ("pressed", "#ffffff"), ("focus", "#ffffff")],
            bordercolor=[("focus", THEME["accent"])],
        )
        style.configure(
            "Accent.TButton",
            background="#224b73",
            foreground="#ffffff",
            bordercolor=THEME["accent"],
            font=("Segoe UI", 9, "bold"),
            padding=(10, 5),
        )
        style.map(
            "Accent.TButton",
            background=[("active", THEME["bg_select"]), ("pressed", THEME["accent"]), ("focus", THEME["bg_select"])],
            foreground=[("active", "#ffffff"), ("pressed", "#ffffff"), ("focus", "#ffffff")],
            bordercolor=[("focus", "#8ac5ff")],
        )
        style.configure(
            "Danger.TButton",
            background=THEME["danger_bg"],
            foreground="#ffd6dd",
            bordercolor=THEME["danger"],
            font=("Segoe UI", 9, "bold"),
            padding=(10, 5),
        )
        style.map(
            "Danger.TButton",
            background=[("active", "#7c2836"), ("pressed", THEME["danger"]), ("focus", "#7c2836")],
            foreground=[("active", "#ffffff"), ("pressed", "#ffffff"), ("focus", "#ffffff")],
        )
        style.configure(
            "App.TCheckbutton",
            background=THEME["bg_surface"],
            foreground=THEME["fg_primary"],
            font=("Segoe UI", 9),
        )
        style.map(
            "App.TCheckbutton",
            background=[("active", THEME["bg_surface"]), ("focus", "#28344d")],
            foreground=[("focus", "#ffffff")],
        )
        style.configure(
            "Vertical.TScrollbar",
            background=THEME["bg_elevated"],
            troughcolor=THEME["bg_input"],
            bordercolor=THEME["bg_app"],
            arrowcolor=THEME["fg_muted"],
        )

    def _build_ui(self) -> None:
        self.root.title("padrun — gamepad app and game launcher")
        self.root.geometry("1120x640")
        self.root.minsize(820, 460)

        top_bar = ttk.Frame(self.root, style="App.TFrame", padding=(12, 10, 12, 6))
        top_bar.pack(fill=tk.X)

        self.path_var = tk.StringVar()
        path_entry = ttk.Entry(top_bar, textvariable=self.path_var, style="App.TEntry", font=("Consolas", 10))
        path_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 10))
        path_entry.bind("<Return>", self._on_path_enter)

        ttk.Button(top_bar, text="Home/Fav (Y)", style="App.TButton", command=self.cycle_home_and_favorites).pack(
            side=tk.LEFT, padx=3
        )
        ttk.Button(top_bar, text="Fav/Unfav (Select)", style="App.TButton", command=self.toggle_selected_favorite_exe).pack(
            side=tk.LEFT, padx=3
        )
        ttk.Button(top_bar, text="Game Profile", style="App.TButton", command=self.open_game_profile_dialog).pack(
            side=tk.LEFT, padx=3
        )
        ttk.Button(top_bar, text="Force Stop", style="Danger.TButton", command=self.force_stop_selected).pack(
            side=tk.LEFT, padx=3
        )
        ttk.Button(top_bar, text="Wine & Pad (Start)", style="Accent.TButton", command=self.open_settings_dialog).pack(
            side=tk.LEFT, padx=(3, 0)
        )

        info_bar = ttk.Frame(self.root, style="App.TFrame", padding=(12, 0, 12, 8))
        info_bar.pack(fill=tk.X)

        self.ctrl_var = tk.StringVar(value=self._active_controller_label())
        ttk.Label(info_bar, textvariable=self.ctrl_var, style="Muted.TLabel").pack(side=tk.LEFT)

        self.wine_var = tk.StringVar(value=self._wine_summary_text())
        ttk.Label(info_bar, textvariable=self.wine_var, style="Muted.TLabel").pack(side=tk.RIGHT)

        list_outer = tk.Frame(self.root, bg=THEME["border"], highlightthickness=0, bd=1)
        list_outer.pack(fill=tk.BOTH, expand=True, padx=12)

        list_frame = tk.Frame(list_outer, bg=THEME["bg_surface"])
        list_frame.pack(fill=tk.BOTH, expand=True)

        self.listbox = tk.Listbox(
            list_frame,
            font=("Consolas", 11),
            activestyle="none",
            selectmode=tk.SINGLE,
            exportselection=False,
            bg=THEME["bg_surface"],
            fg=THEME["fg_primary"],
            selectbackground=THEME["bg_select"],
            selectforeground="#ffffff",
            highlightthickness=2,
            highlightcolor=THEME["accent"],
            highlightbackground=THEME["bg_surface"],
            relief=tk.FLAT,
            bd=0,
        )
        self.listbox.bind("<<ListboxSelect>>", lambda _e: self._update_selection_details())
        scrollbar = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self.listbox.yview)
        self.listbox.configure(yscrollcommand=scrollbar.set)

        self.listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(4, 0), pady=4)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y, padx=(0, 2), pady=4)

        legend_bar = ttk.Frame(self.root, style="App.TFrame", padding=(12, 6, 12, 6))
        legend_bar.pack(fill=tk.X)
        legend_text = (
            "D-Pad / L-Stick: Move (List & Menus)   •   A / Enter: Open Dir / Launch / Activate   •   "
            "B / Backspace: Up / Close Menu   •   Ctrl+A/C/X/V & Right-Click: Text Edit   •   Select: Fav/Unfav   •   Y: Home/Fav   •   Start: Settings"
        )
        ttk.Label(legend_bar, text=legend_text, style="Muted.TLabel").pack(side=tk.LEFT)

        status_wrap = tk.Frame(self.root, bg=THEME["border"], height=1)
        status_wrap.pack(side=tk.BOTTOM, fill=tk.X)

        self.status_var = tk.StringVar(value=f"Favorites: {self.favorites_dir}")
        status_bar = ttk.Label(
            self.root,
            textvariable=self.status_var,
            style="Status.TLabel",
            anchor=tk.W,
        )
        status_bar.pack(side=tk.BOTTOM, fill=tk.X)

    def _wine_summary_text(self) -> str:
        default_w = self.cfg.get("wine_binary", "wine") or "wine"
        custom_w = self.cfg.get("custom_wine_binary", "").strip()
        default_wrap = str(self.cfg.get("default_wrapper", "") or "").strip()
        fav_count = len(self.cfg.get("favorite_exes", []))
        prof_count = len(self.cfg.get("launch_profiles", {}))
        active_mode = f"Active: {Path(custom_w).name} (Custom)" if custom_w else f"Active: {default_w} (Default)"
        wrap_part = f"  |  Wrap: {Path(default_wrap.split()[0]).name}" if default_wrap else ""
        return f"{active_mode}{wrap_part}  |  Favs: {fav_count}  |  Profiles: {prof_count}"

    def _update_selection_details(self) -> None:
        entry = self._selected_entry()
        if not entry:
            return
        _, path, is_dir = entry
        if is_dir:
            return
        if _is_favorite_candidate(path):
            running_str = " [RUNNING]" if self._is_running(path) else ""
            prof_str = " [Profile]" if self._has_custom_profile(path) else ""
            self._set_status(f"{path.name}{running_str}{prof_str}  •  {self._get_last_played_text(path)}")

    def _bind_events(self) -> None:
        self.listbox.bind("<Double-Button-1>", lambda _e: self.activate_selected())
        self.listbox.bind("<Return>", lambda _e: self.activate_selected())
        self.listbox.bind("<BackSpace>", lambda _e: self.go_parent())
        self.root.bind("<FocusIn>", self._on_focus_in)
        self.root.bind("<FocusOut>", self._on_focus_out)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def _set_status(self, msg: str) -> None:
        self.status_var.set(msg)

    def _show_notice(self, title: str, message: str) -> None:
        """Display a modal popup dismissible via gamepad Confirm/Back or keyboard."""
        self._dismiss_context_menu(force=True)
        self.close_notice()
        win = tk.Toplevel(self.root)
        win.title(title)
        win.geometry("520x210")
        win.resizable(False, False)
        win.configure(bg=THEME["bg_surface"])
        win.transient(self.root)

        frame = ttk.Frame(win, style="Card.TFrame", padding=18)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frame, text=title, style="Title.TLabel").pack(anchor=tk.W, pady=(0, 8))

        tk.Label(
            frame,
            text=message,
            bg=THEME["bg_surface"],
            fg=THEME["fg_primary"],
            font=("Segoe UI", 9),
            wraplength=475,
            justify=tk.LEFT,
        ).pack(anchor=tk.W, fill=tk.BOTH, expand=True)

        btn_row = ttk.Frame(frame, style="Card.TFrame")
        btn_row.pack(fill=tk.X, pady=(12, 0))
        tk.Label(
            btn_row,
            text="Press A / B or Enter to dismiss",
            bg=THEME["bg_surface"],
            fg=THEME["fg_muted"],
            font=("Segoe UI", 8),
        ).pack(side=tk.LEFT)
        ok_btn = ttk.Button(btn_row, text="OK (A)", style="Accent.TButton", command=self.close_notice)
        ok_btn.pack(side=tk.RIGHT)

        def _on_destroy(_ev=None):
            if self.notice_win is win:
                self.notice_win = None
            self._clear_modal_focusables(win)

        win.bind("<Destroy>", _on_destroy)
        win.bind("<Return>", lambda _e: self.close_notice())
        win.bind("<space>", lambda _e: self.close_notice())
        win.bind("<Escape>", lambda _e: self.close_notice())
        win.protocol("WM_DELETE_WINDOW", self.close_notice)

        self.notice_win = win
        self._register_modal_focusables(win, [ok_btn], initial_idx=0)

    def close_notice(self) -> None:
        self._dismiss_context_menu(force=True)
        if self.notice_win is not None:
            win = self.notice_win
            self.notice_win = None
            self._clear_modal_focusables(win)
            try:
                if win.winfo_exists():
                    win.destroy()
            except Exception:
                pass

    def _on_path_enter(self, _event=None) -> None:
        target = Path(self.path_var.get().strip()).expanduser()
        if target.is_dir():
            self._load_directory(target)
        elif target.is_file():
            self._activate_file(target)
        else:
            self._set_status(f"Path not found: {target}")

    def _format_entry_label(self, path: Path, is_dir: bool, fav_set: set[str], in_fav_page: bool) -> str:
        running = (not is_dir) and self._is_running(path)
        has_prof = (not is_dir) and self._has_custom_profile(path)
        run_prefix = "▶[RUN] " if running else ""
        prof_suffix = "  [PROFILE]" if has_prof else ""

        if is_dir:
            return f"📁 [DIR]       {path.name}/"

        if in_fav_page:
            return f"{run_prefix}★ [FAV]       {path.name}   ({path.parent}){prof_suffix}"

        is_fav = _norm_path_str(path) in fav_set
        if _is_wine_launchable(path):
            tag = "★ [FAV WINE] " if is_fav else "⚙ [WINE]     "
        elif _is_linux_launchable(path):
            tag = "★ [FAV LINUX]" if is_fav else "🐧 [LINUX]    "
        else:
            tag = "⛔ [BLOCKED]  "
        return f"{run_prefix}{tag}{path.name}{prof_suffix}"

    def _load_directory(
        self,
        directory: Path,
        select_name: str | None = None,
        select_path: Path | None = None,
    ) -> None:
        self._cleanup_finished_processes()
        try:
            resolved = directory.resolve()
        except Exception:
            resolved = directory

        if not resolved.exists() or not resolved.is_dir():
            self._set_status(f"Cannot open directory: {resolved}")
            return

        show_hidden = bool(self.cfg.get("show_hidden", False))
        dirs: list[tuple[str, Path, bool]] = []
        files: list[tuple[str, Path, bool]] = []
        fav_entries: list[tuple[str, Path, bool]] = []

        try:
            items = sorted(resolved.iterdir(), key=lambda p: p.name.lower())
        except PermissionError:
            self._set_status(f"Permission denied: {resolved}")
            return
        except OSError as exc:
            self._set_status(f"Error reading directory: {exc}")
            return

        fav_exe_paths = self._get_favorite_exes()
        fav_set = {_norm_path_str(p) for p in fav_exe_paths}
        in_favorites_page = _norm_path_str(resolved) == _norm_path_str(self.favorites_dir)

        if in_favorites_page:
            for fav_p in fav_exe_paths:
                label = self._format_entry_label(fav_p, False, fav_set, True)
                fav_entries.append((label, fav_p, False))

        for item in items:
            if not show_hidden and item.name.startswith("."):
                continue
            if item.is_dir():
                dirs.append((self._format_entry_label(item, True, fav_set, in_favorites_page), item, True))
            else:
                files.append((self._format_entry_label(item, False, fav_set, in_favorites_page), item, False))

        self.entries = []
        if resolved.parent != resolved:
            self.entries.append(("↩ [DIR]       ../ (Parent Directory)", resolved.parent, True))
        self.entries.extend(fav_entries)
        self.entries.extend(dirs)
        self.entries.extend(files)

        self.current_dir = resolved
        self.path_var.set("Favorites" if in_favorites_page else str(self.current_dir))

        self.listbox.delete(0, tk.END)
        for idx, (label, _, is_dir) in enumerate(self.entries):
            self.listbox.insert(tk.END, label)
            if "[RUN]" in label:
                self.listbox.itemconfig(idx, fg=THEME["success"])
            elif "★" in label:
                self.listbox.itemconfig(idx, fg=THEME["warning"])
            elif "🐧" in label:
                self.listbox.itemconfig(idx, fg="#7be0a8")
            elif "⛔" in label:
                self.listbox.itemconfig(idx, fg="#6d7891")
            elif is_dir:
                self.listbox.itemconfig(idx, fg="#8ec5ff")

        target_idx = 0
        select_key = _norm_path_str(select_path) if select_path else None
        if select_key:
            for i, (_, p, _) in enumerate(self.entries):
                if _norm_path_str(p) == select_key:
                    target_idx = i
                    break
        elif select_name:
            for i, (_, p, _) in enumerate(self.entries):
                if p.name == select_name:
                    target_idx = i
                    break

        if self.entries:
            self._select_index(target_idx)

        if in_favorites_page:
            self._set_status(
                f"Favorites ({len(fav_exe_paths)} saved launches, {len(dirs) + len(files)} folder items) → {self.favorites_dir}"
            )
        else:
            self._set_status(f"{len(self.entries)} items in {self.current_dir}")

        self.ctrl_var.set(self._active_controller_label())

    def _select_index(self, idx: int) -> None:
        if not self.entries:
            return
        idx = max(0, min(idx, len(self.entries) - 1))
        self.listbox.selection_clear(0, tk.END)
        self.listbox.selection_set(idx)
        self.listbox.activate(idx)
        self.listbox.see(idx)
        self._update_selection_details()

    def _current_index(self) -> int:
        sel = self.listbox.curselection()
        if sel:
            return int(sel[0])
        return 0

    def _selected_entry(self) -> tuple[str, Path, bool] | None:
        if not self.entries:
            return None
        return self.entries[self._current_index()]

    def move_selection(self, delta: int) -> None:
        self._dismiss_context_menu(force=True)
        if self.active_modal is not None and self.active_modal.winfo_exists():
            self._move_modal_focus(delta)
            return
        if not self.entries:
            return
        self._select_index(self._current_index() + delta)

    def page_selection(self, delta_pages: int) -> None:
        self._dismiss_context_menu(force=True)
        if self.active_modal is not None and self.active_modal.winfo_exists():
            self._move_modal_focus(delta_pages * 3)
            return
        if not self.entries:
            return
        visible = max(1, self.listbox.winfo_height() // 22)
        self._select_index(self._current_index() + delta_pages * visible)

    def go_parent(self) -> None:
        self._dismiss_context_menu(force=True)
        if self.active_modal is not None and self.active_modal.winfo_exists():
            self._close_active_modal()
            return
        parent = self.current_dir.parent
        if parent != self.current_dir:
            old_name = self.current_dir.name
            self._load_directory(parent, select_name=old_name)

    def toggle_selected_favorite_exe(self) -> None:
        self._dismiss_context_menu(force=True)
        entry = self._selected_entry()
        if not entry:
            return
        _, path, is_dir = entry
        if is_dir or not _is_favorite_candidate(path):
            msg = "Select a Wine target (.exe/.bat/.msi/.msu/.com) or Linux binary/AppImage to favorite or unfavorite."
            self._set_status(msg)
            self._show_notice("Favorites", msg)
            return

        target_key = _norm_path_str(path)
        fav_list: list[str] = [_norm_path_str(p) for p in self.cfg.get("favorite_exes", []) if p]
        deduped: list[str] = []
        for item in fav_list:
            if item not in deduped:
                deduped.append(item)

        if target_key in deduped:
            deduped.remove(target_key)
            action_msg = f"Removed from favorites: {path.name}"
        else:
            deduped.append(target_key)
            action_msg = f"Added to favorites: {path.name}"

        self.cfg["favorite_exes"] = deduped
        save_config(self.cfg)
        self.wine_var.set(self._wine_summary_text())

        prev_idx = self._current_index()
        self._load_directory(self.current_dir, select_path=path)
        if _norm_path_str(self.current_dir) == _norm_path_str(self.favorites_dir) and target_key not in deduped:
            self._select_index(prev_idx)
        self._set_status(action_msg)

    def cycle_home_and_favorites(self) -> None:
        """Cycle between Favorites page and Home directory."""
        self._dismiss_context_menu(force=True)
        targets: list[tuple[str, Path]] = []

        fav_dir = self._ensure_favorites_dir()
        if fav_dir.is_dir():
            targets.append(("Favorites", fav_dir))

        home = Path.home()
        if home.is_dir() and _norm_path_str(home) != _norm_path_str(fav_dir):
            targets.append((f"Home ({home})", home))

        if not targets:
            self._set_status("No Home or Favorites targets available.")
            return

        self.cycle_idx = (self.cycle_idx + 1) % len(targets)
        label, target_dir = targets[self.cycle_idx]
        self._load_directory(target_dir)
        self._set_status(f"Switched to [{self.cycle_idx + 1}/{len(targets)}] {label}")

    def _block_unsupported_file(self, file_path: Path) -> None:
        suffix = file_path.suffix.lower() or "(no extension)"
        msg = (
            f"Blocked '{file_path.name}' ({suffix}): only Wine targets (.exe/.bat/.msi/.msu/.com) "
            "and Linux binaries/AppImages can be launched."
        )
        self._set_status(msg)
        self._show_notice("Unsupported File Blocked", msg)

    def _build_launch_env(self, profile: dict) -> dict[str, str]:
        env = os.environ.copy()
        prefix = str(profile.get("wine_prefix", "") or "").strip()
        if prefix:
            env["WINEPREFIX"] = str(Path(prefix).expanduser())

        if bool(profile.get("mangohud", False)):
            env["MANGOHUD"] = "1"
            existing_ld = env.get("LD_PRELOAD", "")
            for lib_candidate in (
                "/usr/lib/x86_64-linux-gnu/libMangoHud.so",
                "/usr/lib64/libMangoHud.so",
                "/usr/lib/libMangoHud.so",
            ):
                if Path(lib_candidate).exists() and lib_candidate not in existing_ld:
                    env["LD_PRELOAD"] = f"{lib_candidate}:{existing_ld}".strip(":")
                    break

        raw_env = str(profile.get("env_vars", "") or "").strip()
        if raw_env:
            for token in raw_env.split():
                if "=" in token:
                    k, v = token.split("=", 1)
                    k = k.strip()
                    if k:
                        env[k] = v.strip()
        return env

    def _resolve_wrapper_cmd(self, profile: dict) -> tuple[list[str] | None, str]:
        """Resolve per-profile wrapper or global default wrapper (e.g., lsfg-vk)."""
        prof_wrap = str(profile.get("wrapper", "") or "").strip()
        global_wrap = str(self.cfg.get("default_wrapper", "") or "").strip()
        raw_wrap = prof_wrap or global_wrap
        if not raw_wrap:
            return [], ""

        try:
            parts = shlex.split(raw_wrap)
        except ValueError as exc:
            msg = f"Invalid wrapper syntax '{raw_wrap}': {exc}"
            self._set_status(msg)
            self._show_notice("Invalid Wrapper", msg)
            return None, ""

        if not parts:
            return [], ""

        exe_token = str(Path(parts[0]).expanduser())
        resolved_exe: str | None = None
        p = Path(exe_token)
        if p.is_file() and os.access(p, os.X_OK):
            resolved_exe = str(p)
        else:
            resolved_exe = shutil.which(exe_token)

        if not resolved_exe:
            msg = (
                f"Wrapper '{raw_wrap}' could not be found.\n\n"
                "Check that the wrapper binary/script (such as lsfg-vk) is installed or set its full path."
            )
            self._set_status(f"Wrapper not found: {raw_wrap}")
            self._show_notice("Wrapper Not Found", msg)
            return None, ""

        wrapper_args = [str(Path(arg).expanduser()) if arg.startswith("~") else arg for arg in parts[1:]]
        label = Path(resolved_exe).name
        return [resolved_exe, *wrapper_args], label

    def _resolve_wine_for_confirm(self, profile: dict) -> tuple[str | None, str]:
        """Resolve runner override, custom Wine binary, or default Wine binary."""
        override_raw = str(profile.get("runner_override", "") or "").strip()
        if override_raw:
            p = Path(override_raw).expanduser()
            if p.is_file() and os.access(p, os.X_OK):
                return str(p), "Profile Runner"
            found = shutil.which(override_raw)
            if found:
                return found, "Profile Runner"
            msg = f"Profile runner '{override_raw}' could not be found."
            self._set_status(msg)
            self._show_notice("Profile Runner Not Found", msg)
            return None, "Profile Runner"

        custom_raw = str(self.cfg.get("custom_wine_binary", "") or "").strip()
        if custom_raw:
            custom_path = Path(custom_raw).expanduser()
            if custom_path.is_file() and os.access(custom_path, os.X_OK):
                return str(custom_path), "Custom Wine"
            found_custom = shutil.which(custom_raw)
            if found_custom:
                return found_custom, "Custom Wine"
            msg = (
                f"Custom Wine binary '{custom_raw}' is missing or not executable.\n\n"
                "Fix or clear it in 'Wine & Pad (Start)' settings."
            )
            self._set_status(f"Invalid Custom Wine binary: {custom_raw}")
            self._show_notice("Custom Wine Not Found", msg)
            return None, "Custom Wine"

        default_raw = str(self.cfg.get("wine_binary", "wine") or "wine").strip() or "wine"
        default_path = Path(default_raw).expanduser()
        if default_path.is_file() and os.access(default_path, os.X_OK):
            return str(default_path), "Default Wine"
        found_default = shutil.which(default_raw)
        if found_default:
            return found_default, "Default Wine"

        msg = (
            f"Default Wine ('{default_raw}') could not be found.\n\n"
            "Open 'Wine & Pad (Start)' to set a valid Wine binary."
        )
        self._set_status(f"Wine '{default_raw}' not found. Configure it in Wine & Pad settings.")
        self._show_notice("Wine Not Found", msg)
        return None, "Default Wine"

    def _split_extra_args(self, profile: dict) -> list[str]:
        raw_args = str(profile.get("launch_args", "") or "").strip()
        if not raw_args:
            return []
        try:
            return shlex.split(raw_args)
        except ValueError:
            return raw_args.split()

    def _activate_file(self, file_path: Path) -> None:
        if not (_is_wine_launchable(file_path) or _is_linux_launchable(file_path)):
            self._block_unsupported_file(file_path)
            return

        if self._is_running(file_path):
            proc = self.running_procs[_norm_path_str(file_path)]
            msg = (
                f"Process Guard: '{file_path.name}' is already running (PID {proc.pid}).\n\n"
                "Use 'Force Stop' to terminate it before launching again."
            )
            self._set_status(f"Blocked duplicate launch: {file_path.name} is already running (PID {proc.pid})")
            self._show_notice("Process Guard Active", msg)
            return

        profile = self._get_profile(file_path)
        wrapper_cmd, wrapper_label = self._resolve_wrapper_cmd(profile)
        if wrapper_cmd is None:
            return

        mako_launcher = _find_mako_renderer_launcher()
        use_mako_fg = bool(profile.get("mako_frame_gen", False)) and bool(mako_launcher)

        env = self._build_launch_env(profile)
        if use_mako_fg:
            try:
                # Name the MAKO profile after the selected executable.
                mako_profile_name = file_path.stem.strip() or file_path.name
                _ensure_mako_profile(mako_profile_name)
                # Explicitly select this app/game profile for the launch.
                env["MAKO_PROFILE"] = mako_profile_name
            except Exception as exc:
                self._set_status(f"Could not prepare MAKO profile: {exc}")
                self._show_notice(
                    "MAKO Profile Error",
                    f"Could not create or verify the MAKO profile for '{file_path.name}':\n{exc}",
                )
                return
        extra_args = self._split_extra_args(profile)
        use_mangohud = bool(profile.get("mangohud", False))
        mangohud_bin = shutil.which("mangohud") if use_mangohud else None

        if _is_wine_launchable(file_path):
            wine_cmd, mode_label = self._resolve_wine_for_confirm(profile)
            if not wine_cmd:
                return
            if file_path.suffix.lower() in {".msi", ".msu"}:
                cmd = [wine_cmd, "msiexec", "/i", str(file_path), *extra_args]
            else:
                cmd = [wine_cmd, str(file_path), *extra_args]
            if mangohud_bin:
                cmd = [mangohud_bin, *cmd]
            if wrapper_cmd:
                cmd = [*wrapper_cmd, *cmd]
            if use_mako_fg and mako_launcher:
                cmd = [mako_launcher, *cmd]
            tag_parts = [f"{mode_label}: {Path(wine_cmd).name}"]
            if use_mako_fg:
                tag_parts.append("MAKO FG")
            if wrapper_label:
                tag_parts.append(f"wrap:{wrapper_label}")
            if use_mangohud:
                tag_parts.append("MangoHud")
            tag = " + ".join(tag_parts)
        else:
            try:
                if not os.access(file_path, os.X_OK):
                    current_mode = file_path.stat().st_mode
                    file_path.chmod(current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            except Exception as exc:
                self._set_status(f"Could not mark {file_path.name} executable: {exc}")
                self._show_notice("Permission Error", f"Could not mark {file_path.name} executable:\n{exc}")
                return
            cmd = [str(file_path), *extra_args]
            if mangohud_bin:
                cmd = [mangohud_bin, *cmd]
            if wrapper_cmd:
                cmd = [*wrapper_cmd, *cmd]
            if use_mako_fg and mako_launcher:
                cmd = [mako_launcher, *cmd]
            tag_parts = ["Linux"]
            if use_mako_fg:
                tag_parts.append("MAKO FG")
            if wrapper_label:
                tag_parts.append(f"wrap:{wrapper_label}")
            if use_mangohud:
                tag_parts.append("MangoHud")
            tag = " + ".join(tag_parts)

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(file_path.parent),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            key = _norm_path_str(file_path)
            self.running_procs[key] = proc
            self._record_launch(file_path)
            self._load_directory(self.current_dir, select_path=file_path)
            self._set_status(f"Launched [{tag}] → {file_path.name} (PID {proc.pid})")
        except Exception as exc:
            self._set_status(f"Failed to launch {file_path.name}: {exc}")
            self._show_notice("Launch Error", f"Could not run {file_path.name}:\n{exc}")

    def force_stop_selected(self) -> None:
        self._dismiss_context_menu(force=True)
        self._cleanup_finished_processes()
        entry = self._selected_entry()
        target_key: str | None = None
        target_name: str = ""

        if entry and not entry[2]:
            candidate_key = _norm_path_str(entry[1])
            if candidate_key in self.running_procs:
                target_key = candidate_key
                target_name = entry[1].name

        if target_key is None and self.running_procs:
            target_key = next(iter(self.running_procs.keys()))
            target_name = Path(target_key).name

        if target_key is None:
            self._set_status("No tracked running game process to stop.")
            return

        proc = self.running_procs.get(target_key)
        if proc is None or proc.poll() is not None:
            self.running_procs.pop(target_key, None)
            self._load_directory(self.current_dir, select_path=Path(target_key))
            self._set_status(f"{target_name} was already stopped.")
            return

        pid = proc.pid
        try:
            try:
                pgid = os.getpgid(pid)
                os.killpg(pgid, signal.SIGTERM)
            except Exception:
                proc.terminate()
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                try:
                    pgid = os.getpgid(pid)
                    os.killpg(pgid, signal.SIGKILL)
                except Exception:
                    proc.kill()
                proc.wait(timeout=1.5)
        except Exception as exc:
            self._set_status(f"Force stop error for {target_name}: {exc}")
            self._show_notice("Force Stop Error", f"Could not stop {target_name} (PID {pid}):\n{exc}")
            return

        self.running_procs.pop(target_key, None)
        self._load_directory(self.current_dir, select_path=Path(target_key))
        self._set_status(f"Force stopped {target_name} (PID {pid})")

    def activate_selected(self) -> None:
        self._dismiss_context_menu(force=True)
        if self.active_modal is not None and self.active_modal.winfo_exists():
            self._activate_modal_focused()
            return
        entry = self._selected_entry()
        if not entry:
            return
        _, path, is_dir = entry

        if is_dir:
            if path == self.current_dir.parent:
                self.go_parent()
            else:
                self._load_directory(path)
            return

        self._activate_file(path)

    def open_game_profile_dialog(self) -> None:
        self._dismiss_context_menu(force=True)
        entry = self._selected_entry()
        if not entry or entry[2] or not _is_favorite_candidate(entry[1]):
            msg = "Select a Wine target (.exe/.bat/.msi/.msu/.com) or Linux binary/AppImage to edit its launch profile."
            self._set_status(msg)
            self._show_notice("Game Profile", msg)
            return

        target_path = entry[1]
        prof = self._get_profile(target_path)
        mako_installed = _find_mako_renderer_launcher() is not None

        self.close_notice()
        win = tk.Toplevel(self.root)
        win.title(f"Game Profile — {target_path.name}")
        win.geometry("640x460")
        win.minsize(560, 400)
        win.configure(bg=THEME["bg_surface"])
        win.transient(self.root)

        frame = ttk.Frame(win, style="Card.TFrame", padding=16)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frame, text=f"Launch Profile: {target_path.name}", style="Title.TLabel").grid(
            row=0, column=0, columnspan=3, sticky=tk.W, pady=(0, 4)
        )
        tk.Label(
            frame,
            text=self._get_last_played_text(target_path),
            bg=THEME["bg_surface"],
            fg=THEME["fg_muted"],
            font=("Segoe UI", 9),
        ).grid(row=1, column=0, columnspan=3, sticky=tk.W, pady=(0, 8))

        mangohud_var = tk.BooleanVar(value=bool(prof.get("mangohud", False)))
        mangohud_chk = ttk.Checkbutton(
            frame,
            text="Enable MangoHud overlay",
            variable=mangohud_var,
            style="App.TCheckbutton",
        )
        mangohud_chk.grid(row=2, column=0, columnspan=3, sticky=tk.W, pady=(0, 4))

        mako_fg_var = tk.BooleanVar(value=bool(prof.get("mako_frame_gen", False)) if mako_installed else False)
        mako_fg_chk: ttk.Checkbutton | None = None
        if mako_installed:
            mako_fg_chk = ttk.Checkbutton(
                frame,
                text="Enable MAKO Frame Gen",
                variable=mako_fg_var,
                style="App.TCheckbutton",
            )
            mako_fg_chk.grid(row=3, column=0, columnspan=3, sticky=tk.W, pady=(0, 6))

        tk.Label(frame, text="WINEPREFIX (optional):", bg=THEME["bg_surface"], fg=THEME["fg_primary"]).grid(
            row=4, column=0, sticky=tk.W, pady=5
        )
        prefix_entry = ttk.Entry(frame, width=42, style="App.TEntry", font=("Consolas", 9))
        prefix_entry.insert(0, str(prof.get("wine_prefix", "") or ""))
        prefix_entry.grid(row=4, column=1, sticky=tk.EW, padx=8, pady=5)

        def browse_prefix():
            self._dismiss_context_menu(force=True)
            picked = filedialog.askdirectory(parent=win, title="Select WINEPREFIX Folder")
            if picked:
                prefix_entry.delete(0, tk.END)
                prefix_entry.insert(0, picked)

        prefix_btn = ttk.Button(frame, text="Browse...", style="App.TButton", command=browse_prefix)
        prefix_btn.grid(row=4, column=2, pady=5)

        tk.Label(frame, text="Runner Override (optional):", bg=THEME["bg_surface"], fg=THEME["fg_primary"]).grid(
            row=5, column=0, sticky=tk.W, pady=5
        )
        runner_entry = ttk.Entry(frame, width=42, style="App.TEntry", font=("Consolas", 9))
        runner_entry.insert(0, str(prof.get("runner_override", "") or ""))
        runner_entry.grid(row=5, column=1, sticky=tk.EW, padx=8, pady=5)

        def browse_runner():
            self._dismiss_context_menu(force=True)
            picked = filedialog.askopenfilename(parent=win, title="Select Custom Runner / Wine Binary")
            if picked:
                runner_entry.delete(0, tk.END)
                runner_entry.insert(0, picked)

        runner_btn = ttk.Button(frame, text="Browse...", style="App.TButton", command=browse_runner)
        runner_btn.grid(row=5, column=2, pady=5)

        tk.Label(frame, text="Wrapper :", bg=THEME["bg_surface"], fg=THEME["fg_primary"]).grid(
            row=6, column=0, sticky=tk.W, pady=5
        )
        wrapper_entry = ttk.Entry(frame, width=42, style="App.TEntry", font=("Consolas", 9))
        wrapper_entry.insert(0, str(prof.get("wrapper", "") or ""))
        wrapper_entry.grid(row=6, column=1, sticky=tk.EW, padx=8, pady=5)

        def browse_wrapper():
            self._dismiss_context_menu(force=True)
            picked = filedialog.askopenfilename(parent=win, title="Select Wrapper Command / Script")
            if picked:
                wrapper_entry.delete(0, tk.END)
                wrapper_entry.insert(0, picked)

        wrapper_btn = ttk.Button(frame, text="Browse...", style="App.TButton", command=browse_wrapper)
        wrapper_btn.grid(row=6, column=2, pady=5)

        tk.Label(frame, text="Extra Env Vars (KEY=VAL):", bg=THEME["bg_surface"], fg=THEME["fg_primary"]).grid(
            row=7, column=0, sticky=tk.W, pady=5
        )
        env_entry = ttk.Entry(frame, width=42, style="App.TEntry", font=("Consolas", 9))
        env_entry.insert(0, str(prof.get("env_vars", "") or ""))
        env_entry.grid(row=7, column=1, columnspan=2, sticky=tk.EW, padx=(8, 0), pady=5)

        tk.Label(frame, text="Launch Arguments:", bg=THEME["bg_surface"], fg=THEME["fg_primary"]).grid(
            row=8, column=0, sticky=tk.W, pady=5
        )
        args_entry = ttk.Entry(frame, width=42, style="App.TEntry", font=("Consolas", 9))
        args_entry.insert(0, str(prof.get("launch_args", "") or ""))
        args_entry.grid(row=8, column=1, columnspan=2, sticky=tk.EW, padx=(8, 0), pady=5)

        def save_profile_and_close():
            updated = {
                "mangohud": bool(mangohud_var.get()),
                "mako_frame_gen": bool(mako_fg_var.get()) if mako_installed else False,
                "wine_prefix": prefix_entry.get().strip(),
                "runner_override": runner_entry.get().strip(),
                "wrapper": wrapper_entry.get().strip(),
                "env_vars": env_entry.get().strip(),
                "launch_args": args_entry.get().strip(),
            }
            self._save_profile(target_path, updated)
            self.wine_var.set(self._wine_summary_text())
            self._load_directory(self.current_dir, select_path=target_path)
            self._set_status(f"Saved launch profile for {target_path.name}")
            self._clear_modal_focusables(win)
            win.destroy()

        def clear_profile_and_close():
            self._save_profile(target_path, dict(DEFAULT_PROFILE))
            self.wine_var.set(self._wine_summary_text())
            self._load_directory(self.current_dir, select_path=target_path)
            self._set_status(f"Cleared custom launch profile for {target_path.name}")
            self._clear_modal_focusables(win)
            win.destroy()

        btn_bar = ttk.Frame(frame, style="Card.TFrame")
        btn_bar.grid(row=9, column=0, columnspan=3, sticky=tk.EW, pady=(16, 0))
        clear_btn = ttk.Button(btn_bar, text="Clear Profile", style="App.TButton", command=clear_profile_and_close)
        clear_btn.pack(side=tk.LEFT)
        cancel_btn = ttk.Button(
            btn_bar,
            text="Cancel",
            style="App.TButton",
            command=lambda: (self._clear_modal_focusables(win), win.destroy()),
        )
        cancel_btn.pack(side=tk.RIGHT, padx=(6, 0))
        save_btn = ttk.Button(btn_bar, text="Save Profile", style="Accent.TButton", command=save_profile_and_close)
        save_btn.pack(side=tk.RIGHT)

        frame.columnconfigure(1, weight=1)
        win.bind("<Destroy>", lambda _e: self._clear_modal_focusables(win))
        win.protocol("WM_DELETE_WINDOW", lambda: (self._clear_modal_focusables(win), win.destroy()))

        focusables = [mangohud_chk]
        if mako_fg_chk is not None:
            focusables.append(mako_fg_chk)
        focusables.extend(
            [
                prefix_entry,
                prefix_btn,
                runner_entry,
                runner_btn,
                wrapper_entry,
                wrapper_btn,
                env_entry,
                args_entry,
                save_btn,
                clear_btn,
                cancel_btn,
            ]
        )
        self._register_modal_focusables(win, focusables, initial_idx=0)

    def open_settings_dialog(self) -> None:
        self._dismiss_context_menu(force=True)
        self.close_notice()
        win = tk.Toplevel(self.root)
        win.title("Wine, Favorites & Controller Settings")
        win.geometry("680x480")
        win.minsize(600, 440)
        win.configure(bg=THEME["bg_surface"])
        win.transient(self.root)

        frame = ttk.Frame(win, style="Card.TFrame", padding=16)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frame, text="Wine & Favorites", style="Title.TLabel").grid(
            row=0, column=0, columnspan=3, sticky=tk.W, pady=(0, 8)
        )

        tk.Label(frame, text="Default Wine Binary:", bg=THEME["bg_surface"], fg=THEME["fg_primary"]).grid(
            row=1, column=0, sticky=tk.W, pady=5
        )
        wine_entry = ttk.Entry(frame, width=42, style="App.TEntry", font=("Consolas", 9))
        wine_entry.insert(0, self.cfg.get("wine_binary", "wine"))
        wine_entry.grid(row=1, column=1, sticky=tk.EW, padx=8, pady=5)

        tk.Label(
            frame,
            text="Custom Wine Binary (used on Confirm when set):",
            bg=THEME["bg_surface"],
            fg=THEME["fg_primary"],
        ).grid(row=2, column=0, sticky=tk.W, pady=5)
        custom_entry = ttk.Entry(frame, width=42, style="App.TEntry", font=("Consolas", 9))
        custom_entry.insert(0, self.cfg.get("custom_wine_binary", ""))
        custom_entry.grid(row=2, column=1, sticky=tk.EW, padx=8, pady=5)

        def browse_custom_wine():
            self._dismiss_context_menu(force=True)
            picked = filedialog.askopenfilename(parent=win, title="Choose Custom Wine Binary")
            if picked:
                custom_entry.delete(0, tk.END)
                custom_entry.insert(0, picked)

        custom_browse_btn = ttk.Button(frame, text="Browse...", style="App.TButton", command=browse_custom_wine)
        custom_browse_btn.grid(row=2, column=2, pady=5)

        tk.Label(frame, text="Wrapper:", bg=THEME["bg_surface"], fg=THEME["fg_primary"]).grid(
            row=3, column=0, sticky=tk.W, pady=5
        )
        default_wrap_entry = ttk.Entry(frame, width=42, style="App.TEntry", font=("Consolas", 9))
        default_wrap_entry.insert(0, str(self.cfg.get("default_wrapper", "") or ""))
        default_wrap_entry.grid(row=3, column=1, sticky=tk.EW, padx=8, pady=5)

        def browse_default_wrap():
            self._dismiss_context_menu(force=True)
            picked = filedialog.askopenfilename(parent=win, title="Choose Default Wrapper")
            if picked:
                default_wrap_entry.delete(0, tk.END)
                default_wrap_entry.insert(0, picked)

        wrap_browse_btn = ttk.Button(frame, text="Browse...", style="App.TButton", command=browse_default_wrap)
        wrap_browse_btn.grid(row=3, column=2, pady=5)

        tk.Label(frame, text="Favorites Folder:", bg=THEME["bg_surface"], fg=THEME["fg_primary"]).grid(
            row=4, column=0, sticky=tk.W, pady=5
        )
        fav_dir_entry = ttk.Entry(frame, width=42, style="App.TEntry", font=("Consolas", 9))
        fav_dir_entry.insert(0, str(self.favorites_dir))
        fav_dir_entry.grid(row=4, column=1, sticky=tk.EW, padx=8, pady=5)

        def browse_fav_dir():
            self._dismiss_context_menu(force=True)
            picked_dir = filedialog.askdirectory(parent=win, title="Choose Favorites Folder")
            if picked_dir:
                fav_dir_entry.delete(0, tk.END)
                fav_dir_entry.insert(0, picked_dir)

        fav_browse_btn = ttk.Button(frame, text="Browse...", style="App.TButton", command=browse_fav_dir)
        fav_browse_btn.grid(row=4, column=2, pady=5)

        show_hidden_var = tk.BooleanVar(value=bool(self.cfg.get("show_hidden", False)))
        hidden_chk = ttk.Checkbutton(
            frame, text="Show hidden files and folders (.*)", variable=show_hidden_var, style="App.TCheckbutton"
        )
        hidden_chk.grid(row=5, column=0, columnspan=2, sticky=tk.W, pady=(8, 4))

        tk.Label(frame, text="Stick Deadzone (0.05 - 0.95):", bg=THEME["bg_surface"], fg=THEME["fg_primary"]).grid(
            row=6, column=0, sticky=tk.W, pady=5
        )
        dz_entry = ttk.Entry(frame, width=12, style="App.TEntry", font=("Consolas", 9))
        dz_entry.insert(0, str(self.cfg.get("deadzone", 0.45)))
        dz_entry.grid(row=6, column=1, sticky=tk.W, padx=8, pady=5)

        ttk.Separator(frame, orient=tk.HORIZONTAL).grid(row=7, column=0, columnspan=3, sticky=tk.EW, pady=10)
        ttk.Label(frame, text="Controller Button Bindings", style="Title.TLabel").grid(
            row=8, column=0, columnspan=3, sticky=tk.W, pady=(0, 4)
        )

        btn_map_var = tk.StringVar()

        def refresh_btn_map_text() -> None:
            b = self.cfg["buttons"]
            btn_map_var.set(
                f"Confirm: {b['confirm']}  |  Back: {b['back']}  |  "
                f"Home/Fav: {b['cycle_home_favorites']}  |  Fav/Unfav: {b['toggle_favorite_exe']}  |  "
                f"Settings: {b.get('settings', 6)}  |  LB/RB: {b['page_up']}/{b['page_down']}"
            )

        refresh_btn_map_text()
        tk.Label(
            frame,
            textvariable=btn_map_var,
            bg=THEME["bg_surface"],
            fg=THEME["fg_muted"],
            font=("Consolas", 8),
        ).grid(row=9, column=0, columnspan=3, sticky=tk.W, pady=(0, 8))

        def remap_button(action_key: str):
            self._dismiss_context_menu(force=True)
            self._set_status(f"Press any controller button to bind '{action_key}'...")
            win.update_idletasks()
            pygame.event.clear(pygame.JOYBUTTONDOWN)
            while True:
                if not win.winfo_exists():
                    return
                for ev in pygame.event.get():
                    if ev.type == pygame.JOYBUTTONDOWN:
                        self.cfg["buttons"][action_key] = int(ev.button)
                        save_config(self.cfg)
                        refresh_btn_map_text()
                        self.ignore_buttons_until_ms = pygame.time.get_ticks() + 200
                        self._set_status(f"Bound '{action_key}' to button {ev.button}")
                        return
                win.update()

        def restore_default_binds():
            self._dismiss_context_menu(force=True)
            self.cfg["buttons"] = dict(DEFAULT_BUTTONS)
            save_config(self.cfg)
            refresh_btn_map_text()
            self._set_status("Restored default controller button bindings.")

        remap_bar = ttk.Frame(frame, style="Card.TFrame")
        remap_bar.grid(row=10, column=0, columnspan=3, sticky=tk.W, pady=2)
        remap_btns: list = []
        for label, key in [
            ("Bind Confirm", "confirm"),
            ("Bind Back", "back"),
            ("Bind Home/Fav", "cycle_home_favorites"),
            ("Bind Fav/Unfav", "toggle_favorite_exe"),
            ("Bind Settings", "settings"),
        ]:
            b_btn = ttk.Button(remap_bar, text=label, style="App.TButton", command=lambda k=key: remap_button(k))
            b_btn.pack(side=tk.LEFT, padx=(0, 4))
            remap_btns.append(b_btn)

        def save_and_close():
            self.cfg["wine_binary"] = wine_entry.get().strip() or "wine"
            self.cfg["custom_wine_binary"] = custom_entry.get().strip()
            self.cfg["default_wrapper"] = default_wrap_entry.get().strip()
            self.cfg["favorites_dir"] = fav_dir_entry.get().strip() or str(DEFAULT_FAV_DIR)
            self.cfg["show_hidden"] = bool(show_hidden_var.get())
            try:
                dz = float(dz_entry.get().strip())
                self.cfg["deadzone"] = max(0.05, min(0.95, dz))
            except ValueError:
                pass
            save_config(self.cfg)
            self.favorites_dir = self._ensure_favorites_dir()
            self.wine_var.set(self._wine_summary_text())
            self._load_directory(self.current_dir)
            self._set_status(f"Saved portable config to {CONFIG_PATH}")
            self._clear_modal_focusables(win)
            win.destroy()

        action_bar = ttk.Frame(frame, style="Card.TFrame")
        action_bar.grid(row=11, column=0, columnspan=3, sticky=tk.EW, pady=(16, 0))
        restore_btn = ttk.Button(
            action_bar, text="Restore Default Binds", style="App.TButton", command=restore_default_binds
        )
        restore_btn.pack(side=tk.LEFT)
        cancel_btn = ttk.Button(
            action_bar,
            text="Cancel",
            style="App.TButton",
            command=lambda: (self._clear_modal_focusables(win), win.destroy()),
        )
        cancel_btn.pack(side=tk.RIGHT, padx=(6, 0))
        save_btn = ttk.Button(action_bar, text="Save Config", style="Accent.TButton", command=save_and_close)
        save_btn.pack(side=tk.RIGHT)

        frame.columnconfigure(1, weight=1)
        win.bind("<Destroy>", lambda _e: self._clear_modal_focusables(win))
        win.protocol("WM_DELETE_WINDOW", lambda: (self._clear_modal_focusables(win), win.destroy()))

        focus_order = [
            wine_entry,
            custom_entry,
            custom_browse_btn,
            default_wrap_entry,
            wrap_browse_btn,
            fav_dir_entry,
            fav_browse_btn,
            hidden_chk,
            dz_entry,
            *remap_btns,
            restore_btn,
            save_btn,
            cancel_btn,
        ]
        self._register_modal_focusables(win, focus_order, initial_idx=len(focus_order) - 2)

    def _read_dpad_dir(self, deadzone: float) -> int:
        """Return -1 (up/left), +1 (down/right), or 0 across hat, button, and axis representations."""
        dpad_up_btn = int(self.cfg.get("buttons", {}).get("dpad_up", 11))
        dpad_down_btn = int(self.cfg.get("buttons", {}).get("dpad_down", 12))
        in_modal = self.active_modal is not None and self.active_modal.winfo_exists()

        for js in self.joysticks:
            for h in range(js.get_numhats()):
                hat_x, hat_y = js.get_hat(h)
                if hat_y > 0:
                    return -1
                if hat_y < 0:
                    return 1
                if in_modal:
                    if hat_x < 0:
                        return -1
                    if hat_x > 0:
                        return 1

            num_btns = js.get_numbuttons()
            if dpad_up_btn < num_btns and js.get_button(dpad_up_btn):
                return -1
            if dpad_down_btn < num_btns and js.get_button(dpad_down_btn):
                return 1

        for js in self.joysticks:
            num_axes = js.get_numaxes()
            if num_axes >= 2:
                axis_y = js.get_axis(1)
                if axis_y < -deadzone:
                    return -1
                if axis_y > deadzone:
                    return 1
            if in_modal and num_axes >= 1:
                axis_x = js.get_axis(0)
                if axis_x < -deadzone:
                    return -1
                if axis_x > deadzone:
                    return 1

        return 0

    def _poll_controller(self) -> None:
        now_ms = pygame.time.get_ticks()
        deadzone = float(self.cfg.get("deadzone", 0.45))
        repeat_delay = int(self.cfg.get("repeat_delay_ms", 380))
        repeat_interval = int(self.cfg.get("repeat_interval_ms", 110))
        btns = self.cfg.get("buttons", DEFAULT_BUTTONS)
        settings_btn = int(btns.get("settings", 6))
        bound_values = {int(v) for v in btns.values() if isinstance(v, (int, float))}
        modal_open = self.active_modal is not None and self.active_modal.winfo_exists()

        events = pygame.event.get()
        if not self._is_app_focused():
            self.last_nav_dir = 0
            for event in events:
                if event.type in (pygame.JOYDEVICEADDED, pygame.JOYDEVICEREMOVED):
                    self._refresh_joysticks()
                    self.ctrl_var.set(self._active_controller_label())
            self.root.after(25, self._poll_controller)
            return

        for event in events:
            if event.type in (pygame.JOYDEVICEADDED, pygame.JOYDEVICEREMOVED):
                self._refresh_joysticks()
                self.ctrl_var.set(self._active_controller_label())
                self._set_status(self._active_controller_label())

            elif event.type == pygame.JOYBUTTONDOWN:
                if now_ms < self.ignore_buttons_until_ms:
                    continue
                b = int(event.button)
                if modal_open:
                    if b == btns.get("confirm", 0):
                        self.activate_selected()
                    elif b == btns.get("back", 1):
                        self.go_parent()
                    elif b == btns.get("page_up", 9):
                        self.page_selection(-1)
                    elif b == btns.get("page_down", 10):
                        self.page_selection(1)
                    continue

                if b == btns.get("confirm", 0):
                    self.activate_selected()
                elif b == btns.get("back", 1):
                    self.go_parent()
                elif b == btns.get("cycle_home_favorites", 3):
                    self.cycle_home_and_favorites()
                elif b == btns.get("toggle_favorite_exe", 4):
                    self.toggle_selected_favorite_exe()
                elif b == btns.get("page_up", 9):
                    self.page_selection(-1)
                elif b == btns.get("page_down", 10):
                    self.page_selection(1)
                elif b == settings_btn or (settings_btn == 6 and b == 7 and 7 not in bound_values):
                    self.open_settings_dialog()

        nav_dir = self._read_dpad_dir(deadzone)
        if nav_dir != 0:
            if nav_dir != self.last_nav_dir:
                self.move_selection(nav_dir)
                self.last_nav_dir = nav_dir
                self.next_repeat_ms = now_ms + repeat_delay
            elif now_ms >= self.next_repeat_ms:
                self.move_selection(nav_dir)
                self.next_repeat_ms = now_ms + repeat_interval
        else:
            self.last_nav_dir = 0

        self.root.after(25, self._poll_controller)

    def on_close(self) -> None:
        self._dismiss_context_menu(force=True)
        self.close_notice()
        save_config(self.cfg)
        try:
            pygame.quit()
        except Exception:
            pass
        self.root.destroy()


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    if args.build_linux:
        build_portable_linux_executable(args.output_dir)
        return

    _prepare_runtime()
    cfg = load_config()
    root = tk.Tk()
    ControllerFileManager(root, cfg)
    root.mainloop()


if __name__ == "__main__":
    main()
