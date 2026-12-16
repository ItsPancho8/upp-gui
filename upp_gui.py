#!/usr/bin/env python3
"""
upp-gui - a small, deliberately simple Qt GUI for UPP (Uplift Power Play).

It edits the card's soft PowerPlay table with UPP (power limits, TDC, fan
settings, voltage fields...). The table is read from the live GPU, edited
with the bundled UPP, then written back (or saved to a file). Saved profiles
can be applied at startup through an optional XDG autostart file.

Target of the shipped defaults: AMD RX 6700 XT (Navi 22) on CachyOS.
The table editor detects the PowerPlay generation from the table header and
has field maps for Polaris, Vega 10, Vega 20, Arcturus and RDNA 1/2/3/4.
Saved profiles can be applied at login in the system tray; no system service
is installed.

Run with:  python3 upp_gui.py   (or the installed upp-gui launcher)
Safe mode: upp-gui --safe-mode  (never applies a startup profile)
Root operations go through pkexec (polkit prompt) or sudo -n.
Requires PyQt6 (see README.md for distribution packages).

This program comes with ABSOLUTELY NO WARRANTY. Overclocking/undervolting can
crash your system or damage hardware. You do it at your own risk.
"""

import base64
import glob
import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import time

try:
    from PyQt6.QtCore import QPoint, Qt, QTimer, QUrl
    from PyQt6.QtGui import (QColor, QDesktopServices, QFont, QIcon,
                             QPainter, QPalette, QPen, QPixmap, QPolygon)
    from PyQt6.QtWidgets import (
        QApplication, QCheckBox, QComboBox, QDialog, QDoubleSpinBox,
        QFileDialog, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView,
        QInputDialog, QLabel, QMainWindow, QMenu, QMessageBox, QPlainTextEdit,
        QPushButton, QScrollArea, QSizePolicy, QSystemTrayIcon, QTabWidget,
        QTextBrowser, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)
except ImportError:
    print("PyQt6 is required. Install it with your distribution's package")
    print("manager (see README.md) or with: pip install PyQt6")
    raise SystemExit(1)

APP_NAME = "upp-gui"
APP_VERSION = "1.3"
APP_DIR = os.path.dirname(os.path.abspath(__file__))
APP_ICON_PATH = os.path.join(APP_DIR, "upp-gui.svg")
CONFIG_DIR = os.path.expanduser("~/.local/share/upp-gui")
BACKUP_DIR = os.path.join(CONFIG_DIR, "backups")
SETTINGS_PATH = os.path.join(CONFIG_DIR, "settings.json")
PROFILES_PATH = os.path.join(CONFIG_DIR, "profiles.json")
AUTOSTART_DIR = os.path.join(
    os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
    "autostart")
AUTOSTART_PATH = os.path.join(AUTOSTART_DIR, "upp-gui.desktop")
OD_FEATURE_BIT = 0x4000  # PP_OVERDRIVE_MASK in amdgpu
HINT_STYLE = "color: #8a8a8a;"
WARN_STYLE = "color: #c2740c;"
GOOD_STYLE = "color: #2e9e5b;"
NO_DEFAULT_LABEL = "No default profile selected"
ICON_CACHE_DIR = os.path.join(
    os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")),
    "upp-gui")
CHECK_ICON_PATH = os.path.join(ICON_CACHE_DIR, "check.png")
APP_ICON_CACHE = os.path.join(ICON_CACHE_DIR, "upp-gui.png")
DESKTOP_ENTRY_PATH = os.path.join(
    os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share")),
    "applications", "upp-gui.desktop")
USER_ICON_ROOT = os.path.join(
    os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share")),
    "icons", "hicolor")
DEFAULT_SETTINGS = {
    "theme": "dark-amd",
    "default_profile": None,
    "load_default_on_start": True,
    "close_to_tray": True,
    "welcome_shown": False,
}


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def read_text(path, default=""):
    try:
        with open(path, "r", errors="replace") as f:
            return f.read()
    except OSError:
        return default


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def read_int(path):
    try:
        with open(path, "r") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def shq(text):
    return shlex.quote(text)


def fmt_display(value, decimals):
    if decimals:
        return f"{value:.{decimals}f}"
    return str(int(round(value)))


def sanitize(text):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_") or "gpu"


def run_privileged(script):
    """Run a small shell script as root. Raises RuntimeError if impossible."""
    if os.geteuid() == 0:
        return subprocess.run(["sh", "-c", script],
                              capture_output=True, text=True)
    if shutil.which("pkexec"):
        return subprocess.run(["pkexec", "sh", "-c", script],
                              capture_output=True, text=True)
    if shutil.which("sudo"):
        return subprocess.run(["sudo", "-n", "sh", "-c", script],
                              capture_output=True, text=True)
    raise RuntimeError(
        "This action needs root. No pkexec/sudo found - start the GUI with "
        "sudo instead.")


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, type(default)) else default
    except (OSError, ValueError):
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temp, path)


def card_slot(card):
    """Return the PCI slot name of a Card (used to find it after reboot)."""
    if not card:
        return ""
    match = re.search(r"^PCI_SLOT_NAME=(\S+)",
                      read_text(os.path.join(card.dev, "uevent")), re.M)
    return match.group(1) if match else ""


def display_path(path):
    """Shorten an absolute path under the home directory to ~/..."""
    home = os.path.expanduser("~")
    if path == home:
        return "~"
    prefix = home + os.sep
    if path.startswith(prefix):
        return "~" + path[len(home):]
    return path


# --------------------------------------------------------------------------
# saved user profiles
# --------------------------------------------------------------------------
class SavedProfile:
    """A PowerPlay table snapshot saved by the user, with GPU metadata."""

    def __init__(self, name, family, table=None, live=None,
                 card_slot="", card_name="", created=None):
        self.name = name
        self.family = family
        self.table = table
        self.live = live or {}
        self.card_slot = card_slot
        self.card_name = card_name
        self.created = created or time.strftime("%Y-%m-%d %H:%M")

    def to_dict(self):
        return {
            "name": self.name,
            "family": self.family,
            "card_slot": self.card_slot,
            "card_name": self.card_name,
            "created": self.created,
            "live": self.live,
            "table_b64": (base64.b64encode(self.table).decode("ascii")
                          if self.table else None),
        }

    @classmethod
    def from_dict(cls, data):
        table = None
        encoded = data.get("table_b64")
        if encoded:
            try:
                table = base64.b64decode(encoded)
            except (ValueError, TypeError):
                table = None
        live = data.get("live")
        return cls(
            str(data.get("name") or "Unnamed profile"),
            str(data.get("family") or "unknown"),
            table,
            live if isinstance(live, dict) else {},
            str(data.get("card_slot") or ""),
            str(data.get("card_name") or ""),
            str(data.get("created") or ""),
        )

    def describe(self):
        size = (f"{len(self.table)} B table" if self.table else "live only")
        bits = [self.family, size]
        if self.card_slot:
            bits.append(self.card_slot)
        return " - ".join(bits)


def load_profiles():
    data = load_json(PROFILES_PATH, {"version": 1, "profiles": []})
    raw = data.get("profiles", []) if isinstance(data, dict) else data
    profiles = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and item.get("name"):
                profiles.append(SavedProfile.from_dict(item))
    return profiles


def save_profiles(profiles):
    save_json(PROFILES_PATH, {
        "version": 1,
        "profiles": [profile.to_dict() for profile in profiles],
    })


def load_settings():
    settings = dict(DEFAULT_SETTINGS)
    stored = load_json(SETTINGS_PATH, {})
    if isinstance(stored, dict):
        settings.update(stored)
    return settings


def save_settings(settings):
    save_json(SETTINGS_PATH, settings)


# --------------------------------------------------------------------------
# themes
# --------------------------------------------------------------------------
THEME_BASES = {
    "light": {
        "window": "#f2f4f7", "panel": "#ffffff", "input": "#ffffff",
        "text": "#1b1f24", "subtle": "#5b6270", "border": "#d0d6de",
        "hover": "#e8ecf1",
    },
    "dark": {
        "window": "#1e2126", "panel": "#262a31", "input": "#2e333b",
        "text": "#e6e8eb", "subtle": "#9aa3b0", "border": "#3a3f47",
        "hover": "#333942",
    },
    "amoled": {
        "window": "#000000", "panel": "#000000", "input": "#080808",
        "text": "#ffffff", "subtle": "#8c8c8c", "border": "#1a1a1a",
        "hover": "#111111",
    },
}

THEME_ACCENTS = {
    "neutral": "#6a7a90",
    "amd": "#e0342b",
    "nvidia": "#76b900",
    "intel": "#0a7bc2",
    "neon": "#00e5ff",
}

# Neon is offered on the two dark bases, with slightly blue-tinted surfaces
# so the bright cyan accent reads as a neon glow instead of plain cyan.
THEME_NEON_BASES = {
    "dark": {
        "window": "#0a0c16", "panel": "#11142a", "input": "#171b35",
        "text": "#e2f7ff", "subtle": "#8aa0c4", "border": "#2a3b66",
        "hover": "#1c2444",
    },
    "amoled": {
        "window": "#000000", "panel": "#03040c", "input": "#080b18",
        "text": "#f0fbff", "subtle": "#7d8cab", "border": "#16233d",
        "hover": "#0c1122",
    },
}
THEME_ACCENT_BASES = {"neon": ("dark", "amoled")}
THEME_ACCENT_TEXT = {"neon": "#02131a"}

THEME_NAMES = {}
for _base_key, _base_label in (("light", "Light"), ("dark", "Dark"),
                               ("amoled", "AMOLED Black")):
    for _accent_key, _accent_label in (
            ("neutral", ""), ("amd", "AMD"), ("nvidia", "NVIDIA"),
            ("intel", "Intel"), ("neon", "Neon")):
        if (_accent_key in THEME_ACCENT_BASES and
                _base_key not in THEME_ACCENT_BASES[_accent_key]):
            continue
        _key = _base_key if _accent_key == "neutral" else (
            f"{_base_key}-{_accent_key}")
        _label = _base_label + (f" - {_accent_label}" if _accent_label else "")
        THEME_NAMES[_key] = _label
THEME_ORDER = list(THEME_NAMES)


def _ensure_check_icon(color_name="#ffffff"):
    """Create a check mark matching the accent-coloured checkboxes.

    Qt stylesheets do not support inline images, so the tiny PNG is cached
    under ~/.cache/upp-gui.  If it cannot be created the checkbox falls back
    to a plain accent square instead of disappearing.
    """
    if QApplication.instance() is None:
        return None
    color_name = color_name or "#ffffff"
    if color_name.lower() == "#ffffff":
        path = CHECK_ICON_PATH
    else:
        path = os.path.join(
            ICON_CACHE_DIR, f"check-{color_name.lstrip('#')}.png")
    if os.path.exists(path):
        return path
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        pixmap = QPixmap(16, 16)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(color_name))
        pen.setWidth(2)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.drawLine(4, 8, 7, 11)
        painter.drawLine(7, 11, 12, 5)
        painter.end()
        if not pixmap.save(path, "PNG"):
            return None
    except (OSError, RuntimeError):
        return None
    return path


def _ensure_arrow_icons(color_name):
    """Generate small up/down arrows tinted for the current theme."""
    if QApplication.instance() is None:
        return None, None
    safe = color_name.lstrip("#")
    up_path = os.path.join(ICON_CACHE_DIR, f"arrow-up-{safe}.png")
    down_path = os.path.join(ICON_CACHE_DIR, f"arrow-down-{safe}.png")
    if os.path.exists(up_path) and os.path.exists(down_path):
        return up_path, down_path
    try:
        os.makedirs(ICON_CACHE_DIR, exist_ok=True)
        color = QColor(color_name)
        for path, points in (
                (up_path, ((5, 2), (1, 7), (9, 7))),
                (down_path, ((1, 3), (9, 3), (5, 8)))):
            pixmap = QPixmap(10, 10)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawPolygon(QPolygon([QPoint(x, y) for x, y in points]))
            painter.end()
            if not pixmap.save(path, "PNG"):
                return None, None
    except (OSError, RuntimeError):
        return None, None
    return up_path, down_path


def build_app_icon():
    """Draw a simple cached app icon and return (QIcon, usable path)."""
    if QApplication.instance() is None:
        return QIcon(), None
    try:
        os.makedirs(ICON_CACHE_DIR, exist_ok=True)
        if not os.path.exists(APP_ICON_CACHE):
            pixmap = QPixmap(256, 256)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#15191f"))
            painter.drawRoundedRect(8, 8, 240, 240, 54, 54)
            painter.setBrush(QColor("#e0342b"))
            painter.drawRoundedRect(30, 30, 196, 196, 40, 40)
            painter.setPen(QColor("#ffffff"))
            font = QFont("DejaVu Sans", 120, QFont.Weight.Bold)
            painter.setFont(font)
            painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "U")
            painter.end()
            pixmap.save(APP_ICON_CACHE, "PNG")
    except (OSError, RuntimeError):
        pass
    path = APP_ICON_CACHE if os.path.exists(APP_ICON_CACHE) else APP_ICON_PATH
    icon = QIcon(path)
    if icon.isNull():
        icon = QIcon.fromTheme("applications-system")
    return icon, path


def install_desktop_entry(icon_path):
    """Register the app so Wayland compositors can match its icon/app id."""
    try:
        os.makedirs(os.path.dirname(DESKTOP_ENTRY_PATH), exist_ok=True)
        script = os.path.abspath(__file__)
        exec_line = f'"{sys.executable}" "{script}"'
        # Plasma resolves theme icon names more reliably than absolute paths,
        # and it prefers a PNG at the requested menu size.  Keep the icon-size
        # set in the user's hicolor theme; fall back to an absolute icon only
        # if that copy is not possible.
        icon = "upp-gui"
        try:
            source_icons = os.path.join(APP_DIR, "icons", "hicolor")
            os.makedirs(USER_ICON_ROOT, exist_ok=True)
            if os.path.isdir(source_icons):
                shutil.copytree(source_icons, USER_ICON_ROOT,
                                dirs_exist_ok=True)
            # Remove the old scalable entry so Plasma uses the PNG sizes.
            legacy_icon = os.path.join(
                USER_ICON_ROOT, "scalable", "apps", "upp-gui.svg")
            if os.path.exists(legacy_icon):
                os.unlink(legacy_icon)
        except OSError:
            icon = icon_path or APP_ICON_PATH
        content = (
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Version=1.0\n"
            "Name=UPP GUI\n"
            "GenericName=AMD Radeon PowerPlay editor\n"
            "Comment=Tune Radeon voltages, clocks, power limits and "
            "PowerPlay table\n"
            f"Exec={exec_line}\n"
            f"Path={APP_DIR}\n"
            f"Icon={icon}\n"
            "Terminal=false\n"
            "Categories=System;HardwareSettings;\n"
            "StartupNotify=true\n"
            "StartupWMClass=upp-gui\n"
            "Keywords=amd;radeon;gpu;undervolt;overclock;powerplay;upp;\n")
        current = read_text(DESKTOP_ENTRY_PATH)
        if current != content:
            temp = DESKTOP_ENTRY_PATH + ".tmp"
            with open(temp, "w", encoding="utf-8") as handle:
                handle.write(content)
            os.replace(temp, DESKTOP_ENTRY_PATH)
    except OSError:
        pass


_THEME_QSS = """
QWidget { background-color: @window@; color: @text@; }
QMainWindow, QDialog { background-color: @window@; }
QLabel, QCheckBox { background-color: transparent; }
QScrollArea, QScrollArea > QWidget > QWidget { background-color: @window@; }
QGroupBox {
    background-color: @panel@; border: 1px solid @border@;
    border-radius: 6px; margin-top: 12px; padding: 10px 8px 8px 8px;
}
QGroupBox::title {
    subcontrol-origin: margin; left: 10px; padding: 0 4px;
    color: @accent@;
}
QTabWidget::pane { border: 1px solid @border@; background-color: @panel@; }
QTabBar::tab {
    background-color: @panel@; color: @text@; border: 1px solid @border@;
    padding: 6px 12px; margin-right: 2px;
}
QTabBar::tab:selected { color: @accent@; border-bottom: 2px solid @accent@; }
QTabBar::tab:hover { background-color: @hover@; }
QPushButton {
    background-color: @panel@; color: @text@; border: 1px solid @border@;
    border-radius: 4px; padding: 5px 11px;
}
QPushButton:hover { background-color: @hover@; border-color: @accent@; }
QPushButton:pressed, QPushButton:checked {
    background-color: @accent@; color: @accent_text@; border-color: @accent@;
}
QPushButton:disabled { color: @subtle@; border-color: @border@; }
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QPlainTextEdit {
    background-color: @input@; color: @text@; border: 1px solid @border@;
    border-radius: 3px; padding: 3px; selection-background-color: @accent@;
}
QSpinBox, QDoubleSpinBox { padding-right: 22px; }
QSpinBox::up-button, QDoubleSpinBox::up-button {
    subcontrol-origin: border; subcontrol-position: top right;
    width: 19px; background-color: @hover@;
    border-left: 1px solid @border@; border-top-right-radius: 3px;
}
QSpinBox::down-button, QDoubleSpinBox::down-button {
    subcontrol-origin: border; subcontrol-position: bottom right;
    width: 19px; background-color: @hover@;
    border-left: 1px solid @border@; border-bottom-right-radius: 3px;
}
QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover,
QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover {
    background-color: @accent@;
}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {
    image: url("@up@"); width: 8px; height: 8px;
}
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {
    image: url("@down@"); width: 8px; height: 8px;
}
QComboBox { padding-right: 22px; }
QComboBox::drop-down {
    subcontrol-origin: border; subcontrol-position: top right;
    width: 21px; background-color: @hover@;
    border-left: 1px solid @border@; border-top-right-radius: 3px;
    border-bottom-right-radius: 3px;
}
QComboBox::drop-down:hover { background-color: @accent@; }
QComboBox::down-arrow { image: url("@down@"); width: 9px; height: 9px; }
QComboBox QAbstractItemView {
    background-color: @input@; color: @text@;
    selection-background-color: @accent@; selection-color: @accent_text@;
}
QTreeWidget { background-color: @input@; border: 1px solid @border@; }
QTreeWidget::item { padding: 4px; }
QTreeWidget::item:selected {
    background-color: @accent@; color: @accent_text@;
}
QCheckBox { spacing: 7px; }
QCheckBox::indicator {
    width: 16px; height: 16px;
    border: 1px solid @border@; border-radius: 4px;
    background-color: @input@;
}
QCheckBox::indicator:hover { border-color: @accent@; }
QCheckBox::indicator:checked {
    background-color: @accent@; border: 1px solid @accent@;
    image: url("@check@");
}
QStatusBar { background-color: @panel@; color: @subtle@; }
QToolTip { background-color: @panel@; color: @text@; border: 1px solid @accent@; }
"""


def _theme_colors(key):
    if key not in THEME_NAMES:
        key = DEFAULT_SETTINGS["theme"]
    base_key = "light" if key.startswith("light") else (
        "amoled" if key.startswith("amoled") else "dark")
    accent_key = "neutral"
    if "-" in key:
        accent_key = key.split("-", 1)[1]
    colors = dict(THEME_BASES[base_key])
    if accent_key == "neon" and base_key in THEME_NEON_BASES:
        colors.update(THEME_NEON_BASES[base_key])
    colors["accent"] = THEME_ACCENTS.get(accent_key,
                                         THEME_ACCENTS["neutral"])
    colors["accent_text"] = THEME_ACCENT_TEXT.get(accent_key, "#ffffff")
    return colors


def theme_palette(key):
    """A matching QPalette so native controls (arrows, scrollbars) fit."""
    colors = _theme_colors(key)
    palette = QPalette()
    roles = {
        QPalette.ColorRole.Window: colors["window"],
        QPalette.ColorRole.WindowText: colors["text"],
        QPalette.ColorRole.Base: colors["input"],
        QPalette.ColorRole.AlternateBase: colors["panel"],
        QPalette.ColorRole.Text: colors["text"],
        QPalette.ColorRole.Button: colors["panel"],
        QPalette.ColorRole.ButtonText: colors["text"],
        QPalette.ColorRole.ToolTipBase: colors["panel"],
        QPalette.ColorRole.ToolTipText: colors["text"],
        QPalette.ColorRole.Highlight: colors["accent"],
        QPalette.ColorRole.HighlightedText: colors["accent_text"],
        QPalette.ColorRole.PlaceholderText: colors["subtle"],
    }
    for role, value in roles.items():
        palette.setColor(role, QColor(value))
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text,
                 QPalette.ColorRole.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, role,
                         QColor(colors["subtle"]))
    return palette


def theme_stylesheet(key):
    colors = _theme_colors(key)
    qss = _THEME_QSS
    for name, value in colors.items():
        qss = qss.replace(f"@{name}@", value)
    up, down = _ensure_arrow_icons(colors["text"])
    if up and down:
        qss = qss.replace("@up@", up.replace("\\", "/"))
        qss = qss.replace("@down@", down.replace("\\", "/"))
    else:
        qss = qss.replace('image: url("@up@");', "")
        qss = qss.replace('image: url("@down@");', "")
    icon = _ensure_check_icon(colors["accent_text"])
    if icon:
        qss = qss.replace("@check@", icon.replace("\\", "/"))
    else:
        qss = qss.replace('image: url("@check@");', "")
    return qss


# --------------------------------------------------------------------------
# UPP backend
# --------------------------------------------------------------------------
class UppRunner:
    """Finds usable UPP installations and picks one that can read the table.

    A distribution UPP is preferred, but older system packages cannot decode
    newer PowerPlay tables.  The bundled copy is kept as a fallback so a
    Navi 3x/4x table still works on a distro that only ships an older UPP.
    """

    def __init__(self):
        self.backends = []
        self.cmd = None
        self.cwd = None
        self.description = "not found"
        self.index = 0

        exe = shutil.which("upp")
        if exe:
            self.backends.append(
                {"cmd": [exe], "cwd": None, "description": exe})

        here = os.path.dirname(os.path.abspath(__file__))
        candidates = [
            (os.path.join(here, "vendor"), "bundled"),
            (os.path.join(here, "upp", "src"), "local clone"),
            (os.path.join(here, "..", "upp", "src"), "local clone"),
        ]
        for folder, label in candidates:
            if os.path.exists(os.path.join(folder, "upp", "upp.py")):
                backend = {
                    "cmd": [sys.executable, "-m", "upp.upp"],
                    "cwd": folder,
                    "description": f"{label} ({folder})",
                }
                if not any(old["cmd"] == backend["cmd"]
                           for old in self.backends):
                    self.backends.append(backend)

        if self.backends:
            self._select(0)

    def _select(self, index):
        backend = self.backends[index]
        self.index = index
        self.cmd = backend["cmd"]
        self.cwd = backend["cwd"]
        self.description = backend["description"]

    @property
    def available(self):
        return self.cmd is not None

    def _run_backend(self, backend, args, timeout=90):
        return subprocess.run(backend["cmd"] + list(args),
                              cwd=backend["cwd"], capture_output=True,
                              text=True, timeout=timeout)

    def run(self, *args, timeout=90):
        if not self.available:
            raise RuntimeError("UPP backend is not available.")
        return self._run_backend(self.backends[self.index], args,
                                 timeout=timeout)

    def select_for_table(self, pp_file):
        """Use the first installed UPP that can decode this table version."""
        if not self.backends:
            return
        order = [self.index] + [i for i in range(len(self.backends))
                                if i != self.index]
        for index in order:
            try:
                result = self._run_backend(
                    self.backends[index], ["-p", pp_file, "dump"],
                    timeout=30)
            except (OSError, subprocess.SubprocessError):
                continue
            if result.returncode == 0:
                self._select(index)
                return

    def get_many(self, pp_file, paths):
        if not paths:
            return {}
        result = self.run("-p", pp_file, "get", *paths)
        lines = [line.strip() for line in result.stdout.splitlines()
                 if line.strip()]
        values = {}
        if result.returncode == 0 and len(lines) == len(paths):
            for path, line in zip(paths, lines):
                values[path] = int(float(line))
            return values
        # Not every table revision contains every field.  Read the paths
        # one-by-one so one missing value does not discard the rest.
        failures = []
        for path in paths:
            res = self.run("-p", pp_file, "get", path)
            value_line = [ln for ln in res.stdout.splitlines() if ln.strip()]
            if res.returncode != 0 or not value_line:
                # A card/table revision may simply not have this field.
                failures.append(path)
                continue
            values[path] = int(float(value_line[-1]))
        if not values:
            raise RuntimeError(
                "Could not read any PowerPlay value:\n" +
                "\n".join(failures[:8]))
        return values

    def set_many(self, pp_file, pairs):
        if not pairs:
            return
        args = ["-p", pp_file, "set", "--write"]
        args += [f"{path}={value}" for path, value in pairs]
        result = self.run(*args)
        if result.returncode != 0:
            raise RuntimeError((result.stderr or result.stdout).strip()
                               or "upp set failed")

    def dump(self, pp_file):
        result = self.run("-p", pp_file, "dump")
        if result.returncode != 0:
            raise RuntimeError((result.stderr or result.stdout).strip()
                               or "upp dump failed")
        return result.stdout


# --------------------------------------------------------------------------
# card detection
# --------------------------------------------------------------------------
class Card:
    def __init__(self, card_path):
        self.card_path = card_path
        self.dev = os.path.join(card_path, "device")
        self.pp_table = os.path.join(self.dev, "pp_table")
        self.od_file = os.path.join(self.dev, "pp_od_clk_voltage")
        self.perf_file = os.path.join(self.dev,
                                      "power_dpm_force_performance_level")
        self.hwmon = self._find_hwmon()
        self.name = self._guess_name()
        self.label = f"{self.name}  [{os.path.basename(card_path)}]"

    def _find_hwmon(self):
        for folder in sorted(glob.glob(os.path.join(self.dev, "hwmon", "hwmon*"))):
            if os.path.exists(os.path.join(folder, "temp1_input")):
                return folder
        return None

    def _guess_name(self):
        uevent = read_text(os.path.join(self.dev, "uevent"))
        pci = ""
        for line in uevent.splitlines():
            if line.startswith("PCI_SLOT_NAME="):
                pci = line.split("=", 1)[1].strip()
        if pci and shutil.which("lspci"):
            try:
                out = subprocess.run(["lspci", "-s", pci],
                                     capture_output=True, text=True,
                                     timeout=10).stdout.strip()
                if "[AMD/ATI]" in out:
                    out = out.split("[AMD/ATI]", 1)[1].strip()
                elif ": " in out:
                    out = out.split(": ", 1)[1]
                out = re.sub(r"\s*\(rev [^)]+\)\s*$", "", out)
                if out:
                    return out[:72]
            except (OSError, subprocess.SubprocessError):
                pass
        return "AMD Radeon GPU"

    # ---- live sysfs state ------------------------------------------------
    def od_text(self):
        return read_text(self.od_file, "")

    def od_parsed(self):
        """Parse pp_od_clk_voltage into a small dict."""
        data = {"sclk": {}, "mclk": {}, "offset": None, "range": {}}
        section = None
        for raw in self.od_text().splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.endswith(":") and line[:-1] in (
                    "OD_SCLK", "OD_MCLK", "OD_FCLK", "OD_VDDC_CURVE",
                    "OD_VDDGFX_OFFSET", "OD_RANGE", "OD_CCLK"):
                section = line[:-1]
                continue
            if section in ("OD_SCLK", "OD_MCLK"):
                match = re.match(r"^(\d+):\s*(-?\d+)\s*mhz", line, re.I)
                if match:
                    key = "sclk" if section == "OD_SCLK" else "mclk"
                    data[key][int(match.group(1))] = int(match.group(2))
            elif section == "OD_VDDGFX_OFFSET":
                match = re.match(r"^(-?\d+)\s*mv", line, re.I)
                if match:
                    data["offset"] = int(match.group(1))
            elif section == "OD_RANGE":
                match = re.match(
                    r"^(SCLK|MCLK|FCLK|VDDGFX_OFFSET|CCLK)\s*:\s*(.*)$",
                    line, re.I)
                if match:
                    nums = re.findall(r"-?\d+", match.group(2))
                    if len(nums) >= 2:
                        data["range"][match.group(1).upper()] = (
                            int(nums[0]), int(nums[1]))
        return data

    def power_cap_paths(self):
        if not self.hwmon:
            return {}
        return {
            "cap": os.path.join(self.hwmon, "power1_cap"),
            "min": os.path.join(self.hwmon, "power1_cap_min"),
            "max": os.path.join(self.hwmon, "power1_cap_max"),
        }


def detect_cards():
    cards = []
    for path in sorted(glob.glob("/sys/class/drm/card[0-9]*")):
        if not re.search(r"/card\d+$", path):
            continue
        dev = os.path.join(path, "device")
        if not os.path.exists(os.path.join(dev, "pp_table")):
            continue
        vendor = read_text(os.path.join(dev, "vendor")).strip().lower()
        if vendor not in ("", "0x1002", "1002"):
            continue
        cards.append(Card(path))
    return cards


def overdrive_enabled():
    mask_text = read_text("/sys/module/amdgpu/parameters/ppfeaturemask",
                          "").strip()
    try:
        mask = int(mask_text, 0)
    except ValueError:
        return None
    return bool(mask & OD_FEATURE_BIT)


# --------------------------------------------------------------------------
# table parameter definitions
# --------------------------------------------------------------------------
def power_recommendation(label, unit):
    """Return a short, relevant undervolt/power-saving recommendation."""
    text = label.lower()
    if "shutdown" in text:
        return ("Power tip: do not lower this just to save power; it is a "
                "safety cutoff.")
    if "tdp" in text:
        return ""
    if unit == "mV" or "voltage" in text or "vmin" in text:
        return ("Undervolt tip: lower it in 10-25 mV steps and stress-test; "
                "too low causes instability. Less voltage means less power "
                "and heat at the same clock.")
    if "clock" in text or unit == "MHz":
        return ("Power-saving tip: cap it 5-10 % below stock; this cuts "
                "power with the clock. Test performance and stability.")
    if unit == "A":
        return ("Power-saving tip: lower it 5-10 % to cap current and power; "
                "too low throttles or causes instability.")
    if "fan" in text or "pwm" in text or unit == "rpm":
        return ("Power tip: fan changes save only a little power; use them "
                "for noise. For real savings, lower voltage or current.")
    if unit == "\u00b0C":
        return ("Power-saving tip: lowering the limit makes the card throttle "
                "sooner, cutting power/heat at a performance cost. Keep a "
                "safe margin; do not go below ~80 \u00b0C.")
    if unit == "W":
        return ("Power-saving tip: a lower watt cap saves power; keep enough "
                "headroom for stability and cooling.")
    if unit == "%":
        return ("Power-saving tip: lower the allowance to cap power/heat at a "
                "small performance cost.")
    return ""


class Param:
    """One editable PowerPlay table value.

    scale = raw units per displayed unit (4 for the Q2 voltage fields).
    lo/hi are display-unit sanity limits, not hardware limits.
    """

    def __init__(self, path, label, unit, description, lo, hi, step=1,
                 scale=1, decimals=0):
        self.path = path
        self.label = label
        self.unit = unit
        self.description = description
        self.lo = lo
        self.hi = hi
        self.step = step
        self.scale = scale
        self.decimals = decimals


def _core_voltage_params(prefix="smc_pptable", with_vmin=True):
    """Max/min clamps used by Navi 1x, Navi 2x and Vega 20 tables."""
    params = [
        Param(f"{prefix}/MaxVoltageGfx", "Max GPU core voltage", "mV",
              "Upper limit of the GPU core (VDDGFX) voltage. Stored in the "
              "table in 0.25 mV steps (Q2), shown here in mV. The SMU usually "
              "derives voltage from its own AVFS curve, so this mostly acts "
              "as a ceiling. This table clamp is the voltage control "
              "available here; the SMU may ignore it.",
              400, 1400, 5, scale=4, decimals=1),
        Param(f"{prefix}/MinVoltageGfx", "Min GPU core voltage", "mV",
              "Floor for the GPU core voltage. Raising it costs power at "
              "idle; lowering it usually has no effect because firmware "
              "enforces its own minimum.",
              400, 1400, 5, scale=4, decimals=1),
        Param(f"{prefix}/MaxVoltageSoc", "Max SoC voltage", "mV",
              "Upper limit for the SoC rail (cache, display and media "
              "blocks). Not usually a true setpoint - the SoC voltage "
              "follows its own firmware curve.",
              400, 1400, 5, scale=4, decimals=1),
        Param(f"{prefix}/MinVoltageSoc", "Min SoC voltage", "mV",
              "Floor for the SoC voltage. Rarely honoured at runtime.",
              400, 1400, 5, scale=4, decimals=1),
    ]
    if with_vmin:
        params += [
            Param(f"{prefix}/VDDGFX_Vmin_HiTemp",
                  "GFX Vmin at high temp", "mV",
                  "Minimum voltage the controller should maintain when the "
                  "GPU is hot (AVFS temperature compensation). 0 means 'not "
                  "used', which is normal on retail cards.",
                  0, 1400, 5, scale=4, decimals=1),
            Param(f"{prefix}/VDDSOC_Vmin_HiTemp",
                  "SoC Vmin at high temp", "mV",
                  "Same as above, for the SoC rail.",
                  0, 1400, 5, scale=4, decimals=1),
        ]
    return params


def _navi3x_voltage_params(prefix):
    """SMU 13/14 expose Default/Boost max voltage instead of Min/MaxVoltage*."""
    return [
        Param(f"{prefix}/DefaultMaxVoltage/0",
              "Default max GPU core voltage", "mV",
              "Maximum core voltage the SMU uses when the FIT controller is "
              "disabled. Stored as Q2 (0.25 mV steps). This table clamp is "
              "the voltage control available here; the SMU may ignore it.",
              400, 1400, 5, scale=4, decimals=1),
        Param(f"{prefix}/BoostMaxVoltage/0",
              "Boost max GPU core voltage", "mV",
              "Maximum core voltage when the FIT controller is enabled. "
              "Raising it can increase boost clocks and heat; lowering it may "
              "reduce performance. Q2 fixed point.",
              400, 1400, 5, scale=4, decimals=1),
    ]


def _power_params(prefix="smc_pptable", gen="Navi", tdc="array",
                  temp="TemperatureLimit/0", high_end=False):
    """Build power/TDC/temperature fields for a table generation."""
    hi = 1500 if high_end else 600
    params = [
        Param(f"{prefix}/SocketPowerLimitAc/0", "Board power limit (AC)", "W",
              "The card's total board power (TBP) cap used on AC power. "
              "Raising it allows longer boosts; lowering it saves power and "
              "heat. This is the field UPP/MPT are commonly used for.",
              30, hi, 5),
        Param(f"{prefix}/SocketPowerLimitDc/0", "Board power limit (DC)", "W",
              "Power cap used on DC/battery power. Desktop cards normally use "
              "the AC value, so leave this alone unless you know it matters.",
              30, hi, 5),
    ]
    if tdc == "array":
        params += [
            Param(f"{prefix}/TdcLimit/0", "GPU core current limit (TDC)", "A",
                  "Maximum current the firmware allows the GPU core VRM to "
                  "deliver. Raising it can trip VRM protection; keep it near "
                  "stock.",
                  10, 600, 5),
            Param(f"{prefix}/TdcLimit/1", "SoC current limit (TDC)", "A",
                  "Same current limit for the SoC rail.",
                  10, 600, 5),
        ]
    elif tdc == "split":
        params += [
            Param(f"{prefix}/TdcLimitGfx", "GPU core current limit (TDC)", "A",
                  "Maximum current for the GPU core VRM. Keep near stock.",
                  10, 600, 5),
            Param(f"{prefix}/TdcLimitSoc", "SoC current limit (TDC)", "A",
                  "Maximum current for the SoC VRM. Keep near stock.",
                  10, 600, 5),
        ]
    elif tdc == "vr":
        params += [
            Param(f"{prefix}/VrTdcLimit/0", "GPU core VR current limit", "A",
                  "Voltage-regulator current ceiling for the GPU core. "
                  "Raising it can trip VRM protection; lowering it throttles.",
                  10, 600, 5),
            Param(f"{prefix}/VrTdcLimit/1", "SoC VR current limit", "A",
                  "Voltage-regulator current ceiling for the SoC rail.",
                  10, 600, 5),
        ]
    params.append(
        Param(f"{prefix}/{temp}", "Edge temperature limit", "°C",
              "Temperature (edge sensor) at which firmware starts throttling. "
              "The table stores whole °C. The driver still enforces its own "
              "hotspot/junction limit (typically 110 °C) on top of this.",
              50, 125, 1))
    return params


def _vega20_power_params(prefix="smcPPTable"):
    """Vega 20 uses scalar power/TDC fields, not the Navi-style arrays."""
    return [
        Param(f"{prefix}/SocketPowerLimitAc0", "Board power limit (AC)", "W",
              "Total board power cap for AC operation. The Vega 20 table has "
              "four scalar AC limits; this is the first one.",
              30, 600, 5),
        Param(f"{prefix}/SocketPowerLimitDc", "Board power limit (DC)", "W",
              "Power cap used on DC/battery power. Usually left alone on a "
              "desktop card.",
              30, 600, 5),
        Param(f"{prefix}/TdcLimitGfx", "GPU core current limit (TDC)", "A",
              "Maximum current for the GPU core VRM. Keep near stock.",
              10, 600, 5),
        Param(f"{prefix}/TdcLimitSoc", "SoC current limit (TDC)", "A",
              "Maximum current for the SoC VRM. Keep near stock.",
              10, 600, 5),
        Param(f"{prefix}/TedgeLimit", "Edge temperature limit", "°C",
              "Temperature (edge sensor) at which firmware starts throttling. "
              "The driver still enforces its own hotspot limit.",
              50, 125, 1),
    ]


def _fan_params(prefix="smc_pptable", index=None, gen="this GPU"):
    """Fan fields. Navi 3x/4x store one value per temperature sensor.

    Index 0 of those arrays is a disabled placeholder on real tables; index 1
    is the active edge sensor, so that is the one exposed here.
    """
    suffix = f"/{index}" if index is not None else ""
    sensor = f" (sensor {index + 1})" if index is not None else ""
    return [
        Param(f"{prefix}/FanStartTemp{suffix}", "Fan start temperature" +
              sensor, "°C",
              "Temperature at which the zero-RPM fan turns on.",
              20, 100, 1),
        Param(f"{prefix}/FanStopTemp{suffix}", "Fan stop temperature" +
              sensor, "°C",
              "Temperature at which the fan may return to 0 RPM (hysteresis).",
              20, 100, 1),
        Param(f"{prefix}/FanTargetTemperature{suffix}",
              "Fan target temperature" + sensor, "°C",
              "Temperature the fan control loop aims for. Lower = louder and "
              f"cooler. The amdgpu hwmon fan curve usually takes priority on "
              f"{gen}.",
              30, 100, 1),
        Param(f"{prefix}/FanMaximumRpm", "Maximum fan RPM", "rpm",
              "Upper RPM limit the firmware may request. Lower it for noise "
              "at the cost of cooling headroom. 0 usually means 'no limit'.",
              0, 6000, 50),
    ]


DPM_TIPS = {
    "mvdd": ("Undervolt tip: lower it 10-20 mV at a time and run a memory "
             "test; too low silently corrupts data. Saves memory power, "
             "usually a few watts."),
    "vddci": ("Undervolt tip: lower it 10-20 mV at a time; too low causes "
              "artifacts or memory errors. Saves a little memory-controller "
              "power."),
    "freq": ("Power-saving tip: lowering the top states cuts VRAM/SoC power; "
             "the highest state matters most under load."),
}


def _dpm_specs(prefix, mvdd=None, vddci=None, vddci_label="VDDCI voltage",
               vddci_help=None, gen="Navi 2x", mvdd_label="MVDD voltage"):
    """Build the per-state memory table fields shown in the DPM group."""
    specs = []
    if mvdd:
        specs.append(
            ("mvdd", f"{prefix}/{mvdd}/{{}}", mvdd_label, "mV", 4, 1,
             500, 1600, 10,
             "Memory chip supply voltage for this state, stored as Q2 "
             "(0.25 mV) in the table. On many boards the physical rail is set "
             "by a VRM divider, so a lower table value may not reach it. "
             + DPM_TIPS["mvdd"]))
    if vddci:
        specs.append(
            ("vddci", f"{prefix}/{vddci}/{{}}", vddci_label, "mV", 4, 1,
             400, 1400, 10,
             (vddci_help or
              "Memory-controller IO voltage for this state. The board VRM "
              "regulates the real value; too low causes memory errors, "
              "artifacts or a corrupted desktop.") + " " +
             DPM_TIPS["vddci"]))
    specs.append(
        ("freq", f"{prefix}/FreqTableUclk/{{}}", "Clock frequency", "MHz",
         1, 0, 0, 4000, 10,
         "Memory clock for this DPM state, in MHz (same unit as OD_MCLK). "
         f"On {gen}, state 0 is idle and the highest state is the top memory "
         "clock. Keep all states at or below the card's rated memory speed. "
         + DPM_TIPS["freq"]))
    return specs


# ---- older generations (offset based PowerPlay layouts) ------------------
def _polaris_power_params():
    return [
        Param("PowerTuneTable/TDP", "Board power cap (TDP)", "W",
              "The card's total board power target. Lowering it reduces heat "
              "and performance; raising it lets the card boost longer. UPP "
              "writes it into the legacy PowerTune table.",
              30, 600, 5),
        Param("PowerTuneTable/MaximumPowerDeliveryLimit",
              "Maximum power delivery limit", "W",
              "Absolute power ceiling the firmware allows. Keep it close to "
              "the TDP unless you have cooling headroom for more.",
              30, 600, 5),
        Param("PowerTuneTable/TDC", "GPU core current limit (TDC)", "A",
              "Current ceiling for the GPU core VRM. Raising it can trip VRM "
              "protection; keep it near stock.", 10, 600, 5),
        Param("PowerTuneTable/TjMax", "Junction temperature limit", "°C",
              "Junction (hotspot) temperature at which the card throttles. "
              "Do not raise it; lower it only if you want extra safety.",
              60, 120, 1),
        Param("PowerTuneTable/SoftwareShutdownTemp",
              "Software shutdown temperature", "°C",
              "Temperature at which the driver shuts the GPU down. Keep it "
              "below the physical junction limit.", 70, 130, 1),
        Param("PowerControlLimit", "Power limit allowance", "%",
              "Legacy Polaris power slider, expressed as a percentage above "
              "the board TDP. 50 means '+50 % is allowed'. It is not a watt "
              "value; use the TDP row for an absolute cap.",
              0, 100, 1),
        Param("MaxODEngineClock", "Maximum core clock limit", "MHz",
              "The highest core clock the OverDrive interface may request. "
              "The table stores 10 kHz units; the GUI converts to MHz.",
              300, 3000, 10, scale=100),
        Param("MaxODMemoryClock", "Maximum memory clock limit", "MHz",
              "The highest memory clock the OverDrive interface may request "
              "(10 kHz units in the table).", 300, 3000, 10, scale=100),
    ]


def _polaris_fan_params():
    return [
        Param("FanTable/TargetTemperature", "Fan target temperature", "°C",
              "Temperature the legacy fan control loop aims for. Lower is "
              "cooler and louder.", 30, 100, 1),
        Param("FanTable/FanStartTemperature", "Fan start temperature", "°C",
              "Temperature at which the zero-RPM fan turns on.",
              0, 100, 1),
        Param("FanTable/FanStopTemperature", "Fan stop temperature", "°C",
              "Temperature at which the fan may return to 0 RPM.",
              0, 100, 1),
        Param("FanTable/FanRPMMax", "Maximum fan RPM", "rpm",
              "Upper RPM limit the firmware may request. Lower it for less "
              "noise at the cost of cooling headroom.",
              0, 6000, 50),
        Param("FanTable/FanPWMMax", "Maximum fan PWM", "%",
              "Upper PWM duty cycle. 100 % is the full fan speed.",
              0, 100, 1),
        Param("FanTable/MinimumPWMLimit", "Minimum fan PWM", "%",
              "Lowest PWM duty cycle the controller may use.",
              0, 100, 1),
        Param("FanTable/EnableZeroRPM", "Zero-RPM fan mode", "0/1",
              "1 lets the fan stop completely at low temperature; 0 keeps it "
              "spinning. Only enable it if the card supports fan stop.",
              0, 1, 1),
    ]


def _vega10_power_params():
    return [
        Param("PowerTuneTable/SocketPowerLimit", "Board power limit", "W",
              "Total board power cap. Raising it allows longer boosts; "
              "lowering it saves power and heat.", 30, 600, 5),
        Param("PowerTuneTable/BatteryPowerLimit", "Board power limit (DC)", "W",
              "Power cap used on DC/battery power. Desktop cards normally use "
              "the socket value.", 30, 600, 5),
        Param("PowerTuneTable/SmallPowerLimit", "Low-power limit", "W",
              "Power cap used in the low-power/ULV state.", 30, 600, 5),
        Param("PowerTuneTable/TdcLimit", "GPU core current limit (TDC)", "A",
              "Current ceiling for the GPU core VRM. Keep it near stock.",
              10, 600, 5),
        Param("PowerTuneTable/TemperatureLimitHotSpot",
              "Hotspot temperature limit", "°C",
              "Hotspot temperature at which the card throttles. Do not raise "
              "it above the stock value.", 60, 120, 1),
        Param("PowerTuneTable/TemperatureLimitTedge",
              "Edge temperature limit", "°C",
              "Edge-sensor temperature at which the firmware throttles.",
              50, 110, 1),
        Param("PowerTuneTable/TemperatureLimitHBM",
              "HBM temperature limit", "°C",
              "Memory (HBM2) temperature limit used by the Vega 10 firmware.",
              50, 110, 1),
        Param("PowerTuneTable/SoftwareShutdownTemp",
              "Software shutdown temperature", "°C",
              "Temperature at which the driver shuts the GPU down.",
              70, 130, 1),
        Param("MaxODEngineClock", "Maximum core clock limit", "MHz",
              "Highest core clock the OverDrive interface may request "
              "(10 kHz units in the table).", 300, 3000, 10, scale=100),
        Param("MaxODMemoryClock", "Maximum memory clock limit", "MHz",
              "Highest HBM clock the OverDrive interface may request "
              "(10 kHz units in the table).", 300, 3000, 10, scale=100),
    ]


def _vega10_fan_params():
    return [
        Param("FanTable/TargetTemperature", "Fan target temperature", "°C",
              "Temperature the fan control loop aims for.", 30, 100, 1),
        Param("FanTable/FanStartTemperature", "Fan start temperature", "°C",
              "Temperature at which the fan starts. 0 means firmware default.",
              0, 100, 1),
        Param("FanTable/FanStopTemperature", "Fan stop temperature", "°C",
              "Temperature at which the fan may stop. 0 means firmware "
              "default.", 0, 100, 1),
        Param("FanTable/MinimumPWMLimit", "Minimum fan PWM", "%",
              "Lowest PWM duty cycle the controller may use.",
              0, 100, 1),
        Param("FanTable/EnableZeroRPM", "Zero-RPM fan mode", "0/1",
              "1 lets the fan stop at low temperature; 0 keeps it spinning.",
              0, 1, 1),
    ]


def _arcturus_power_params():
    return [
        Param("smc_pptable/SocketPowerLimitAc/0", "Board power limit (AC)", "W",
              "Total board power cap used on AC power. MI100 is a compute "
              "card; raise this only with server-grade cooling.",
              30, 1500, 5),
        Param("smc_pptable/SocketPowerLimitAc/1",
              "Board power limit (AC, second profile)", "W",
              "Second AC power profile stored by the Arcturus firmware.",
              30, 1500, 5),
        Param("smc_pptable/TdcLimitGfx", "GPU core current limit (TDC)", "A",
              "Current ceiling for the GPU core VRM. Keep it near stock.",
              10, 600, 5),
        Param("smc_pptable/TdcLimitSoc", "SoC current limit (TDC)", "A",
              "Current ceiling for the SoC/HBM rail.", 10, 600, 5),
        Param("smc_pptable/TedgeLimit", "Edge temperature limit", "°C",
              "Edge-sensor temperature at which firmware starts throttling.",
              50, 125, 1),
        Param("smc_pptable/ThotspotLimit", "Hotspot temperature limit", "°C",
              "Hotspot temperature limit. Do not raise it.",
              50, 125, 1),
        Param("smc_pptable/TmemLimit", "HBM temperature limit", "°C",
              "Memory temperature limit used by the firmware.",
              50, 125, 1),
    ]


def _arcturus_voltage_params():
    return [
        Param("smc_pptable/MinVoltageGfx", "Min GPU core voltage", "mV",
              "Lower core-voltage clamp. Stored as Q2 (0.25 mV steps); the GUI "
              "shows mV. Firmware normally enforces its own minimum too.",
              400, 1400, 5, scale=4, decimals=1),
        Param("smc_pptable/MaxVoltageGfx", "Max GPU core voltage", "mV",
              "Upper core-voltage clamp. This is a ceiling around the AVFS "
              "curve, not a direct setpoint.", 400, 1400, 5, scale=4,
              decimals=1),
        Param("smc_pptable/MinVoltageSoc", "Min SoC voltage", "mV",
              "Lower clamp for the SoC rail (HBM/IO).", 400, 1400, 5,
              scale=4, decimals=1),
        Param("smc_pptable/MaxVoltageSoc", "Max SoC voltage", "mV",
              "Upper clamp for the SoC rail (HBM/IO).", 400, 1400, 5,
              scale=4, decimals=1),
    ]


# ---- per-generation table maps -------------------------------------------
class TableMap:
    """The table controls that make sense for one PowerPlay generation."""

    def __init__(self, key, label, voltage, power, fan, dpm_states=(),
                 dpm_fields=(), voltage_note="", power_note="", fan_note="",
                 dpm_intro="", dpm_note="", note=""):
        self.key = key
        self.label = label
        self.voltage = list(voltage)
        self.power = list(power)
        self.fan = list(fan)
        self.dpm_states = tuple(dpm_states)
        self.dpm_fields = list(dpm_fields)
        self.voltage_note = voltage_note
        self.power_note = power_note
        self.fan_note = fan_note
        self.dpm_intro = dpm_intro
        self.dpm_note = dpm_note
        self.note = note

    @property
    def params(self):
        return self.voltage + self.power + self.fan

    @property
    def supported(self):
        return bool(self.params or self.dpm_fields)


NAVI_VOLTAGE_NOTE = (
    "On RDNA these values are sent to the SMU but are largely ignored: the "
    "firmware runs its own AVFS voltage curve. Undervolting tip: lower the "
    "core and SoC clamps in 10-25 mV steps and stress-test; use the per-state "
    "MVDD/VDDCI fields for the memory rails. If the firmware ignores a field, "
    "the change will have no effect.")
NAVI_POWER_NOTE = (
    "Power and TDC limits are the table fields that usually work. The driver "
    "still enforces its own safety limits. Undervolting lowers power without "
    "cutting the clock cap; TDC changes are a separate current ceiling.")
NAVI_FAN_NOTE = (
    "The amdgpu driver manages the fan through hwmon and usually overrides "
    "the table on RDNA 2/3. These values are only reliably used by firmware "
    "on some board designs. Fan changes save only a little power; use them "
    "for noise.")
NAVI_DPM_NOTE = (
    "Warning: lowering the memory voltages too far can silently corrupt data "
    "(artifacts, memtest errors, even filesystem damage). Undervolt tip: "
    "lower MVDD and VDDCI/VDDIO in 10-20 mV steps and run a memory test after "
    "each change; raise the value back if it fails. Power tip: lowering the "
    "top clock states cuts VRAM/SoC power. Firmware may ignore these "
    "requests entirely, which is normal on RDNA.")

NAVI2X_MAP = TableMap(
    "navi2x", "Navi 2x (RX 6000 / RDNA 2)",
    _core_voltage_params(), _power_params(), _fan_params(),
    dpm_states=(0, 1, 2, 3),
    dpm_fields=_dpm_specs("smc_pptable", "MemMvddVoltage",
                          "MemVddciVoltage", gen="Navi 2x"),
    voltage_note=NAVI_VOLTAGE_NOTE, power_note=NAVI_POWER_NOTE,
    fan_note=NAVI_FAN_NOTE, dpm_note=NAVI_DPM_NOTE)

NAVI1X_MAP = TableMap(
    "navi1x", "Navi 1x (RX 5000 / RDNA 1)",
    _core_voltage_params(with_vmin=True),
    _power_params(tdc="split", temp="TedgeLimit"),
    _fan_params(),
    dpm_states=(0, 1, 2, 3),
    dpm_fields=_dpm_specs("smc_pptable", "MemMvddVoltage",
                          "MemVddciVoltage", gen="Navi 1x"),
    voltage_note=NAVI_VOLTAGE_NOTE, power_note=NAVI_POWER_NOTE,
    fan_note=NAVI_FAN_NOTE, dpm_note=NAVI_DPM_NOTE)

NAVI3X_MAP = TableMap(
    "navi3x", "Navi 3x (RX 7000 / RDNA 3)",
    _navi3x_voltage_params("smc_pptable/SkuTable"),
    _power_params("smc_pptable/SkuTable", tdc="vr", high_end=True),
    _fan_params("smc_pptable/SkuTable", index=1, gen="RDNA 3"),
    dpm_states=(0, 1, 2, 3),
    dpm_fields=_dpm_specs(
        "smc_pptable/SkuTable", "MemVmempVoltage", "MemVddioVoltage",
        vddci_label="VDDIO voltage",
        vddci_help="Memory-controller IO voltage for this state (called "
                   "VDDIO on RDNA 3). The board VRM regulates the real value; "
                   "too low causes memory errors or artifacts.",
        gen="Navi 3x", mvdd_label="VMEMP voltage"),
    voltage_note=(
        "RDNA 3 uses DefaultMaxVoltage/BoostMaxVoltage (Q2 mV) instead of the "
        "Min/MaxVoltageGfx pair. These are firmware limits, not a direct "
        "setpoint. Undervolt tip: lower these limits in 10-25 mV steps and "
        "stress-test."),
    power_note=(
        "Navi 3x has per-rail VR TDC limits rather than a single TdcLimit "
        "array. Power/TDC changes are experimental because recent firmware "
        "and signed-table checks may reject modified tables. Undervolting "
        "first keeps more performance at the same power limit."),
    fan_note=NAVI_FAN_NOTE, dpm_note=NAVI_DPM_NOTE)

NAVI4X_MAP = TableMap(
    "navi4x", "Navi 4x (RX 9000 / RDNA 4)",
    _navi3x_voltage_params("smc_pptable/SkuTable"),
    _power_params("smc_pptable/CustomSkuTable", tdc="vr", high_end=True),
    _fan_params("smc_pptable/CustomSkuTable", index=1, gen="RDNA 4"),
    dpm_states=(0, 1, 2, 3, 4, 5),
    dpm_fields=_dpm_specs(
        "smc_pptable/SkuTable", "MemVmempVoltage", "MemVddioVoltage",
        vddci_label="VDDIO voltage",
        vddci_help="Memory-controller IO voltage for this state (VDDIO on "
                   "RDNA 4). Too low causes memory errors or artifacts.",
        gen="Navi 4x", mvdd_label="VMEMP voltage"),
    voltage_note=(
        "RDNA 4 exposes DefaultMaxVoltage/BoostMaxVoltage (Q2 mV). These are "
        "firmware limits. Undervolt tip: lower them in 10-25 mV steps and "
        "stress-test."),
    power_note=(
        "On Navi 4x the power/TDC/fan values live in the CustomSku table. "
        "Table editing is experimental and may be rejected by signed-table "
        "checks on some firmware versions. Undervolting first keeps more "
        "performance at the same power limit."),
    fan_note=NAVI_FAN_NOTE, dpm_note=NAVI_DPM_NOTE)

VEGA20_MAP = TableMap(
    "vega20", "Vega 20 (Radeon VII)",
    _core_voltage_params("smcPPTable", with_vmin=False),
    _vega20_power_params("smcPPTable"),
    _fan_params("smcPPTable"),
    dpm_states=(0, 1, 2, 3),
    dpm_fields=_dpm_specs("smcPPTable", gen="Vega 20"),
    voltage_note=NAVI_VOLTAGE_NOTE,
    power_note=NAVI_POWER_NOTE, fan_note=NAVI_FAN_NOTE,
    dpm_note=("Per-state memory voltage is not mapped on Vega 20 - only the "
              "UCLK clock table is exposed here. Test memory stability after "
              "changing it."))

VEGA10_MAP = TableMap(
    "vega10", "Vega 10 (RX Vega 56/64)",
    [], _vega10_power_params(), _vega10_fan_params(),
    voltage_note=(
        "Vega 10 stores core and memory voltages as lookup-table indexes, "
        "not as direct mV values. The GUI does not expose them because a raw "
        "index change is ambiguous and can select the wrong voltage. If the "
        "driver exposes a voltage curve, use its documented control; "
        "otherwise leave the voltage at stock."),
    power_note=(
        "These are the legacy PowerTune scalar fields. Power and temperature "
        "limits usually work; the clock ceilings only cap what OverDrive may "
        "request."),
    fan_note=(
        "Vega 10 fan fields are used by the legacy firmware fan controller. "
        "The amdgpu hwmon fan curve may override them."),
    note="")

POLARIS_MAP = TableMap(
    "polaris", "Polaris (RX 400/500)",
    [], _polaris_power_params(), _polaris_fan_params(),
    voltage_note=(
        "Polaris core/memory voltages live in the VDDC lookup table and are "
        "addressed by index, not by a direct mV field. They are not mapped "
        "here; if the driver exposes a voltage control, use that instead. "
        "Otherwise leave the voltage at stock."),
    power_note=(
        "Polaris power limits are the legacy PowerTune TDP/TDC values plus "
        "the percentage power-limit allowance. Raising them is safe only "
        "with enough cooling and VRM headroom."),
    fan_note=(
        "The legacy fan table controls start/stop behaviour and the maximum "
        "RPM/PWM. The driver may still take over once amdgpu is loaded."),
    note="")

ARCTURUS_MAP = TableMap(
    "arcturus", "Arcturus (MI100)",
    _arcturus_voltage_params(), _arcturus_power_params(), [],
    voltage_note=(
        "Arcturus exposes voltage clamps in the SMU table (Q2, 0.25 mV "
        "steps). They are limits around the firmware curve, not a direct "
        "setpoint. Undervolt tip: lower the GFX/SoC clamps in 10-25 mV steps "
        "and stress-test."),
    power_note=(
        "MI100 is a data-centre compute card. Power, TDC and temperature "
        "limits are enforced by the SMU and by the platform; change them "
        "only if you understand the cooling and power delivery limits."),
    fan_note=(
        "MI100 has no fan table in the soft PowerPlay table; fan control is "
        "platform specific."),
    note="")

UNKNOWN_MAP = TableMap(
    "unknown", "Unknown/unmapped PowerPlay table", [], [], [], note=(
        "UPP recognises this table version but the GUI has no field map for "
        "it. You can still view the raw dump, save a copy, or use UPP's "
        "command line with the path names shown in the dump."))

TABLE_MAPS = {
    "navi1x": NAVI1X_MAP,
    "navi2x": NAVI2X_MAP,
    "navi3x": NAVI3X_MAP,
    "navi4x": NAVI4X_MAP,
    "vega20": VEGA20_MAP,
    "vega10": VEGA10_MAP,
    "polaris": POLARIS_MAP,
    "arcturus": ARCTURUS_MAP,
    "unknown": UNKNOWN_MAP,
}

FAMILY_BY_REVISION = {
    (7, 1): "polaris",
    (8, 1): "vega10",
    (11, 0): "vega20",
    (12, 0): "navi1x",
    (13, 0): "arcturus",
    (14, 0): "navi1x",
    (15, 0): "navi2x",
    (16, 0): "navi2x",
    (18, 0): "navi2x",
    (19, 0): "navi2x",
    (20, 0): "navi3x",
    (21, 0): "navi3x",
    (22, 0): "navi3x",
    (23, 0): "navi4x",
}


def detect_table_family(data):
    """Return (profile, info) from the first four bytes of a PP table."""
    info = {"format": None, "content": None, "size": len(data),
            "key": "unknown"}
    if len(data) >= 4:
        size, frev, crev = struct.unpack_from("<HBB", data, 0)
        info.update(format=frev, content=crev, size=size)
        info["key"] = FAMILY_BY_REVISION.get((frev, crev), "unknown")
    return TABLE_MAPS.get(info["key"], UNKNOWN_MAP), info


# Kept for compatibility with older scripts/tests; the live UI uses the
# per-card table map selected from the table header.
TableProfile = TableMap
PROFILES = TABLE_MAPS
NAVI1X_PROFILE = NAVI1X_MAP
NAVI2X_PROFILE = NAVI2X_MAP
NAVI3X_PROFILE = NAVI3X_MAP
NAVI4X_PROFILE = NAVI4X_MAP
VEGA20_PROFILE = VEGA20_MAP
VEGA10_PROFILE = VEGA10_MAP
POLARIS_PROFILE = POLARIS_MAP
ARCTURUS_PROFILE = ARCTURUS_MAP
UNKNOWN_PROFILE = UNKNOWN_MAP
VOLTAGE_PARAMS = NAVI2X_MAP.voltage
POWER_PARAMS = NAVI2X_MAP.power
FAN_PARAMS = NAVI2X_MAP.fan
ALL_PARAMS = NAVI2X_MAP.params
VRAM_DPM_STATES = NAVI2X_MAP.dpm_states
VRAM_DPM_FIELDS = NAVI2X_MAP.dpm_fields


# --------------------------------------------------------------------------
# widgets
# --------------------------------------------------------------------------
class NumberRow(QWidget):
    """A labelled numeric field with a short explanation underneath."""

    def __init__(self, label, unit, description, lo, hi, step=1,
                 decimals=0, suffix_width=34, show_marker=False):
        super().__init__()
        self.decimals = decimals
        self.marker = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 2, 0, 2)
        layout.setSpacing(1)

        line = QHBoxLayout()
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(8)
        name = QLabel(label)
        name.setSizePolicy(QSizePolicy.Policy.Expanding,
                           QSizePolicy.Policy.Preferred)
        line.addWidget(name)

        self.spin = QDoubleSpinBox()
        self.spin.setRange(lo, hi)
        self.spin.setDecimals(decimals)
        self.spin.setSingleStep(step)
        self.spin.setFixedWidth(136)
        self.spin.setMinimumHeight(28)
        self.spin.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.spin.setKeyboardTracking(False)
        line.addWidget(self.spin)

        unit_label = QLabel(unit)
        unit_label.setFixedWidth(max(38, suffix_width))
        unit_label.setStyleSheet(HINT_STYLE)
        line.addWidget(unit_label)
        if show_marker:
            self.marker = QLabel("")
            self.marker.setFixedWidth(92)
            self.marker.setAlignment(Qt.AlignmentFlag.AlignRight)
            self.marker.setStyleSheet(HINT_STYLE)
            line.addWidget(self.marker)
        layout.addLayout(line)

        hint = QLabel(description)
        hint.setWordWrap(True)
        hint.setStyleSheet(HINT_STYLE)
        hint.setContentsMargins(0, 0, 0, 4)
        layout.addWidget(hint)

    def set_raw(self, raw, scale):
        self.spin.setValue(raw / scale)

    def raw(self, scale):
        return int(round(self.spin.value() * scale))

    def value_raw(self):
        return int(round(self.spin.value()))

    def set_enabled(self, enabled):
        self.spin.setEnabled(enabled)


class ParamRow(NumberRow):
    def __init__(self, param):
        # A deliberately wide range here: real values are validated on apply,
        # and clamping the spin box would silently rewrite the card's value.
        description = param.description
        recommendation = power_recommendation(param.label, param.unit)
        if recommendation:
            description = f"{description} {recommendation}"
        super().__init__(param.label, param.unit, description,
                         0, 1_000_000, param.step, param.decimals,
                         show_marker=True)
        self.param = param

    def load_raw(self, raw):
        self.set_raw(raw, self.param.scale)

    def value_raw(self):
        return self.raw(self.param.scale)

    def display(self):
        return self.spin.value()


class LogDialog(QDialog):
    def __init__(self, parent, lines):
        super().__init__(parent)
        self.setWindowTitle("Activity log")
        self.resize(780, 440)
        layout = QVBoxLayout(self)
        text = QPlainTextEdit()
        text.setReadOnly(True)
        text.setFont(QFont("Monospace", 9))
        text.setPlainText("\n".join(lines) or "(empty)")
        layout.addWidget(text)


# --------------------------------------------------------------------------
# main window
# --------------------------------------------------------------------------
class MainWindow(QMainWindow):
    def __init__(self, autostart=False, safe_mode=False):
        super().__init__()
        self.setWindowTitle(
            f"{APP_NAME} {APP_VERSION} - AMD Radeon PowerPlay editor")
        window_icon = QApplication.windowIcon()
        if window_icon.isNull():
            window_icon, _icon_path = build_app_icon()
        self.setWindowIcon(window_icon)
        self.resize(1080, 880)
        self.setMinimumSize(860, 640)
        self.tray_icon = None
        self.tray_menu = None
        self._quitting = False

        os.makedirs(BACKUP_DIR, exist_ok=True)

        self.settings = load_settings()
        self.profiles = load_profiles()
        self.autostart_mode = autostart
        self.safe_mode = safe_mode

        self.cards = []
        self.card = None
        self.upp = UppRunner()
        self.pp_file = None
        self.pp_raw = {}
        self.pp_gpu_raw = {}
        self.pp_gpu_family = None
        self.pp_rows = {}
        self.pp_markers = {}
        self.pp_spin_by_path = {}
        self.pp_scale_by_path = {}
        self.pp_loading = False
        # The old Live tab had a dedicated sensor panel; the remaining
        # per-tab strips keep their own label maps in extra_sensor_labels.
        self.sensor_labels = {}
        self.extra_sensor_labels = []
        self.sensors_expanded = False
        self.sensor_expand_controls = []
        self.dpm_fields = []
        self.dpm_tabs = None
        self.pp_profile = None
        self.pp_family_info = {}
        self.log_lines = []
        self._stock_cache = None

        self._build_ui()
        self._refresh_cards()
        self.apply_theme(self.settings.get("theme", "dark-amd"))
        self.refresh_profiles()

        self.sensor_timer = QTimer(self)
        self.sensor_timer.timeout.connect(self._poll_sensors)
        self.sensor_timer.start(1000)
        self._poll_sensors()

        if not (autostart and safe_mode):
            self._setup_tray()
        if autostart and not safe_mode:
            QTimer.singleShot(1200, self._autostart_apply_default)
        elif not autostart and not self.settings.get("welcome_shown"):
            QTimer.singleShot(600, self._show_welcome)

    # ---- UI --------------------------------------------------------------
    def _build_ui(self):
        central = QWidget()
        outer = QVBoxLayout(central)
        outer.setContentsMargins(14, 12, 14, 8)
        outer.setSpacing(8)
        self.setCentralWidget(central)

        header = QHBoxLayout()
        header.setSpacing(10)
        icon_label = QLabel()
        icon = self.windowIcon()
        if not icon.isNull():
            icon_label.setPixmap(icon.pixmap(36, 36))
        header.addWidget(icon_label)
        title = QLabel("upp-gui")
        title_font = title.font()
        title_font.setPointSizeF(title_font.pointSizeF() + 5)
        title_font.setBold(True)
        title.setFont(title_font)
        header.addWidget(title)
        subtitle = QLabel("AMD Radeon PowerPlay editor")
        subtitle.setStyleSheet(HINT_STYLE)
        header.addWidget(subtitle)
        header.addStretch(1)
        outer.addLayout(header)

        top = QHBoxLayout()
        top.addWidget(QLabel("GPU"))
        self.card_combo = QComboBox()
        self.card_combo.setMinimumWidth(480)
        self.card_combo.currentIndexChanged.connect(self._on_card_change)
        top.addWidget(self.card_combo, 1)
        rescan = QPushButton("Rescan")
        rescan.clicked.connect(self._refresh_cards)
        top.addWidget(rescan)
        top.addSpacing(10)
        top.addWidget(QLabel("Theme"))
        self.theme_combo = QComboBox()
        for key in THEME_ORDER:
            self.theme_combo.addItem(THEME_NAMES[key], key)
        index = self.theme_combo.findData(
            self.settings.get("theme", "dark-amd"))
        self.theme_combo.setCurrentIndex(max(0, index))
        self.theme_combo.currentIndexChanged.connect(self._on_theme_change)
        top.addWidget(self.theme_combo)
        outer.addLayout(top)

        self.backend_label = QLabel("UPP: " + self.upp.description)
        self.backend_label.setStyleSheet(HINT_STYLE)
        outer.addWidget(self.backend_label)

        banner = QLabel(
            "\u26a0  Changes are applied to real hardware. "
            "Undervolting/overclocking can crash or damage your card - "
            "change one thing at a time and test it.")
        banner.setWordWrap(True)
        banner.setStyleSheet("color: #c2740c; padding: 2px 0 6px 0;")
        outer.addWidget(banner)

        self.tabs = QTabWidget()
        outer.addWidget(self.tabs, 1)
        self.tabs.addTab(self._build_pp_tab(), "PowerPlay table (UPP)")
        self.tabs.addTab(self._build_profiles_tab(), "Profiles / startup")
        self.tabs.addTab(self._build_help_tab(), "Help / explanations")

        self.statusBar().showMessage("Ready")
        log_button = QPushButton("Log")
        log_button.setFlat(True)
        log_button.clicked.connect(
            lambda: LogDialog(self, self.log_lines).exec())
        self.statusBar().addPermanentWidget(log_button)

    def _setup_tray(self):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.log("System tray is not available; showing the main window.")
            return False
        icon = self.windowIcon()
        if icon.isNull():
            icon, _path = build_app_icon()
        self.tray_icon = QSystemTrayIcon(icon, self)
        self.tray_icon.setToolTip(
            "upp-gui - AMD Radeon PowerPlay (click to show or hide)")
        menu = QMenu()
        apply_action = menu.addAction("Apply default profile now")
        apply_action.triggered.connect(self._autostart_apply_default)
        menu.addSeparator()
        quit_action = menu.addAction("Quit")
        quit_action.triggered.connect(self._quit_from_tray)
        self.tray_menu = menu
        self.tray_icon.setContextMenu(menu)
        self.tray_icon.activated.connect(self._tray_activated)
        self.tray_icon.show()
        QApplication.setQuitOnLastWindowClosed(False)
        self.log("System tray icon started.")
        return True

    def _tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self._toggle_window_from_tray()
        elif reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self._show_from_tray()

    def _toggle_window_from_tray(self):
        if self.isVisible():
            self.hide()
            self._notify("upp-gui is still running in the system tray.")
        else:
            self._show_from_tray()

    def _show_from_tray(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _quit_from_tray(self):
        self._quitting = True
        self.sensor_timer.stop()
        if self.tray_icon is not None:
            self.tray_icon.hide()
        QApplication.quit()

    def _notify(self, message):
        if self.tray_icon is not None:
            self.tray_icon.showMessage(
                APP_NAME, message, QSystemTrayIcon.MessageIcon.Information,
                5000)
        self.log(message)

    def _show_welcome(self):
        if self.settings.get("welcome_shown"):
            return
        QMessageBox.information(
            self, "Welcome to upp-gui",
            "Before changing the GPU, save the current stock state as a "
            "profile and set it as the default (software boot) profile.\n\n"
            "Open the Profiles / startup tab, select 'Save current as "
            "profile...' and give it a name such as 'stock'. Select it and "
            "press 'Set as default (software boot)'. You can then return to "
            "those values, and the app has a known-good profile to fall back "
            "to.\n\n"
            "The app writes real hardware settings. Change one thing at a "
            "time and test it before changing the default profile.")
        self.settings["welcome_shown"] = True
        save_settings(self.settings)

    def _on_theme_change(self, _index=None):
        key = self.theme_combo.currentData()
        self.apply_theme(key)
        self.settings["theme"] = key
        save_settings(self.settings)

    def apply_theme(self, key):
        app = QApplication.instance()
        if app is not None:
            app.setPalette(theme_palette(key))
            app.setStyleSheet(theme_stylesheet(key))

    def _autostart_apply_default(self):
        if not self.settings.get("load_default_on_start", True):
            self.log("Autostart: applying the default profile is disabled in "
                     "the Startup settings; nothing to apply.")
            return
        name = self.settings.get("default_profile")
        if not name:
            self.log("Autostart: no default software-boot profile is "
                     "selected; nothing to apply.")
            return
        profile = self._profile_by_name(name)
        if profile is None:
            self.log(f"Autostart: saved profile '{name}' no longer exists.")
            return
        if not self._profile_matches_current(profile):
            message = (
                f"Autostart: default profile '{profile.name}' was saved for "
                "a different GPU; it was not applied.")
            self._notify(message)
            return
        self.log(f"Autostart: applying default profile '{profile.name}'.")
        self.apply_profile_to_gpu(profile, silent=True)

    def _scroll_page(self):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        inner = QWidget()
        layout = QVBoxLayout(inner)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)
        scroll.setWidget(inner)
        return scroll, layout

    def _add_note(self, layout, text, style=HINT_STYLE):
        label = QLabel(text)
        label.setWordWrap(True)
        label.setStyleSheet(style)
        layout.addWidget(label)
        return label

    def _build_sensor_strip(self, layout):
        """A compact live-sensor strip with an expandable secondary row."""
        group = QGroupBox("Live sensors (updated every second)")
        box = QVBoxLayout(group)
        box.setContentsMargins(10, 6, 10, 6)
        box.setSpacing(4)
        labels = {}

        def add_metric(row, key, caption):
            column = QVBoxLayout()
            column.setSpacing(1)
            title = QLabel(caption)
            title.setStyleSheet(HINT_STYLE + " background: transparent;")
            value = QLabel("-")
            value.setStyleSheet("background: transparent;")
            font = value.font()
            font.setBold(True)
            value.setFont(font)
            value.setMinimumWidth(78)
            column.addWidget(title)
            column.addWidget(value)
            row.addLayout(column)
            labels[key] = value

        main_row = QHBoxLayout()
        main_row.setSpacing(18)
        for key, caption in (
                ("edge", "Edge"), ("junction", "Junction"),
                ("power", "Power"), ("sclk", "Core clock"),
                ("mclk", "Memory clock")):
            add_metric(main_row, key, caption)
        main_row.addStretch(1)

        toggle = QPushButton("Collapse" if self.sensors_expanded else "Expand")
        toggle.setCheckable(True)
        toggle.setChecked(self.sensors_expanded)
        toggle.setToolTip(
            "Show VRAM temperature, fan speed, GPU voltage, VRAM usage and "
            "memory-controller busy.")
        toggle.toggled.connect(self._on_sensor_expand)
        main_row.addWidget(toggle)
        box.addLayout(main_row)

        extra = QWidget()
        extra.setStyleSheet("background: transparent;")
        extra_row = QHBoxLayout(extra)
        extra_row.setContentsMargins(0, 0, 0, 0)
        extra_row.setSpacing(18)
        for key, caption in (
                ("vram_temp", "VRAM temp"), ("fan", "Fan"),
                ("vddgfx", "GPU voltage"), ("vram_used", "VRAM used"),
                ("mem_busy", "Memory busy")):
            add_metric(extra_row, key, caption)
        extra_row.addStretch(1)
        extra.setVisible(self.sensors_expanded)
        box.addWidget(extra)

        layout.addWidget(group)
        self.extra_sensor_labels.append(labels)
        self.sensor_expand_controls.append((extra, toggle))
        return labels

    def _on_sensor_expand(self, checked):
        self.sensors_expanded = bool(checked)
        for extra, toggle in getattr(self, "sensor_expand_controls", []):
            extra.setVisible(self.sensors_expanded)
            toggle.blockSignals(True)
            toggle.setChecked(self.sensors_expanded)
            toggle.setText("Collapse" if self.sensors_expanded else "Expand")
            toggle.blockSignals(False)

    def _set_sensor_text(self, key, text):
        label = self.sensor_labels.get(key)
        if label is not None:
            label.setText(text)
        for strip in getattr(self, "extra_sensor_labels", []):
            target = strip.get(key)
            if target is not None:
                target.setText(text)

    # ---- PowerPlay tab ---------------------------------------------------
    def _build_pp_tab(self):
        container = QWidget()
        outer = QVBoxLayout(container)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(4)
        page, layout = self._scroll_page()
        strip_box = QVBoxLayout()
        strip_box.setContentsMargins(10, 8, 10, 0)
        self._build_sensor_strip(strip_box)
        outer.addLayout(strip_box)
        outer.addWidget(page, 1)

        title = QLabel("PowerPlay table (UPP)")
        font = title.font()
        font.setPointSizeF(font.pointSizeF() + 3)
        font.setBold(True)
        title.setFont(font)
        layout.addWidget(title)
        self._add_note(
            layout,
            "UPP edits the card's soft PowerPlay table. Changes are uploaded "
            "to the GPU firmware, take effect immediately and are lost on "
            "reboot (the table is re-read from the VBIOS). Undervolting tip: "
            "lower voltage fields in 10-25 mV steps and stress-test. "
            "Power-saving tip: cap core/memory clocks and current limits. "
            "The TDP field is the overall board cap, so it has no separate "
            "per-option tip.")
        toolbar = QHBoxLayout()
        reload_button = QPushButton("Reload from GPU")
        reload_button.clicked.connect(self.load_pp_from_gpu)
        toolbar.addWidget(reload_button)
        open_button = QPushButton("Open file...")
        open_button.clicked.connect(self.open_pp_file)
        toolbar.addWidget(open_button)
        save_button = QPushButton("Save copy...")
        save_button.clicked.connect(self.save_pp_file)
        toolbar.addWidget(save_button)
        dump_button = QPushButton("View raw dump")
        dump_button.clicked.connect(self.show_dump)
        toolbar.addWidget(dump_button)
        toolbar.addStretch(1)
        layout.addLayout(toolbar)

        self.pp_status = QLabel("No table loaded")
        self.pp_status.setStyleSheet(HINT_STYLE)
        self.pp_status.setWordWrap(True)
        layout.addWidget(self.pp_status)

        self.pp_applied_label = QLabel("")
        self.pp_applied_label.setWordWrap(True)
        self.pp_applied_label.setStyleSheet(HINT_STYLE)
        layout.addWidget(self.pp_applied_label)

        self.pp_note = QLabel("")
        self.pp_note.setStyleSheet(WARN_STYLE)
        self.pp_note.setWordWrap(True)
        layout.addWidget(self.pp_note)

        self.pp_groups_host = QWidget()
        self.pp_groups_layout = QVBoxLayout(self.pp_groups_host)
        self.pp_groups_layout.setContentsMargins(0, 0, 0, 0)
        self.pp_groups_layout.setSpacing(10)
        layout.addWidget(self.pp_groups_host)

        # Start with the Navi 2x layout; it is replaced from the table header
        # as soon as a table is loaded.
        self._populate_pp_profile(NAVI2X_MAP)

        actions = QHBoxLayout()
        actions.setContentsMargins(10, 0, 10, 8)
        apply_gpu = QPushButton("Apply to GPU")
        apply_gpu.clicked.connect(lambda: self.apply_pp(True))
        actions.addWidget(apply_gpu)
        apply_copy = QPushButton("Apply to copy only")
        apply_copy.clicked.connect(lambda: self.apply_pp(False))
        actions.addWidget(apply_copy)
        actions.addStretch(1)
        restore = QPushButton("Restore backup...")
        restore.clicked.connect(self.restore_backup)
        actions.addWidget(restore)
        layout.addStretch(1)
        outer.addLayout(actions)
        return container

    def _build_param_group(self, title, params, note=None):
        group = QGroupBox(title)
        box = QVBoxLayout(group)
        box.setSpacing(4)
        for param in params:
            row = ParamRow(param)
            row.set_enabled(False)
            self.pp_rows[param.path] = row
            self.pp_markers[param.path] = row.marker
            self.pp_spin_by_path[param.path] = row
            self.pp_scale_by_path[param.path] = param.scale
            row.spin.valueChanged.connect(
                lambda _value: self._refresh_pp_applied_state())
            box.addWidget(row)
        if note:
            label = QLabel("Note: " + note)
            label.setWordWrap(True)
            label.setStyleSheet(WARN_STYLE)
            box.addWidget(label)
        return group

    def _build_dpm_group(self, profile):
        group = QGroupBox("Memory (VRAM DPM)")
        box = QVBoxLayout(group)
        box.setSpacing(8)

        has_voltage = any(spec[0] != "freq" for spec in profile.dpm_fields)
        if has_voltage:
            intro_text = (
                "Per-state memory settings, the same idea as PowerUPP. Pick a "
                "DPM state: the voltages are in mV (the table stores 0.25 mV "
                "steps) and the clock is in MHz (same unit as OD_MCLK). "
                "DPM 0 is the idle state. Undervolt tips: lower MVDD and "
                "VDDCI/VDDIO in 10-20 mV steps and memory-test after each "
                "change. Power tip: lowering the top clock states cuts "
                "VRAM/SoC power.")
        else:
            intro_text = (
                "Per-state memory clock table. Pick a DPM state; the clock is "
                "in MHz (same unit as OD_MCLK). DPM 0 is the idle state. "
                "Per-state memory voltage is not mapped for this GPU. "
                "Power tip: lowering the highest clock states cuts VRAM/SoC "
                "power; keep the idle states low.")
        intro = QLabel(intro_text)
        intro.setWordWrap(True)
        intro.setStyleSheet(HINT_STYLE)
        box.addWidget(intro)

        self.dpm_tabs = QTabWidget()
        self.dpm_tabs.setDocumentMode(True)
        for state in profile.dpm_states:
            state_name = f"DPM {state}" + (" (idle)" if state == 0 else "")
            page = QWidget()
            grid = QGridLayout(page)
            grid.setContentsMargins(12, 10, 12, 10)
            grid.setHorizontalSpacing(12)
            grid.setVerticalSpacing(8)
            grid.setColumnStretch(1, 1)
            for row, spec in enumerate(profile.dpm_fields):
                (key, template, name, unit, scale, decimals, lo, hi, step,
                 help_text) = spec
                path = template.format(state)
                label = QLabel(name)
                label.setMinimumWidth(150)
                label.setToolTip(help_text)
                grid.addWidget(label, row, 0)
                spin = QDoubleSpinBox()
                spin.setRange(0, 1_000_000)
                spin.setDecimals(decimals)
                spin.setSingleStep(step)
                spin.setFixedWidth(136)
                spin.setMinimumHeight(28)
                spin.setAlignment(Qt.AlignmentFlag.AlignRight)
                spin.setKeyboardTracking(False)
                spin.setEnabled(False)
                spin.setToolTip(help_text)
                grid.addWidget(spin, row, 1)
                unit_label = QLabel(unit)
                unit_label.setFixedWidth(40)
                unit_label.setStyleSheet(HINT_STYLE)
                grid.addWidget(unit_label, row, 2)
                marker = QLabel("")
                marker.setFixedWidth(92)
                marker.setAlignment(Qt.AlignmentFlag.AlignRight)
                marker.setStyleSheet(HINT_STYLE)
                grid.addWidget(marker, row, 3)
                self.pp_markers[path] = marker
                self.pp_spin_by_path[path] = spin
                self.pp_scale_by_path[path] = scale
                spin.valueChanged.connect(
                    lambda _value: self._refresh_pp_applied_state())
                self.dpm_fields.append(
                    (path, spin, scale, decimals, lo, hi, unit,
                     f"{state_name} {name}"))
            grid.setRowStretch(len(profile.dpm_fields), 1)
            grid.setColumnStretch(1, 0)
            self.dpm_tabs.addTab(page, state_name)
        box.addWidget(self.dpm_tabs)

        note = QLabel(profile.dpm_note or NAVI_DPM_NOTE)
        note.setWordWrap(True)
        note.setStyleSheet(WARN_STYLE)
        box.addWidget(note)
        return group

    def _populate_pp_profile(self, profile):
        """Rebuild the table controls when the table generation changes."""
        if getattr(self, "pp_profile", None) is profile:
            return
        self.pp_profile = profile
        self.pp_raw = {}
        self.pp_rows = {}
        self.pp_markers = {}
        self.pp_spin_by_path = {}
        self.pp_scale_by_path = {}
        self.dpm_fields = []
        self.dpm_tabs = None

        layout = getattr(self, "pp_groups_layout", None)
        if layout is None:
            return
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

        if profile.voltage:
            layout.addWidget(self._build_param_group(
                "Voltage fields (mV)", profile.voltage,
                note=profile.voltage_note))
        if profile.dpm_fields:
            layout.addWidget(self._build_dpm_group(profile))
        if profile.power:
            layout.addWidget(self._build_param_group(
                "Power and thermal limits", profile.power,
                note=profile.power_note))
        if profile.fan:
            layout.addWidget(self._build_param_group(
                "Fan", profile.fan, note=profile.fan_note))
        if not profile.supported:
            label = QLabel(profile.note or
                           "No mapped table controls for this generation.")
            label.setWordWrap(True)
            label.setStyleSheet(WARN_STYLE)
            layout.addWidget(label)
        layout.addStretch(1)

    # ---- saved profiles / startup ---------------------------------------
    def _build_profiles_tab(self):
        container = QWidget()
        outer = QVBoxLayout(container)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(4)
        page, layout = self._scroll_page()
        outer.addWidget(page, 1)

        title = QLabel("Saved profiles and startup")
        font = title.font()
        font.setPointSizeF(font.pointSizeF() + 3)
        font.setBold(True)
        title.setFont(font)
        layout.addWidget(title)
        self._add_note(
            layout,
            "A saved profile stores a complete PowerPlay table snapshot for "
            "the GPU it was created on. Profiles are grouped by GPU; the "
            "installed card's group opens first, and profiles for other GPUs "
            "are in separate groups that cannot be loaded or applied until "
            "that GPU is installed and selected in the top bar. Select a "
            "profile and mark "
            "it as the default (software boot) to have the app apply it when "
            "it starts at login.")
        self._build_sensor_strip(layout)

        self.profile_list = QTreeWidget()
        self.profile_list.setMinimumHeight(190)
        self.profile_list.setColumnCount(2)
        self.profile_list.setHeaderHidden(True)
        self.profile_list.setRootIsDecorated(True)
        self.profile_list.setIndentation(18)
        self.profile_list.setUniformRowHeights(True)
        self.profile_list.setAllColumnsShowFocus(True)
        self.profile_list.header().setSectionResizeMode(
            0, QHeaderView.ResizeMode.ResizeToContents)
        self.profile_list.header().setStretchLastSection(True)
        self.profile_list.itemDoubleClicked.connect(
            lambda item, _column: self._activate_profile_item(item))
        layout.addWidget(self.profile_list)
        self.profile_group_note = QLabel("")
        self.profile_group_note.setWordWrap(True)
        self.profile_group_note.setStyleSheet(HINT_STYLE)
        layout.addWidget(self.profile_group_note)

        row1 = QHBoxLayout()
        load_button = QPushButton("Load into editor")
        load_button.clicked.connect(self._load_selected_profile)
        row1.addWidget(load_button)
        apply_button = QPushButton("Apply to GPU")
        apply_button.clicked.connect(self._apply_selected_profile)
        row1.addWidget(apply_button)
        save_button = QPushButton("Save current as profile...")
        save_button.clicked.connect(self._save_current_profile)
        row1.addWidget(save_button)
        update_button = QPushButton("Update selected profile...")
        update_button.clicked.connect(
            lambda: self._save_current_profile(overwrite=True))
        row1.addWidget(update_button)
        row1.addStretch(1)
        layout.addLayout(row1)

        row2 = QHBoxLayout()
        default_button = QPushButton("Set as default (software boot)")
        default_button.clicked.connect(self._set_selected_default)
        row2.addWidget(default_button)
        delete_button = QPushButton("Delete selected profile")
        delete_button.clicked.connect(self._delete_selected_profile)
        row2.addWidget(delete_button)
        restore_button = QPushButton("Restore default GPU values")
        restore_button.clicked.connect(self.restore_default_gpu)
        row2.addWidget(restore_button)
        folder_button = QPushButton("Open profiles folder")
        folder_button.clicked.connect(self._open_profiles_folder)
        row2.addWidget(folder_button)
        row2.addStretch(1)
        layout.addLayout(row2)

        startup = QGroupBox("Startup")
        startup_box = QVBoxLayout(startup)
        self.autostart_check = QCheckBox(
            "Launch upp-gui in the system tray when I log in")
        self.autostart_check.toggled.connect(self._on_autostart_toggle)
        startup_box.addWidget(self.autostart_check)
        self.load_default_check = QCheckBox(
            "When launched at login, apply the default (software boot) "
            "profile")
        self.load_default_check.toggled.connect(self._on_load_default_toggle)
        startup_box.addWidget(self.load_default_check)
        self.default_label = QLabel("")
        self.default_label.setWordWrap(True)
        self.default_label.setStyleSheet(HINT_STYLE)
        startup_box.addWidget(self.default_label)
        self.autostart_status = QLabel("")
        self.autostart_status.setWordWrap(True)
        self.autostart_status.setStyleSheet(HINT_STYLE)
        startup_box.addWidget(self.autostart_status)
        layout.addWidget(startup)

        tray = QGroupBox("System tray")
        tray_box = QVBoxLayout(tray)
        self.close_to_tray_check = QCheckBox(
            "Always close the window to the system tray instead of quitting")
        self.close_to_tray_check.setToolTip(
            "When checked, the window's close button hides upp-gui and keeps "
            "it running in the system tray. Use Quit in the tray menu to exit. "
            "When unchecked, the close button quits upp-gui.")
        self.close_to_tray_check.toggled.connect(
            self._on_close_to_tray_toggle)
        tray_box.addWidget(self.close_to_tray_check)
        self._add_note(
            tray_box,
            "Clicking the tray icon shows or hides the window. The tray "
            "menu's Quit item always exits, whether this option is checked "
            "or not. The option needs a tray icon, so it has no effect if "
            "the desktop does not provide a system tray.")
        layout.addWidget(tray)

        recovery = QGroupBox("If a software-boot profile causes trouble")
        recovery_box = QVBoxLayout(recovery)
        recovery_text = QLabel(
            "Autostart uses a normal desktop file, not a system service. If a "
            "profile ever makes the desktop unusable, switch to a text "
            "console with Ctrl+Alt+F3 (or boot into recovery mode) and run:\n\n"
            f"rm {display_path(AUTOSTART_PATH)}\n\n"
            "You can also run <code>upp-gui --safe-mode</code> (or "
            "<code>python3 upp_gui.py --safe-mode</code> from the source "
            "folder), which never applies a profile at startup. A reboot always "
            "restores the VBIOS PowerPlay defaults; the autostart file is the "
            "only thing that re-applies a saved profile.")
        recovery_text.setWordWrap(True)
        recovery_text.setTextFormat(Qt.TextFormat.RichText)
        recovery_text.setStyleSheet(HINT_STYLE)
        recovery_box.addWidget(recovery_text)
        self._add_note(
            recovery_box,
            f"To disable only the automatic profile load, edit "
            f"{SETTINGS_PATH} and set \"load_default_on_start\" to false. "
            f"Deleting that file is also safe; it resets the theme, the "
            f"default profile and the autostart preference.")
        layout.addWidget(recovery)
        layout.addStretch(1)
        return container

    def _profile_matches_current(self, profile):
        """True when a saved profile belongs to the selected GPU."""
        if not self.card:
            return True
        live_key = self._live_table_family_key()
        family = profile.family
        if (family not in ("", "unknown") and
                live_key not in ("", "unknown") and family != live_key):
            return False
        slot = card_slot(self.card)
        if profile.card_slot and slot:
            return profile.card_slot == slot
        if not profile.card_slot and family not in ("", "unknown"):
            return live_key in ("", "unknown", family)
        return True

    def _profile_gpu_label(self, profile):
        """A human-readable GPU name for a saved profile."""
        if profile.card_name:
            return profile.card_name
        mapping = TABLE_MAPS.get(profile.family)
        if mapping is not None:
            return mapping.label
        return profile.family or "Unknown GPU"

    def _profile_compatible(self, profile, card):
        """Return (ok, reason) if profile can be applied to card."""
        if not card:
            return False, "No GPU selected."
        slot = card_slot(card)
        if profile.card_slot and slot and profile.card_slot != slot:
            return False, (
                f"Profile '{profile.name}' was saved for PCI slot "
                f"{profile.card_slot}, but the selected card is {slot}.")
        live_key = self._live_table_family_key()
        if (profile.family not in ("unknown", live_key) and
                profile.family in TABLE_MAPS):
            return False, (
                f"Profile '{profile.name}' was saved for {profile.family}, "
                f"but the selected GPU uses {live_key}.")
        return True, ""

    def _profile_by_name(self, name):
        for profile in self.profiles:
            if profile.name == name:
                return profile
        return None

    def _selected_name(self):
        item = self.profile_list.currentItem()
        if item is None or item.childCount():
            return None
        name = item.data(0, Qt.ItemDataRole.UserRole)
        return name if isinstance(name, str) else None

    def _activate_profile_item(self, item):
        if item is None or item.childCount():
            return
        if not isinstance(item.data(0, Qt.ItemDataRole.UserRole), str):
            return
        self.profile_list.setCurrentItem(item)
        self._load_selected_profile()

    def _selected_profile(self):
        name = self._selected_name()
        if not name:
            return None
        return self._profile_by_name(name)

    @staticmethod
    def _profile_count(count):
        return f"{count} profile" if count == 1 else f"{count} profiles"

    def refresh_profiles(self):
        if not hasattr(self, "profile_list"):
            return
        current = self._selected_name()
        first_build = not getattr(self, "_profile_tree_initialized", False)
        expanded = set()
        for index in range(self.profile_list.topLevelItemCount()):
            group = self.profile_list.topLevelItem(index)
            key = group.data(0, Qt.ItemDataRole.UserRole)
            if group.isExpanded() and key is not None:
                expanded.add(key)
        self.profile_list.clear()
        default_name = self.settings.get("default_profile")

        current_profiles = []
        other_groups = {}
        for profile in self.profiles:
            if self._profile_matches_current(profile):
                current_profiles.append(profile)
                continue
            key = (self._profile_gpu_label(profile), profile.card_slot,
                   profile.family)
            other_groups.setdefault(key, []).append(profile)

        def add_child(group, profile):
            text = profile.name
            if profile.name == default_name:
                text = "\u2605 " + text
            item = QTreeWidgetItem([text, profile.describe()])
            item.setData(0, Qt.ItemDataRole.UserRole, profile.name)
            tooltip = (
                f"Saved {profile.created}\nGPU: {profile.card_name or '?'}"
                f"\nPCI slot: {profile.card_slot or 'unknown'}"
                f"\nFamily: {profile.family}")
            item.setToolTip(0, tooltip)
            item.setToolTip(1, tooltip)
            group.addChild(item)
            return item

        def add_group(title, meta, key, is_current=False):
            group = QTreeWidgetItem([title, meta])
            group.setData(0, Qt.ItemDataRole.UserRole, key)
            group.setFlags(group.flags() & ~Qt.ItemFlag.ItemIsSelectable)
            font = group.font(0)
            font.setBold(True)
            group.setFont(0, font)
            group.setToolTip(0, title)
            group.setToolTip(1, meta)
            self.profile_list.addTopLevelItem(group)
            group.setExpanded(
                bool(first_build or is_current or key in expanded))
            return group

        installed_families = {}
        for card in self.cards:
            card_slot_name = card_slot(card)
            if not card_slot_name:
                continue
            try:
                data = read_bytes(card.pp_table)
            except OSError:
                data = None
            installed_families[card_slot_name] = (
                detect_table_family(data)[0].key
                if data and len(data) >= 64 else "unknown")
        installed_names = {card.name for card in self.cards}
        slot = card_slot(self.card) if self.card else ""
        if self.card:
            title = "Installed GPU - " + self.card.name
            meta = (slot or "slot unknown")
        else:
            title = "All saved profiles"
            meta = "current selection"
        meta += " - " + self._profile_count(len(current_profiles))
        group = add_group(title, meta, ("current",), True)

        ordered = sorted(current_profiles, key=lambda p: p.name.lower())
        for profile in ordered:
            add_child(group, profile)
        if not ordered:
            placeholder = QTreeWidgetItem(
                ["No saved profiles for this GPU",
                 "Use Save current as profile..."])
            placeholder.setFlags(
                placeholder.flags() & ~Qt.ItemFlag.ItemIsSelectable &
                ~Qt.ItemFlag.ItemIsEnabled)
            group.addChild(placeholder)

        for key in sorted(other_groups,
                          key=lambda k: (k[0].lower(), k[1], k[2])):
            label, profile_slot, profile_family = key
            members = sorted(other_groups[key], key=lambda p: p.name.lower())
            installed_family = installed_families.get(profile_slot)
            installed = bool(
                profile_slot and installed_family and
                (profile_family in ("", "unknown") or
                 installed_family in ("", "unknown") or
                 profile_family == installed_family))
            if (not installed and not profile_slot and
                    label in installed_names):
                installed = True
            if installed:
                title = "Installed GPU (not selected) - " + label
                status = "not selected"
            else:
                title = "Other GPU - " + label
                status = "not installed"
            meta = ((profile_slot or "slot unknown") + " - " +
                    self._profile_count(len(members)) + " - " + status)
            group = add_group(title, meta, key, False)
            for profile in members:
                add_child(group, profile)

        current_names = [p.name for p in ordered]
        if current in current_names:
            target = current
        elif default_name in current_names:
            target = default_name
        elif current_names:
            target = current_names[0]
        else:
            target = None
        if target is not None:
            for index in range(self.profile_list.topLevelItemCount()):
                group = self.profile_list.topLevelItem(index)
                for child_index in range(group.childCount()):
                    item = group.child(child_index)
                    if item.data(0, Qt.ItemDataRole.UserRole) == target:
                        self.profile_list.setCurrentItem(item)
                        group.setExpanded(True)
                        break
                else:
                    continue
                break

        other_count = len(self.profiles) - len(current_profiles)
        if hasattr(self, "profile_group_note"):
            if other_count == 1:
                self.profile_group_note.setText(
                    "1 profile belongs to another GPU and is kept in a "
                    "separate group. Loading or applying it requires that GPU "
                    "to be installed and selected in the top bar.")
            elif other_count:
                self.profile_group_note.setText(
                    f"{other_count} profiles belong to other GPUs and are "
                    "kept in separate groups. Loading or applying one "
                    "requires that GPU to be installed and selected in the "
                    "top bar.")
            else:
                self.profile_group_note.setText("")
        self._profile_tree_initialized = True
        self._update_startup_labels()

    def _update_startup_labels(self):
        if not hasattr(self, "autostart_check"):
            return
        installed = os.path.exists(AUTOSTART_PATH)
        self.autostart_check.blockSignals(True)
        self.autostart_check.setChecked(installed)
        self.autostart_check.blockSignals(False)
        self.load_default_check.blockSignals(True)
        self.load_default_check.setChecked(
            bool(self.settings.get("load_default_on_start", True)))
        self.load_default_check.blockSignals(False)
        self.close_to_tray_check.blockSignals(True)
        self.close_to_tray_check.setChecked(
            bool(self.settings.get("close_to_tray", True)))
        self.close_to_tray_check.blockSignals(False)
        self.autostart_status.setText(
            ("Autostart file: " + display_path(AUTOSTART_PATH))
            if installed else
            "Autostart is off. The file " + display_path(AUTOSTART_PATH) +
            " does not exist.")
        name = self.settings.get("default_profile")
        profile = self._profile_by_name(name) if name else None
        if profile is None:
            self.default_label.setText(
                "Default (software boot): " + NO_DEFAULT_LABEL +
                " - nothing is applied at login.")
        elif not self._profile_matches_current(profile):
            self.default_label.setText(
                f"Default (software boot): {profile.name} is for a different "
                "GPU and will not be applied while this card is selected.")
        else:
            self.default_label.setText(
                f"Default (software boot): {profile.name} "
                f"({profile.describe()})")

    def _load_selected_profile(self):
        name = self._selected_name()
        if not name:
            return
        profile = self._profile_by_name(name)
        if profile is None:
            return
        compatible, reason = self._profile_compatible(profile, self.card)
        if not compatible:
            QMessageBox.warning(
                self, APP_NAME,
                reason + "\n\nSelect the matching GPU in the top bar before "
                "loading this profile.")
            return
        if not profile.table:
            QMessageBox.warning(
                self, APP_NAME,
                "This profile contains no table snapshot, so it cannot be "
                "loaded into the editor.")
            return
        self._load_pp_bytes(profile.table, f"saved profile '{profile.name}'",
                            from_gpu=False)
        self.tabs.setCurrentIndex(0)

    def _apply_selected_profile(self):
        name = self._selected_name()
        if not name:
            return
        profile = self._profile_by_name(name)
        if profile is not None:
            self.apply_profile_to_gpu(profile)

    def _table_with_desired_values(self):
        if not self.pp_file:
            return None
        pairs = self._desired_pp_pairs()
        handle = tempfile.NamedTemporaryFile(
            prefix="upp-gui-save-", suffix=".pp_table", delete=False)
        try:
            handle.close()
            shutil.copyfile(self.pp_file, handle.name)
            self.upp.set_many(handle.name, pairs)
            return read_bytes(handle.name)
        finally:
            try:
                os.unlink(handle.name)
            except OSError:
                pass

    def _save_current_profile(self, overwrite=False):
        if not self.pp_file or not self.pp_profile:
            QMessageBox.information(self, APP_NAME,
                                    "Load a PowerPlay table first.")
            return
        if overwrite:
            name = self._selected_name()
            if not name:
                QMessageBox.information(
                    self, APP_NAME,
                    "Select one of your saved profiles first, then use "
                    "'Update selected profile...'.")
                return
            selected = self._profile_by_name(name)
            if (selected is not None and
                    not self._profile_matches_current(selected)):
                QMessageBox.information(
                    self, APP_NAME,
                    "That profile belongs to another GPU. Select the matching "
                    "GPU in the top bar before updating it.")
                return
        else:
            suggested = (f"{self.card.name} tune" if self.card else "My tune")
            name, ok = QInputDialog.getText(
                self, "Save profile", "Profile name:", text=suggested)
            if not ok:
                return
            name = name.strip()
            if not name:
                QMessageBox.warning(self, APP_NAME,
                                    "The profile name cannot be empty.")
                return
        existing = self._profile_by_name(name)
        if existing is not None and not overwrite:
            answer = QMessageBox.question(
                self, APP_NAME,
                f"A profile named '{name}' already exists. Replace it?",
                QMessageBox.StandardButton.Ok |
                QMessageBox.StandardButton.Cancel)
            if answer != QMessageBox.StandardButton.Ok:
                return
        try:
            table = self._table_with_desired_values()
        except (RuntimeError, ValueError, OSError) as exc:
            QMessageBox.critical(self, APP_NAME,
                                 f"Could not create the profile:\n{exc}")
            return
        if not table:
            QMessageBox.warning(self, APP_NAME,
                                "Could not read the table copy.")
            return
        profile = SavedProfile(
            name, self.pp_profile.key, table, {},
            card_slot(self.card),
            self.card.name if self.card else "",
            time.strftime("%Y-%m-%d %H:%M"))
        if existing is not None:
            self.profiles[self.profiles.index(existing)] = profile
        else:
            self.profiles.append(profile)
        try:
            save_profiles(self.profiles)
        except OSError as exc:
            QMessageBox.critical(self, APP_NAME,
                                 f"Could not save profiles:\n{exc}")
            return
        self.log(f"Saved profile '{name}' ({len(table)} bytes, "
                 f"{profile.family}).")
        self.refresh_profiles()
        self.statusBar().showMessage(f"Profile '{name}' saved.")

    def _delete_selected_profile(self):
        name = self._selected_name()
        if not name:
            QMessageBox.information(
                self, APP_NAME,
                "Select one of your saved profiles to delete.")
            return
        profile = self._profile_by_name(name)
        if profile is None:
            return
        answer = QMessageBox.question(
            self, APP_NAME, f"Delete the saved profile '{name}'?",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel)
        if answer != QMessageBox.StandardButton.Ok:
            return
        self.profiles.remove(profile)
        if self.settings.get("default_profile") == name:
            self.settings["default_profile"] = None
            save_settings(self.settings)
        try:
            save_profiles(self.profiles)
        except OSError as exc:
            QMessageBox.critical(self, APP_NAME,
                                 f"Could not save profiles:\n{exc}")
            return
        self.log(f"Deleted profile '{name}'.")
        self.refresh_profiles()

    def _set_selected_default(self):
        name = self._selected_name()
        if not name:
            return
        profile = self._profile_by_name(name)
        if profile is None:
            return
        if not self._profile_matches_current(profile):
            QMessageBox.information(
                self, APP_NAME,
                "This profile was saved for a different GPU and cannot be "
                "made the software-boot default for the selected card.")
            return
        self.settings["default_profile"] = name
        save_settings(self.settings)
        self.log(f"Default software-boot profile: {name}")
        self.refresh_profiles()
        self.statusBar().showMessage(
            "Default software-boot profile updated.")

    def _open_profiles_folder(self):
        os.makedirs(CONFIG_DIR, exist_ok=True)
        if QDesktopServices.openUrl(QUrl.fromLocalFile(CONFIG_DIR)):
            return
        try:
            subprocess.Popen(["xdg-open", CONFIG_DIR],
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        except OSError:
            QMessageBox.information(
                self, APP_NAME,
                f"Could not open the folder automatically.\n\n"
                f"{display_path(CONFIG_DIR)}")

    def _desktop_quote(self, text):
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'

    def _on_autostart_toggle(self, checked):
        try:
            if checked:
                os.makedirs(AUTOSTART_DIR, exist_ok=True)
                script = os.path.abspath(__file__)
                content = (
                    "[Desktop Entry]\n"
                    "Type=Application\n"
                    "Name=upp-gui\n"
                    "Comment=Apply a saved AMD Radeon profile at login\n"
                    "Exec=" + self._desktop_quote(sys.executable) + " " +
                    self._desktop_quote(script) + " --autostart\n"
                    "Terminal=false\n"
                    "X-GNOME-Autostart-enabled=true\n")
                temp = AUTOSTART_PATH + ".tmp"
                with open(temp, "w", encoding="utf-8") as handle:
                    handle.write(content)
                os.replace(temp, AUTOSTART_PATH)
                self.log("Autostart enabled: " + display_path(AUTOSTART_PATH))
            elif os.path.exists(AUTOSTART_PATH):
                os.unlink(AUTOSTART_PATH)
                self.log("Autostart disabled.")
        except OSError as exc:
            QMessageBox.critical(self, APP_NAME,
                                 f"Could not update autostart:\n{exc}")
        self._update_startup_labels()

    def _on_load_default_toggle(self, checked):
        self.settings["load_default_on_start"] = bool(checked)
        save_settings(self.settings)

    def _on_close_to_tray_toggle(self, checked):
        self.settings["close_to_tray"] = bool(checked)
        save_settings(self.settings)
        if checked:
            self.statusBar().showMessage(
                "The close button will hide upp-gui to the system tray.")
        else:
            self.statusBar().showMessage(
                "The close button will quit upp-gui.")

    def _live_table_family_key(self):
        """Family of the table currently on the selected card."""
        if self.card:
            try:
                data = read_bytes(self.card.pp_table)
            except OSError:
                data = None
            if data and len(data) >= 64:
                return detect_table_family(data)[0].key
        if self.pp_profile is not None:
            return self.pp_profile.key
        return "unknown"

    def apply_profile_to_gpu(self, profile, silent=False):
        card = self.card
        if not card:
            if not silent:
                QMessageBox.information(self, APP_NAME, "No GPU selected.")
            return False
        ok, reason = self._profile_compatible(profile, card)
        if not ok:
            message = reason + " The profile was not applied."
            if silent:
                self.log("Autostart: " + message)
                self._notify("Autostart: " + reason)
            else:
                QMessageBox.warning(self, APP_NAME, message)
            return False

        lines = ["set -u"]
        temp_table = None
        if profile.table:
            if not self._backup_live_table():
                return False
            handle = tempfile.NamedTemporaryFile(
                prefix="upp-gui-profile-", suffix=".pp_table", delete=False)
            try:
                handle.write(profile.table)
                handle.close()
                temp_table = handle.name
                lines.append(
                    f"cat {shq(temp_table)} > {shq(card.pp_table)}")
            except OSError as exc:
                QMessageBox.critical(self, APP_NAME,
                                     f"Could not stage the profile:\n{exc}")
                return False

        try:
            result = self._run_root_script(
                "\n".join(lines), f"Applying profile '{profile.name}'",
                quiet=silent, silent=silent)
        finally:
            if temp_table:
                try:
                    os.unlink(temp_table)
                except OSError:
                    pass
        if result is None or result.returncode != 0:
            return False
        self.log(f"Applied profile '{profile.name}'.")
        self.load_pp_from_gpu()
        if not silent:
            self.statusBar().showMessage(
                f"Profile '{profile.name}' applied to the GPU.")
        return True

    def _extract_stock_table(self):
        """Extract the VBIOS PowerPlay table (the real hardware default)."""
        if self._stock_cache is not None:
            return self._stock_cache
        if not self.card:
            return None
        rom_path = os.path.join(self.card.dev, "rom")
        rom_tmp = tempfile.NamedTemporaryFile(
            prefix="upp-gui-rom-", suffix=".rom", delete=False)
        pp_tmp = tempfile.NamedTemporaryFile(
            prefix="upp-gui-stock-", suffix=".pp_table", delete=False)
        rom_tmp.close()
        pp_tmp.close()
        try:
            script = (
                f"echo 1 > {shq(rom_path)} 2>/dev/null || true\n"
                f"cat {shq(rom_path)} > {shq(rom_tmp.name)} 2>/dev/null "
                "|| true\n"
                f"echo 0 > {shq(rom_path)} 2>/dev/null || true\n"
                f"chmod 644 {shq(rom_tmp.name)} 2>/dev/null || true")
            result = self._run_root_script(
                script, "Reading the VBIOS ROM", quiet=True, silent=True)
            if result is None or result.returncode != 0:
                return None
            try:
                rom = read_bytes(rom_tmp.name)
            except OSError:
                return None
            if (len(rom) < 0x100 or
                    not (rom.startswith(b"\x55\xaa") or
                         rom.startswith(b"\xaa\x55"))):
                self.log("VBIOS extraction: the ROM dump does not start with "
                         "a PCI ROM signature; the kernel may have truncated "
                         "it or hidden the ROM.")
                return None
            result = self.upp.run(
                "--pp-file", pp_tmp.name, "extract", "-r", rom_tmp.name,
                timeout=60)
            if result.returncode != 0:
                self.log("VBIOS extraction failed: " +
                         (result.stderr or result.stdout).strip())
                return None
            try:
                stock = read_bytes(pp_tmp.name)
            except OSError:
                return None
            if len(stock) < 64:
                return None
            stock_map, _info = detect_table_family(stock)
            if stock_map.key == "unknown":
                return None
            live_key = self._live_table_family_key()
            if live_key != "unknown" and stock_map.key != live_key:
                self.log("VBIOS table family does not match the card's "
                         "live table; not using it.")
                return None
            self._stock_cache = stock
            self.log(f"Extracted the VBIOS default table "
                     f"({len(stock)} bytes, {stock_map.label}).")
            return stock
        except (OSError, RuntimeError, ValueError) as exc:
            self.log(f"VBIOS extraction failed: {exc}")
            return None
        finally:
            for path in (rom_tmp.name, pp_tmp.name):
                try:
                    os.unlink(path)
                except OSError:
                    pass

    def restore_default_gpu(self):
        if not self.card:
            QMessageBox.information(self, APP_NAME, "No GPU selected.")
            return
        answer = QMessageBox.question(
            self, APP_NAME,
            "Restore the default GPU values?\n\n"
            "- Reset the live OverDrive offset, clocks and power limit.\n"
            "- Re-upload the PowerPlay table extracted from the VBIOS.\n\n"
            "A reboot does the same thing. This action does not delete any "
            "saved profiles.",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel)
        if answer != QMessageBox.StandardButton.Ok:
            return
        stock = self._extract_stock_table()
        lines = [
            "set -u",
            f"echo r > {shq(self.card.od_file)} 2>/dev/null || true",
            f"echo c > {shq(self.card.od_file)} 2>/dev/null || true",
            f"echo auto > {shq(self.card.perf_file)} 2>/dev/null || true",
        ]
        temp_table = None
        if stock:
            if not self._backup_live_table():
                return
            handle = tempfile.NamedTemporaryFile(
                prefix="upp-gui-stock-", suffix=".pp_table", delete=False)
            try:
                handle.write(stock)
                handle.close()
                temp_table = handle.name
                lines.append(
                    f"cat {shq(temp_table)} > {shq(self.card.pp_table)}")
            except OSError as exc:
                QMessageBox.critical(self, APP_NAME, str(exc))
                return
        result = self._run_root_script(
            "\n".join(lines), "Restoring default GPU values")
        if temp_table:
            try:
                os.unlink(temp_table)
            except OSError:
                pass
        if result is None or result.returncode != 0:
            return
        if stock:
            self.log("Stock VBIOS table and OverDrive defaults restored.")
            self.statusBar().showMessage("Default GPU values restored.")
            self.load_pp_from_gpu()
        else:
            self.log("OverDrive reset; the VBIOS table could not be "
                     "extracted, so reboot to restore the stock table.")
            self.statusBar().showMessage(
                "OverDrive reset. Reboot to restore the stock table.")

    # ---- applied-state tracking -----------------------------------------
    def _value_paths_for(self, profile):
        paths = [param.path for param in profile.params]
        for spec in profile.dpm_fields:
            template = spec[1]
            for state in profile.dpm_states:
                path = template.format(state)
                if path not in paths:
                    paths.append(path)
        return paths

    def _read_live_table_values(self, profile):
        if not self.card:
            return None
        try:
            data = read_bytes(self.card.pp_table)
        except OSError:
            return None
        live_map, _info = detect_table_family(data)
        if live_map.key != profile.key:
            return None
        handle = tempfile.NamedTemporaryFile(
            prefix="upp-gui-live-", suffix=".pp_table", delete=False)
        try:
            handle.write(data)
            handle.close()
            self.upp.select_for_table(handle.name)
            paths = self._value_paths_for(profile)
            return self.upp.get_many(handle.name, paths) if paths else {}
        except (OSError, RuntimeError, ValueError):
            return None
        finally:
            try:
                os.unlink(handle.name)
            except OSError:
                pass

    def _raw_for_path(self, path):
        row = self.pp_rows.get(path)
        if row is not None:
            return row.value_raw()
        spin = self.pp_spin_by_path.get(path)
        if spin is not None:
            return int(round(spin.value() *
                             self.pp_scale_by_path.get(path, 1)))
        return None

    def _refresh_pp_applied_state(self):
        if self.pp_loading:
            return
        label = getattr(self, "pp_applied_label", None)
        if label is None:
            return
        if (not self.pp_gpu_raw or not self.pp_profile or
                self.pp_gpu_family != self.pp_profile.key):
            for marker in self.pp_markers.values():
                if marker is not None:
                    marker.setText("")
                    marker.setStyleSheet(HINT_STYLE)
            label.setText(
                "Applied state unknown: the live GPU table has not been read "
                "for this generation.")
            label.setStyleSheet(HINT_STYLE)
            return
        different = compared = 0
        for path, marker in self.pp_markers.items():
            if marker is None:
                continue
            raw = self._raw_for_path(path)
            gpu = self.pp_gpu_raw.get(path)
            if raw is None or gpu is None:
                marker.setText("")
                marker.setStyleSheet(HINT_STYLE)
                continue
            compared += 1
            if raw == gpu:
                marker.setText("on GPU")
                marker.setStyleSheet(GOOD_STYLE)
            else:
                marker.setText("not applied")
                marker.setStyleSheet(WARN_STYLE)
                different += 1
        if different:
            label.setText(
                f"{different} of {compared} mapped values shown here differ "
                "from the live GPU and have NOT been applied. 'Apply to copy "
                "only' changes the file, not the GPU.")
            label.setStyleSheet(WARN_STYLE)
        elif compared:
            label.setText(
                f"All {compared} mapped values shown here match the live GPU.")
            label.setStyleSheet(GOOD_STYLE)
        else:
            label.setText("No mapped values are readable.")

    # ---- help ------------------------------------------------------------
    def _build_help_tab(self):
        browser = QTextBrowser()
        browser.setOpenExternalLinks(True)
        browser.setHtml(HELP_HTML)
        return browser

    # ---- card handling ---------------------------------------------------
    def _refresh_cards(self):
        self.cards = detect_cards()
        self.card_combo.blockSignals(True)
        self.card_combo.clear()
        for card in self.cards:
            self.card_combo.addItem(card.label)
        self.card_combo.blockSignals(False)
        if not self.cards:
            self.card = None
            self.statusBar().showMessage(
                "No AMD GPU with a pp_table was found.")
            self.log("No amdgpu card with pp_table detected.")
            return
        index = 0
        if self.card is not None:
            for i, card in enumerate(self.cards):
                if card.card_path == self.card.card_path:
                    index = i
        self.card_combo.blockSignals(True)
        self.card_combo.setCurrentIndex(index)
        self.card_combo.blockSignals(False)
        self._on_card_change()

    def _on_card_change(self, _index=None):
        index = self.card_combo.currentIndex()
        if index < 0 or index >= len(self.cards):
            return
        self.card = self.cards[index]
        self._stock_cache = None
        self._invalidate_default_for_card()
        self.load_pp_from_gpu()
        self.refresh_profiles()

    def _invalidate_default_for_card(self):
        """Drop a software-boot default that belongs to another GPU."""
        name = self.settings.get("default_profile")
        if not name:
            return
        profile = self._profile_by_name(name)
        if profile is None or self._profile_matches_current(profile):
            return
        self.settings["default_profile"] = None
        save_settings(self.settings)
        self.log(f"Default software-boot profile '{name}' was cleared "
                 "because it belongs to a different GPU.")

    # ---- PowerPlay table -------------------------------------------------
    def _set_pp_enabled(self, enabled):
        for row in self.pp_rows.values():
            row.set_enabled(enabled)
        for _path, spin, *_rest in self.dpm_fields:
            spin.setEnabled(enabled)

    def _pp_value_paths(self):
        profile = self.pp_profile or NAVI2X_MAP
        paths = [param.path for param in profile.params]
        for field in self.dpm_fields:
            if field[0] not in paths:
                paths.append(field[0])
        return paths

    def load_pp_from_gpu(self):
        if not self.card:
            return
        if not self.upp.available:
            self.pp_status.setText(
                "UPP backend not found. Install UPP with 'pip install upp' "
                "or keep the vendor/ folder next to this script.")
            return
        try:
            data = read_bytes(self.card.pp_table)
        except OSError as exc:
            QMessageBox.critical(self, APP_NAME,
                                 f"Cannot read pp_table:\n{exc}")
            return
        if len(data) < 64:
            QMessageBox.critical(self, APP_NAME,
                                 "The pp_table looks empty.")
            return
        self._load_pp_bytes(data, source="live GPU", from_gpu=True)

    def _load_pp_bytes(self, data, source, from_gpu=False):
        profile, family = detect_table_family(data)
        self.pp_family_info = family
        self._populate_pp_profile(profile)
        self.pp_loading = True

        try:
            if self.pp_file and os.path.exists(self.pp_file):
                os.unlink(self.pp_file)
            handle = tempfile.NamedTemporaryFile(
                prefix="upp-gui-", suffix=".pp_table", delete=False)
            handle.write(data)
            handle.close()
            self.pp_file = handle.name
            self.upp.select_for_table(self.pp_file)
            self.backend_label.setText("UPP: " + self.upp.description)
            paths = self._pp_value_paths()
            values = self.upp.get_many(self.pp_file, paths) if paths else {}
        except (RuntimeError, OSError, ValueError) as exc:
            self.pp_file = None
            self.pp_loading = False
            self._set_pp_enabled(False)
            self.pp_status.setText("Could not parse the table.")
            QMessageBox.critical(
                self, APP_NAME,
                "UPP could not read this PowerPlay table:\n\n" + str(exc) +
                "\n\nThis card/table revision may be unsupported.")
            self.log(f"Load failed: {exc}")
            return

        self.pp_raw = {}
        for param in profile.params:
            raw = values.get(param.path)
            row = self.pp_rows.get(param.path)
            if row is None:
                continue
            if raw is None:
                row.spin.setValue(0)
                row.set_enabled(False)
                self.pp_raw[param.path] = None
                continue
            self.pp_raw[param.path] = raw
            row.load_raw(raw)
            row.set_enabled(True)
        for path, spin, scale, decimals, lo, hi, unit, label in self.dpm_fields:
            raw = values.get(path)
            self.pp_raw[path] = raw
            if raw is None:
                spin.setValue(0)
                spin.setEnabled(False)
                continue
            spin.setValue(raw / scale)
            spin.setEnabled(True)

        if from_gpu:
            self.pp_gpu_raw = dict(
                (path, raw) for path, raw in self.pp_raw.items()
                if raw is not None)
            self.pp_gpu_family = profile.key
        else:
            # Loading a file must never pretend its values are on the GPU.
            # Read the live table separately and keep it as the applied
            # baseline.
            live_values = self._read_live_table_values(profile)
            self.upp.select_for_table(self.pp_file)
            if live_values:
                self.pp_gpu_raw = dict(
                    (path, raw) for path, raw in live_values.items()
                    if raw is not None)
                self.pp_gpu_family = profile.key
            else:
                self.pp_gpu_raw = {}
                self.pp_gpu_family = None
        self.pp_loading = False

        rev = ""
        if family.get("format") is not None:
            rev = f" rev {family['format']}.{family['content']}"
        self.pp_status.setText(
            f"Loaded {len(data)} bytes from {display_path(source)} - "
            f"{profile.label}{rev}: {display_path(self.pp_file)}")
        if profile.supported:
            self.pp_note.setText(
                "The controls below are mapped for this table generation. "
                "Voltage fields are usually only requests; check power/TDC "
                "limits and memory DPM changes with a test load.")
        else:
            self.pp_note.setText(profile.note)
        self._refresh_pp_applied_state()
        self.log(f"Loaded PowerPlay table from {display_path(source)} "
                 f"({len(data)} bytes, {profile.label}).")

    def open_pp_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Open a PowerPlay table", "",
            "PowerPlay table (*.pp_table *.bin);;All files (*)")
        if not path:
            return
        try:
            data = read_bytes(path)
        except OSError as exc:
            QMessageBox.critical(self, APP_NAME, str(exc))
            return
        self._load_pp_bytes(data, source=path, from_gpu=False)

    def save_pp_file(self):
        if not self.pp_file:
            QMessageBox.information(self, APP_NAME, "Load a table first.")
            return
        name = (f"pp_table_{sanitize(self.card.name) if self.card else 'gpu'}"
                f"_{time.strftime('%Y%m%d-%H%M%S')}.bin")
        path, _ = QFileDialog.getSaveFileName(
            self, "Save PowerPlay table copy",
            os.path.join(os.path.expanduser("~"), name), "Binary (*.bin)")
        if not path:
            return
        try:
            shutil.copyfile(self.pp_file, path)
        except OSError as exc:
            QMessageBox.critical(self, APP_NAME, str(exc))
            return
        self.statusBar().showMessage(f"Saved copy to {display_path(path)}")
        self.log(f"Saved table copy to {display_path(path)}.")

    def _collect_pp_changes(self):
        pairs, summary = [], []
        profile = self.pp_profile or NAVI2X_MAP
        for param in profile.params:
            row = self.pp_rows.get(param.path)
            if row is None:
                continue
            display = row.display()
            raw = row.value_raw()
            old = self.pp_raw.get(param.path)
            if old == raw:
                continue
            if old is None:
                # Field could not be read; do not touch it.
                continue
            if display < param.lo or display > param.hi:
                raise ValueError(
                    f"{param.label}: {fmt_display(display, param.decimals)} "
                    f"is outside the sensible range {param.lo}-{param.hi} "
                    f"{param.unit}.")
            pairs.append((param.path, raw))
            old_txt = fmt_display(old / param.scale, param.decimals)
            summary.append(
                f"{param.label}: {old_txt} -> "
                f"{fmt_display(display, param.decimals)} {param.unit}")
        for path, spin, scale, decimals, lo, hi, unit, label in self.dpm_fields:
            display = spin.value()
            raw = int(round(display * scale))
            old = self.pp_raw.get(path)
            if old == raw or old is None:
                continue
            if display < lo or display > hi:
                raise ValueError(
                    f"{label}: {fmt_display(display, decimals)} is outside "
                    f"the sensible range {lo}-{hi} {unit}.")
            pairs.append((path, raw))
            old_txt = fmt_display(old / scale, decimals)
            summary.append(
                f"{label}: {old_txt} -> "
                f"{fmt_display(display, decimals)} {unit}")
        return pairs, summary

    def _desired_pp_pairs(self):
        """Every readable table value at its currently displayed value.

        Stock tables often contain values outside the GUI's edit ranges
        (fan temperatures of 0 mean "automatic", DC power limits are 0 on
        desktop cards).  Those unchanged values are passed through; only a
        value the user actually changed is range-checked.
        """
        pairs = []
        profile = self.pp_profile or NAVI2X_MAP
        for param in profile.params:
            if self.pp_raw.get(param.path) is None:
                continue
            row = self.pp_rows.get(param.path)
            if row is None:
                continue
            display = row.display()
            raw = row.value_raw()
            if (raw != self.pp_raw[param.path] and
                    (display < param.lo or display > param.hi)):
                raise ValueError(
                    f"{param.label}: {fmt_display(display, param.decimals)} "
                    f"is outside the sensible range {param.lo}-{param.hi} "
                    f"{param.unit}.")
            pairs.append((param.path, raw))
        for path, spin, scale, decimals, lo, hi, unit, label in self.dpm_fields:
            if self.pp_raw.get(path) is None:
                continue
            display = spin.value()
            raw = int(round(display * scale))
            if (raw != self.pp_raw[path] and
                    (display < lo or display > hi)):
                raise ValueError(
                    f"{label}: {fmt_display(display, decimals)} is outside "
                    f"the sensible range {lo}-{hi} {unit}.")
            pairs.append((path, raw))
        return pairs

    def apply_pp(self, to_gpu):
        if not self.pp_file or not self.card:
            QMessageBox.information(self, APP_NAME, "Load a table first.")
            return
        profile = self.pp_profile or NAVI2X_MAP
        labels = {param.path: param.label for param in profile.params}
        formats = {param.path: (param.scale, param.decimals, param.unit)
                   for param in profile.params}
        for path, _spin, scale, decimals, _lo, _hi, unit, label in \
                self.dpm_fields:
            labels.setdefault(path, label)
            formats.setdefault(path, (scale, decimals, unit))

        if to_gpu:
            try:
                pairs = self._desired_pp_pairs()
            except ValueError as exc:
                QMessageBox.critical(self, APP_NAME, str(exc))
                return
            summary = []
            for path, raw in pairs:
                gpu = self.pp_gpu_raw.get(path)
                if gpu == raw:
                    continue
                scale, decimals, unit = formats.get(path, (1, 0, ""))
                label = labels.get(path, path)
                new_text = fmt_display(raw / scale, decimals)
                if gpu is None:
                    summary.append(
                        f"{label}: -> {new_text} {unit} (GPU value unknown)")
                else:
                    old_text = fmt_display(gpu / scale, decimals)
                    summary.append(
                        f"{label}: {old_text} -> {new_text} {unit}")
            if not summary:
                QMessageBox.information(
                    self, APP_NAME,
                    "The values shown in the editor already match the live "
                    "GPU. Nothing needs to be uploaded.")
                self._refresh_pp_applied_state()
                return
        else:
            try:
                pairs, summary = self._collect_pp_changes()
            except ValueError as exc:
                QMessageBox.critical(self, APP_NAME, str(exc))
                return
            if not pairs:
                QMessageBox.information(self, APP_NAME,
                                        "No values were changed.")
                return

        target = ("the live GPU (uploaded to SMU firmware, the screen may "
                  "flash)" if to_gpu else "the temporary copy only")
        answer = QMessageBox.question(
            self, APP_NAME,
            "Write these changes to " + target + "?\n\n" +
            "\n".join(summary) +
            "\n\nPowerPlay changes are runtime-only; a reboot restores the "
            "VBIOS defaults.",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel)
        if answer != QMessageBox.StandardButton.Ok:
            return

        try:
            self.upp.set_many(self.pp_file, pairs)
            verify = self.upp.get_many(self.pp_file, [p for p, _ in pairs])
        except (RuntimeError, ValueError) as exc:
            QMessageBox.critical(self, APP_NAME, f"UPP failed:\n{exc}")
            self.log(f"UPP set failed: {exc}")
            return
        for path, expected in pairs:
            if verify.get(path) != expected:
                QMessageBox.warning(
                    self, APP_NAME,
                    f"{path} did not keep the requested value "
                    f"(got {verify.get(path)}). The field may be read-only.")
        for path, raw in pairs:
            self.pp_raw[path] = raw
        self.log(f"Updated {len(pairs)} value(s) in the table copy.")
        self.pp_status.setText(f"Edited copy: {self.pp_file}")

        if not to_gpu:
            self.statusBar().showMessage(
                "Table copy updated only; the GPU was not touched.")
            self._refresh_pp_applied_state()
            return

        if not self._backup_live_table():
            return
        result = self._run_root_script(
            f"cat {shq(self.pp_file)} > {shq(self.card.pp_table)}",
            "Uploading PowerPlay table to the GPU", quiet=True)
        if result is None or result.returncode != 0:
            if result is not None:
                self._warn_root_failure(result, "Uploading the table")
            return
        try:
            written = read_bytes(self.card.pp_table)
            expected = read_bytes(self.pp_file)
            if written != expected:
                self.log("Warning: readback of the live table differs from "
                         "the file that was written.")
        except OSError:
            pass
        live_values = self._read_live_table_values(profile)
        self.upp.select_for_table(self.pp_file)
        if live_values:
            self.pp_gpu_raw = dict(
                (path, raw) for path, raw in live_values.items()
                if raw is not None)
            self.pp_gpu_family = profile.key
        else:
            # Do not claim the requested values are active if the live table
            # could not be read back.
            self.pp_gpu_raw = {}
            self.pp_gpu_family = None
            self.log("The live table could not be read back; the applied "
                     "state is unknown. Reload the table to verify.")
        self._refresh_pp_applied_state()
        self.statusBar().showMessage(
            "Table uploaded. The GPU was re-initialised by the firmware.")
        self.log("PowerPlay table uploaded to the GPU.")

    def _backup_live_table(self):
        try:
            data = read_bytes(self.card.pp_table)
        except OSError as exc:
            QMessageBox.critical(self, APP_NAME,
                                 f"Cannot back up table:\n{exc}")
            return False
        name = (f"pp_table_{sanitize(self.card.name)}_"
                f"{time.strftime('%Y%m%d-%H%M%S')}.bin")
        path = os.path.join(BACKUP_DIR, name)
        try:
            with open(path, "wb") as handle:
                handle.write(data)
        except OSError as exc:
            QMessageBox.critical(self, APP_NAME,
                                 f"Cannot write backup:\n{exc}")
            return False
        self.log(f"Backup saved to {display_path(path)}")
        return True

    def restore_backup(self):
        if not self.card:
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "Restore a PowerPlay table backup", BACKUP_DIR,
            "PowerPlay table (*.bin *.pp_table);;All files (*)")
        if not path:
            return
        try:
            data = read_bytes(path)
        except OSError as exc:
            QMessageBox.critical(self, APP_NAME, str(exc))
            return
        answer = QMessageBox.question(
            self, APP_NAME,
            f"Upload {os.path.basename(path)} ({len(data)} bytes) to "
            f"{self.card.name}?\n\nThis replaces the current table.",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel)
        if answer != QMessageBox.StandardButton.Ok:
            return
        if not self._backup_live_table():
            return
        result = self._run_root_script(
            f"cat {shq(path)} > {shq(self.card.pp_table)}",
            "Restoring PowerPlay table", quiet=True)
        if result is None or result.returncode != 0:
            if result is not None:
                self._warn_root_failure(result, "Restoring the table")
            return
        self.log("Backup uploaded.")
        self.statusBar().showMessage("Backup uploaded to the GPU.")
        self.load_pp_from_gpu()

    def show_dump(self):
        if not self.pp_file:
            QMessageBox.information(self, APP_NAME, "Load a table first.")
            return
        try:
            content = self.upp.dump(self.pp_file)
        except RuntimeError as exc:
            QMessageBox.critical(self, APP_NAME, str(exc))
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("UPP dump")
        dialog.resize(1000, 700)
        layout = QVBoxLayout(dialog)
        text = QPlainTextEdit()
        text.setReadOnly(True)
        text.setFont(QFont("Monospace", 9))
        text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        text.setPlainText(content)
        layout.addWidget(text)
        dialog.exec()


    # ---- helpers ---------------------------------------------------------
    def _run_root_script(self, script, action, quiet=False, silent=False):
        self.statusBar().showMessage(
            f"{action}... (authorization may be requested)")
        QApplication.processEvents()
        try:
            result = run_privileged(script)
        except RuntimeError as exc:
            if not silent:
                QMessageBox.critical(self, APP_NAME, str(exc))
            self.log(f"{action}: {exc}")
            return None
        except subprocess.SubprocessError as exc:
            if not silent:
                QMessageBox.critical(self, APP_NAME, f"{action} failed:\n{exc}")
            self.log(f"{action} failed: {exc}")
            return None
        if result.returncode != 0:
            if silent:
                detail = (result.stderr or result.stdout or "").strip()
                self.log(f"{action} failed: {detail}")
            else:
                self._warn_root_failure(result, action)
            return result
        if not quiet:
            self.log(f"{action}: OK")
        return result

    def _warn_root_failure(self, result, action):
        detail = (result.stderr or result.stdout or "").strip()
        if result.returncode in (126, 127):
            detail = ("Authorization was dismissed or no polkit agent is "
                      "running.\n" + detail).strip()
        QMessageBox.critical(
            self, APP_NAME,
            f"{action} failed (exit {result.returncode}).\n\n{detail}")
        self.log(f"{action} failed: {detail}")

    def _poll_sensors(self):
        labels = getattr(self, "sensor_labels", None)
        if labels is None:
            return
        if not self.card:
            keys = set(labels)
            for strip in getattr(self, "extra_sensor_labels", []):
                keys.update(strip)
            for key in keys:
                self._set_sensor_text(key, "-")
            return
        base = self.card.hwmon

        def hw(name):
            if not base:
                return None
            return read_int(os.path.join(base, name))

        temp_values = {}
        freq_values = {}
        volt_values = {}
        if base:
            for path in glob.glob(os.path.join(base, "temp*_input")):
                stem = os.path.basename(path)[:-len("_input")]
                raw = read_int(path)
                if raw is None:
                    continue
                label = read_text(
                    os.path.join(base, stem + "_label")).strip().lower()
                temp_values[stem] = raw
                if label:
                    temp_values.setdefault(label, raw)
            for path in glob.glob(os.path.join(base, "freq*_input")):
                stem = os.path.basename(path)[:-len("_input")]
                raw = read_int(path)
                if raw is None:
                    continue
                label = read_text(
                    os.path.join(base, stem + "_label")).strip().lower()
                freq_values[stem] = raw
                if label:
                    freq_values.setdefault(label, raw)
            for path in glob.glob(os.path.join(base, "in*_input")):
                stem = os.path.basename(path)[:-len("_input")]
                raw = read_int(path)
                if raw is None:
                    continue
                label = read_text(
                    os.path.join(base, stem + "_label")).strip().lower()
                volt_values[stem] = raw
                if label:
                    volt_values.setdefault(label, raw)

        def first(mapping, keys, fallback=None):
            for key in keys:
                if key in mapping:
                    return mapping[key]
            if fallback is not None:
                return mapping.get(fallback)
            return None

        def temp_text(keys, fallback):
            raw = first(temp_values, keys, fallback)
            return f"{raw / 1000:.0f} °C" if raw is not None else "-"

        self._set_sensor_text("edge", temp_text(("edge",), "temp1"))
        self._set_sensor_text(
            "junction", temp_text(("junction", "hotspot"), "temp2"))
        self._set_sensor_text(
            "vram_temp", temp_text(("mem", "vram", "hbm"), "temp3"))
        fan = hw("fan1_input")
        self._set_sensor_text("fan", f"{fan} rpm" if fan is not None else "-")
        power = hw("power1_average")
        self._set_sensor_text(
            "power",
            f"{power / 1_000_000:.0f} W" if power is not None else "-")
        sclk = first(freq_values, ("sclk",), "freq1")
        mclk = first(freq_values, ("mclk",), "freq2")
        self._set_sensor_text(
            "sclk",
            f"{sclk / 1_000_000:.0f} MHz" if sclk is not None else "-")
        self._set_sensor_text(
            "mclk",
            f"{mclk / 1_000_000:.0f} MHz" if mclk is not None else "-")

        measured = first(volt_values, ("vddgfx", "vddgfx_voltage"), "in0")
        self._set_sensor_text(
            "vddgfx", f"{measured} mV" if measured is not None else "-")

        used = read_int(os.path.join(self.card.dev, "mem_info_vram_used"))
        total = read_int(os.path.join(self.card.dev, "mem_info_vram_total"))
        if used is not None and total:
            self._set_sensor_text(
                "vram_used",
                f"{used / 2**30:.1f} / {total / 2**30:.1f} GiB")
        else:
            self._set_sensor_text("vram_used", "-")
        busy = read_int(os.path.join(self.card.dev, "mem_busy_percent"))
        self._set_sensor_text(
            "mem_busy", f"{busy} %" if busy is not None else "-")

    def log(self, message):
        stamp = time.strftime("%H:%M:%S")
        line = f"[{stamp}] {message}"
        self.log_lines.append(line)
        print(line, flush=True)

    def closeEvent(self, event):
        if (self.tray_icon is not None and not self._quitting and
                bool(self.settings.get("close_to_tray", True))):
            event.ignore()
            self.hide()
            self._notify("upp-gui is still running in the system tray.")
            return
        if self.tray_icon is not None and not self._quitting:
            # The close button was configured to quit even though a tray icon
            # exists.  Stop the tray and let the app exit completely.
            self._quitting = True
            self.sensor_timer.stop()
            self.tray_icon.hide()
        if self.pp_file and os.path.exists(self.pp_file):
            try:
                os.unlink(self.pp_file)
            except OSError:
                pass
        super().closeEvent(event)
        if self.tray_icon is not None:
            QApplication.quit()


HELP_HTML = """
<html><body style="font-size: 10pt;">
<h2>What this program does</h2>
<p>UPP (Uplift Power Play) parses and edits the AMD Radeon "soft"
PowerPlay table that the amdgpu driver exposes at
<code>/sys/class/drm/cardN/device/pp_table</code>. This GUI is a thin front
end for UPP plus the driver's OverDrive sysfs interface.</p>
<p>All changes go through one mechanism:</p>

<h3>PowerPlay table upload (UPP)</h3>
<p>UPP rewrites the binary table and the kernel sends it to the GPU's SMU
firmware, which re-initialises power management. The available fields depend
on the table generation; this GUI chooses a field map from the table header
and only enables paths that UPP could actually read.</p>

<h3>Live sensors</h3>
<p>The sensor panel reads the amdgpu hwmon files and the memory counters in
<code>/sys/class/drm/cardN/device/</code>. It shows edge, junction/hotspot and
VRAM temperatures when the card exposes them, fan RPM, board power, measured
VDDGFX, core and memory clocks, VRAM usage and memory-controller busy percent.
Missing sensors show "-" instead of a guessed value. The five main readings
(edge, junction, power, core clock and memory clock) stay pinned at the top of
the PowerPlay tab while you scroll, and appear at the top of the Profiles tab.
Use the <b>Expand</b> button on the sensor strip to also show VRAM
temperature, fan speed, GPU voltage, VRAM usage and memory-controller busy.
These readings are informational; they do not change the GPU.</p>

<h3>Themes</h3>
<p>The <b>Theme</b> selector in the top bar offers three base palettes (Light,
Dark and pure-black AMOLED Black) with a neutral look or an AMD, NVIDIA or
Intel accent colour. Dark and AMOLED Black also have a Neon variant with a
bright cyan accent and blue-tinted dark surfaces, for fourteen combinations
in total. The choice only changes colours; it is saved in
<code>~/.local/share/upp-gui/settings.json</code> and restored next time.</p>

<h2>Supported GPU generations</h2>
<table border="1" cellpadding="4" cellspacing="0">
<tr><th>Generation</th><th>Examples</th><th>Table support</th></tr>
<tr><td>Navi 10/12/14 (RDNA 1)</td><td>RX 5700 XT, RX 5600 XT,
RX 5500 XT</td><td>Voltage clamps, power/TDC, fan, DPM 0-3 (MVDD/VDDCI/UCLK)</td></tr>
<tr><td>Navi 2x (RDNA 2)</td><td>RX 6800/6900, RX 6700 XT, RX 6600</td>
<td>Voltage clamps, power/TDC, fan, DPM 0-3 (MVDD/VDDCI/UCLK)</td></tr>
<tr><td>Navi 3x (RDNA 3)</td><td>RX 7900 XTX, RX 7800 XT, RX 7600</td>
<td>Default/Boost voltage limits, power/TDC, fan, DPM 0-3
(VMEMP/VDDIO/UCLK)</td></tr>
<tr><td>Navi 4x (RDNA 4)</td><td>RX 9070 XT, RX 9060 XT</td>
<td>Default/Boost voltage limits, power/TDC, fan, DPM 0-5
(VMEMP/VDDIO/UCLK)</td></tr>
<tr><td>Vega 20</td><td>Radeon VII</td><td>Voltage clamps, power/TDC, fan,
UCLK DPM (per-state memory voltage not mapped)</td></tr>
<tr><td>Vega 10</td><td>RX Vega 56/64</td>
<td>Power/TDC and temperature limits, legacy fan table, OverDrive clock
ceilings. Core/memory voltage indexes are not mapped.</td></tr>
<tr><td>Polaris</td><td>RX 480/580</td>
<td>PowerTune TDP/TDC/temperature limits, power-limit allowance, legacy fan
table, OverDrive clock ceilings. Voltage lookup indexes are not mapped.</td></tr>
<tr><td>Arcturus</td><td>Radeon Instinct MI100</td>
<td>Socket power, TDC, temperature limits and voltage clamps from the SMU
table. No fan table.</td></tr>
</table>
<p>The GUI prefers an installed <code>upp</code> and automatically falls back
to its bundled copy if the system version cannot decode a newer table. Any
other or newer table revision still opens, can be saved and dumped, and shows
a clear "no mapped controls" note.</p>

<h2>The voltage options, explained</h2>
<h3>Undervolting with the table</h3>
<p>This app no longer exposes the driver's separate OverDrive offset controls;
all changes go through the PowerPlay table. On RDNA the table voltage fields
are often only clamps that the firmware curve ignores. Lower them in 10-25 mV
steps, stress-test, and check whether the reported voltage actually moves. If
a field has no effect, the firmware is ignoring it. Lower voltage means less
power and heat at the same clock.</p>

<h3>Max/Min GPU core voltage (VDDGFX, table)</h3>
<p>Upper/lower clamps for the core voltage rail. On Navi 2x they mostly act as
limits around the firmware curve and usually produce no visible change.
Undervolt tip: lower the maximum in 10-25 mV steps and stress-test; if the
reported voltage does not move, the firmware is ignoring the clamp. The table
stores these in Q2 fixed point (0.25 mV steps), which this GUI converts to
mV.</p>

<h3>Max/Min SoC voltage (table)</h3>
<p>The SoC rail feeds the cache, display and media engines. Like VDDGFX it
follows the firmware curve; these fields only set a clamp and are not a
working undervolt knob on RDNA 2. Undervolt tip: lower the maximum in 10-25 mV
steps and test; lower it only if the reported SoC voltage responds.</p>

<h3>Vmin fields (VDDGFX_Vmin_HiTemp, VDDSOC_Vmin_HiTemp)</h3>
<p>Minimum voltages the voltage controller should keep while the GPU is hot,
used for AVFS temperature compensation. Mostly informational on retail
RDNA 2 cards (0 = unused). Undervolt tip: leave 0 or stock on retail cards;
raising these floors costs power at idle.</p>

<h3>VDDCI / VDDIO - VRAM controller voltage (table)</h3>
<p>The memory-controller IO rail. It is set per memory state in the
<b>Memory (VRAM DPM)</b> group. On Navi 1x/2x the field is called
<code>MemVddciVoltage</code>; on Navi 3x/4x the equivalent is
<code>MemVddioVoltage</code>. The board VRM regulates the actual value, so a
table change may not move the physical rail. Undervolt tip: lower it 10-20 mV
at a time and run a memory test; too low causes artifacts or memory errors.</p>

<h3>MVDD / VMEMP - VRAM chip voltage (table)</h3>
<p>The memory chips' supply. On Navi 1x/2x it is called
<code>MemMvddVoltage</code>, on Navi 3x/4x <code>MemVmempVoltage</code>. It is
set per memory state in the <b>Memory (VRAM DPM)</b> group. Many boards use a
VRM feedback divider, so software cannot always change the physical voltage;
lowering the table value may only make the table inconsistent or the memory
unstable. Undervolt tip: lower it 10-20 mV at a time and run a memory test;
too low can silently corrupt data even when the desktop looks fine.</p>

<h3>VRAM DPM states - voltage and frequency (table)</h3>
<p>The PowerPlay table stores a memory clock and memory voltages for each
memory power state. The <b>Memory (VRAM DPM)</b> group shows one tab per
state. DPM 0 is idle; the highest state is the top memory clock. Navi 1x/2x
have states 0-3, Navi 4x has 0-5. Each tab contains:</p>
<ul>
<li><b>MVDD voltage</b> (VMEMP on RDNA 3/4) - memory chip supply for that
state (mV).</li>
<li><b>VDDCI voltage</b> (VDDIO on RDNA 3/4) - memory-controller IO voltage
for that state (mV).</li>
<li><b>Clock frequency</b> - memory clock for that state, in MHz (identical
unit to the driver's OD_MCLK). Keep all states at or below the card's rated
memory speed.</li>
</ul>
<p>These are per-state requests. On RDNA the firmware sometimes honours them
and sometimes ignores them; check the result with a memory test and the
reported memory clock, not by trusting the table. Lowering the voltages too
far causes artifacts, ECC-style errors, desktop corruption or filesystem
damage because the GPU may not report memory errors. Raise them back at the
first sign of trouble. Undervolt tip: change one memory state at a time and
memory-test. Power-saving tip: lowering the highest clock states cuts
VRAM/SoC power; keep the idle states low.</p>

<h3>Saved profiles and the software-boot profile</h3>
<p>Every change in this program is runtime-only. The <b>Profiles / startup</b>
tab stores named snapshots so you do not have to retype values after every
reboot:</p>
<ul>
<li>Profiles are grouped by the GPU they were saved on. The selected installed
card's group opens first; profiles for other GPUs are kept in separate
collapsed groups, marked as installed but not selected, or not installed. A
profile can still be selected for viewing or deletion, but loading, updating
or applying it is refused until that GPU is installed and selected in the top
bar, so it cannot be written to the wrong generation by accident.</li>
<li><b>Save current as profile...</b> stores the complete edited PowerPlay
table (not just the fields changed in this session) in
<code>~/.local/share/upp-gui/profiles.json</code>, together with the GPU
family and PCI slot it belongs to.</li>
<li><b>Load into editor</b> loads a profile into the table editor without
touching the GPU. The "not applied" markers show exactly which values are
only in the editor and not on the card.</li>
<li><b>Apply to GPU</b> writes the profile's table to the selected card. A
profile saved for a different GPU is refused instead of being applied.</li>
<li><b>Set as default (software boot)</b> marks one entry. When the app starts
from autostart and that option is enabled, it applies that profile
automatically.</li>
</ul>
<p>The app can install a normal XDG autostart file at
<code>~/.config/autostart/upp-gui.desktop</code>. This is user-level, not a
systemd service; no root files are created. The default profile is applied
once the GUI starts, using the same pkexec/sudo path as a manual apply. Test a
profile manually before making it the software-boot profile.</p>

<h3>System tray and closing the window</h3>
<p>upp-gui creates a tray icon whenever the desktop provides a system tray.
Clicking the tray icon shows the window when it is hidden and hides it again
when it is open. The <b>System tray</b> option in the Profiles / startup tab
controls what the window's close button does. Checked, which is the default,
hides the window and keeps the app running in the tray. Unchecked makes the
close button quit upp-gui. The tray menu's <b>Quit</b> item always exits the
app. If the desktop has no system tray, the close button quits directly.</p>

<h3>If a software-boot profile causes trouble</h3>
<p>Boot to a text console (usually Ctrl+Alt+F3) or recovery mode and remove
the autostart file:</p>
<pre>rm ~/.config/autostart/upp-gui.desktop</pre>
<p>Alternatively start the app once with <code>upp-gui --safe-mode</code>
(from the source folder: <code>python3 upp_gui.py --safe-mode</code>), which
never applies a profile at startup, then turn the option off in the Profiles
tab. To disable only the automatic apply while
keeping the autostart entry, edit
<code>~/.local/share/upp-gui/settings.json</code> and set
<code>"load_default_on_start"</code> to <code>false</code> (or delete that
file; it only contains preferences). A reboot always restores the VBIOS
PowerPlay table and OverDrive defaults. If the desktop itself is unstable,
boot with <code>amdgpu.ppfeaturemask=0</code> to disable OverDrive writes for
that boot.</p>

<h3>Applied-state markers</h3>
<p>The badges next to each table field are based on the <i>live GPU table</i>,
not on the file you opened. <b>on GPU</b> means the value shown is what the
card currently reports. <b>not applied</b> means the editor value differs from
the GPU. <b>Apply to copy only</b> deliberately changes the file and leaves
those values marked "not applied". This is why loading a saved
<code>.bin</code> no longer pretends its values are already active.</p>

<h2>Other options</h2>
<h3>Board power limit (SocketPowerLimitAc/Dc)</h3>
<p>Total board power in watts. This is the classic UPP/MPT use case and does
work on Navi 2x. Raising it gives the card more boost headroom (more
heat/noise), lowering it cuts power and a little performance. TDP is the
overall board cap, so it is intentionally excluded from the per-option
power-saving tips. Lowering it 10-20 % below stock is the simplest way to cut
power and heat; keep enough headroom for stability and cooling.</p>

<h3>TDC limits</h3>
<p>Current ceilings (amperes) for the GPU core and SoC VRMs. They protect the
VRM from overcurrent. Power-saving tip: lowering them 5-10 % caps current and
power; too low throttles or causes instability.</p>

<h3>Edge temperature limit</h3>
<p>The edge-sensor temperature where firmware starts throttling (whole °C in
the table). Power-saving tip: a lower limit makes the card throttle sooner,
cutting power and heat at a performance cost; keep a safe margin and do not go
below ~80 °C. The driver still enforces its own hotspot/junction limits
(typically 110 °C), which you should not try to defeat.</p>

<h3>Fan settings</h3>
<p>Start/stop/target temperatures and the maximum RPM. The amdgpu driver's
hwmon fan control usually has the final say on RDNA 2, so these values are
often ignored. Power tip: fan changes save only a little power; use them for
noise. For real savings, lower voltage or current. Use the fan controls of
your desktop tools if you need a custom curve.</p>

<h3>Restore default GPU values</h3>
<p>This action in the Profiles tab does both at once: it resets the live
OverDrive offset/clocks/power limit and it extracts the PowerPlay table from
the card's VBIOS ROM, then uploads that stock table. Reading the ROM and
writing the table need root, so expect a polkit prompt. If the ROM cannot be
read, the app still resets OverDrive and tells you to reboot for a stock
table.</p>

<h2>Requirements (Ubuntu, Debian, Fedora, Arch and others)</h2>
<h3>OverDrive kernel parameter (all distributions)</h3>
<p><b>OverDrive must be enabled</b> with the kernel parameter
<code>amdgpu.ppfeaturemask=0xffffffff</code>. The important bit is
<code>0x4000</code> (<code>PP_OVERDRIVE_MASK</code>). Check it with:</p>
<pre>cat /sys/module/amdgpu/parameters/ppfeaturemask</pre>
<p><b>GRUB (Ubuntu, Debian, Fedora, Arch):</b> add the parameter to
<code>GRUB_CMDLINE_LINUX_DEFAULT</code> in <code>/etc/default/grub</code>, then
run <code>sudo update-grub</code> (Ubuntu/Debian) or
<code>sudo grub-mkconfig -o /boot/grub/grub.cfg</code> (Fedora/Arch).<br>
<b>systemd-boot:</b> add it to the kernel options in
<code>/boot/loader/entries/*.conf</code>, or edit
<code>/etc/kernel/cmdline</code> and re-run your initramfs/bootloader
generator. CachyOS, Bazzite and other derivative tools can also add kernel
parameters.</p>

<h3>Packages</h3>
<ul>
<li><b>Ubuntu / Debian:</b>
<code>sudo apt install python3-pyqt6 policykit-1</code>.
On releases without a PyQt6 package, use a virtual environment:
<code>python3 -m venv .venv &amp;&amp; .venv/bin/pip install PyQt6</code>.</li>
<li><b>Fedora:</b> <code>sudo dnf install python3-pyqt6 polkit</code>.</li>
<li><b>Arch / CachyOS / Manjaro:</b>
<code>sudo pacman -S python-pyqt6 polkit</code>.</li>
<li><b>openSUSE:</b> <code>sudo zypper install python3-PyQt6 polkit</code>.</li>
</ul>
<p>All of them need a running polkit authentication agent for <b>pkexec</b>
(KDE, GNOME and XFCE provide one). If pkexec is missing or the prompt does not
appear, start the app with <code>sudo upp-gui</code> (or
<code>sudo python3 upp_gui.py</code> from the source folder); the code falls
back to <code>sudo -n</code> when it is already running as root or when
passwordless sudo is configured.</p>

<h3>Installing</h3>
<p>From the project folder, <code>./install.sh</code> installs upp-gui for the
current user under <code>~/.local</code>. Use
<code>sudo ./install.sh --system</code> (or just <code>sudo ./install.sh</code>)
for a system-wide copy under <code>/usr/local</code>. The installer creates the
<code>upp-gui</code> launcher, desktop entry and icon; the Python source still
runs directly with <code>python3 upp_gui.py</code>. On KDE Plasma, log out and
back in (or run <code>kbuildsycoca6</code>) if the new menu entry does not
appear immediately. <code>./uninstall.sh</code> removes the installed files,
desktop entry, icon and autostart entry, but keeps saved profiles and settings;
add <code>--purge</code> to delete those too. Use
<code>sudo ./uninstall.sh --system</code> for a system-wide copy.</p>

<h3>UPP</h3>
<p>UPP is bundled in <code>vendor/</code>; no pip install is needed. If a
system <code>upp</code> is on <code>$PATH</code> it is preferred, and the GUI
automatically falls back to the bundled copy when the system version is too
old for the card's table revision.</p>

<h2>Suggested workflow</h2>
<ol>
<li>Close games and note the current power draw, temperature and clocks in
the sensor strip. A table backup is made automatically before the first
upload.</li>
<li>If you only want less heat: lower the board power limit (for example
10-20 % below stock). For undervolting, lower the core and SoC voltage
clamps in 10-25 mV steps, or the per-state memory voltages in 10-20 mV steps.</li>
<li>Test with a real load for 20-30 minutes (game, Unigine, vkcube, or
<code>stress-ng --gpu 1</code>). If it is stable, go another -10 to -25 mV.
If you see artifacts or the driver resets, back off 10-25 mV.</li>
<li>Watch for errors:<br>
<code>journalctl -k -b | grep -iE 'amdgpu.*(error|ring|reset)'</code><br>
<code>cat /sys/class/drm/card*/device/pp_od_clk_voltage</code></li>
<li>Everything here is runtime-only: a reboot restores the VBIOS defaults.
"Restore backup..." and "Restore default GPU values" undo changes without
rebooting. A table upload briefly resets the GPU,
so the screen may flash.</li>
<li>When a tune is stable for several sessions, save it as a profile. Only
after it has survived a real load and a reboot should you mark it as the
default (software boot) profile.</li>
</ol>

<h2>Important warnings</h2>
<p style="color:#c2740c;"><b>Do not increase voltages.</b> On this card there
is no supported way to raise VDDGFX/MVDD, and forcing values can damage the
VRM or the memory. Do not lower the junction temperature limit. Very low
power limits with high clocks can make the card unstable in ways that look
like a hardware fault.</p>
<p style="color:#c2740c;">Lowering MVDD/VDDCI (including the per-state DPM
values) can corrupt data before it produces any visible symptom. Test memory
stability after changing them, and never mark an untested profile as the
software-boot profile.</p>
<p style="color:#c2740c;">This software is provided as-is, without warranty.
You are responsible for what you write to your hardware.</p>

<p>UPP is GPL-3.0 software by sibradzic:
<a href="https://github.com/sibradzic/upp">github.com/sibradzic/upp</a>.
The bundled copy lives in <code>vendor/</code> with its license in
<code>vendor/UPP-LICENSE</code>.</p>
</body></html>
"""


def main():
    autostart = "--autostart" in sys.argv[1:]
    safe_mode = "--safe-mode" in sys.argv[1:]
    app = QApplication(sys.argv)
    # Fusion gives the same control proportions on every desktop, so the
    # theme and the fixed-width numeric fields render consistently.
    app.setStyle("Fusion")
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    app.setDesktopFileName("upp-gui")
    icon, icon_path = build_app_icon()
    app.setWindowIcon(icon)
    install_desktop_entry(icon_path)
    window = MainWindow(autostart=autostart, safe_mode=safe_mode)
    if not autostart or window.tray_icon is None:
        window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
