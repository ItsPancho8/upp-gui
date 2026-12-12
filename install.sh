#!/usr/bin/env bash
#
# Install upp-gui as a normal desktop application while keeping the source
# runnable with: python3 upp_gui.py
#
set -euo pipefail

APP_NAME="upp-gui"
APP_TITLE="UPP GUI"
SRC_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"

MODE="user"
MODE_SET=0
PREFIX=""
UNINSTALL=0
SKIP_DEPS=0

usage() {
    cat <<'EOF'
Usage: ./install.sh [options]

Installs upp-gui, its launcher, icon and desktop entry. The Python source
stays runnable from the project folder with: python3 upp_gui.py

Run this script as a normal user for a per-user install, or with sudo for a
system-wide install. sudo without an explicit mode defaults to --system.

Options:
  --user              Install for the current user (default).
  --system            Install system-wide (usually needs sudo; default with sudo).
  --prefix PATH       Install under PATH instead of ~/.local or /usr/local.
  --uninstall         Shortcut for uninstall.sh (keeps profiles/settings).
  --skip-deps         Do not check for python3/PyQt6 (useful for packaging).
  -h, --help          Show this help.

For --dry-run, --purge and detailed removal options, use ./uninstall.sh.

Environment:
  PYTHON=/path/to/python   Python interpreter to embed in the launcher.
  DESTDIR=/staging/root    Stage files under this directory (packaging).
EOF
}

die() {
    printf 'install.sh: %s\n' "$*" >&2
    exit 1
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --user)
            MODE="user"
            MODE_SET=1
            ;;
        --system)
            MODE="system"
            MODE_SET=1
            ;;
        --prefix)
            [ "$#" -ge 2 ] || die "--prefix needs a path"
            PREFIX="$2"
            shift
            ;;
        --prefix=*)
            PREFIX="${1#*=}"
            ;;
        --uninstall)
            UNINSTALL=1
            ;;
        --skip-deps)
            SKIP_DEPS=1
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            die "unknown option: $1 (use --help)"
            ;;
    esac
    shift
done

# Running the installer through sudo should install system-wide, not into
# root's home directory.  An explicit --user or --prefix still wins.
if [ "$MODE_SET" -eq 0 ] && [ "$(id -u)" -eq 0 ]; then
    MODE="system"
fi

if [ -z "$PREFIX" ]; then
    if [ "$MODE" = "system" ]; then
        PREFIX="/usr/local"
    else
        PREFIX="$HOME/.local"
    fi
fi

PREFIX="${PREFIX%/}"
case "$PREFIX" in
    /*) ;;
    *) die "the prefix must be an absolute path: $PREFIX" ;;
esac

DESTDIR="${DESTDIR:-}"
DESTDIR="${DESTDIR%/}"

if [ "$MODE" = "system" ] && [ -z "$DESTDIR" ] && [ "$(id -u)" -ne 0 ]; then
    die "system install needs root; run: sudo $0 --system"
fi

APP_DIR="$PREFIX/lib/upp-gui"
BIN_DIR="$PREFIX/bin"
DESKTOP_DIR="$PREFIX/share/applications"
ICON_THEME_DIR="$PREFIX/share/icons/hicolor"
LAUNCHER="$BIN_DIR/upp-gui"
DESKTOP_FILE="$DESKTOP_DIR/upp-gui.desktop"
ICON_FILE="$ICON_THEME_DIR/48x48/apps/upp-gui.png"
ICON_VALUE="$ICON_FILE"
case "$PREFIX" in
    "$HOME/.local"|/usr/local|/usr)
        # These prefixes are in the normal XDG icon search path, so a theme
        # icon name works and Plasma can cache it properly.
        ICON_VALUE="upp-gui"
        ;;
    *)
        # Outside the standard XDG directories, use an absolute PNG path.
        ICON_VALUE="$APP_DIR/icons/hicolor/48x48/apps/upp-gui.png"
        ;;
esac

stage() {
    printf '%s%s' "$DESTDIR" "$1"
}

if [ "$UNINSTALL" -eq 1 ]; then
    [ -x "$SRC_DIR/uninstall.sh" ] ||
        die "uninstall.sh was not found next to this script"
    if [ -n "$DESTDIR" ]; then
        export DESTDIR
    fi
    exec "$SRC_DIR/uninstall.sh" "--$MODE" --prefix "$PREFIX"
fi

[ -f "$SRC_DIR/upp_gui.py" ] ||
    die "upp_gui.py was not found next to this script"
[ -f "$SRC_DIR/upp-gui.svg" ] ||
    die "upp-gui.svg was not found next to this script"
[ -f "$SRC_DIR/icons/hicolor/48x48/apps/upp-gui.png" ] ||
    die "the installed icon sizes were not found under icons/"
[ -f "$SRC_DIR/vendor/upp/upp.py" ] ||
    die "the bundled UPP source was not found under vendor/"

if [ -n "${PYTHON:-}" ]; then
    command -v "$PYTHON" >/dev/null 2>&1 ||
        die "PYTHON=$PYTHON was not found"
    PYTHON_BIN="$(command -v "$PYTHON")"
else
    command -v python3 >/dev/null 2>&1 ||
        die "python3 was not found; install Python 3 first"
    PYTHON_BIN="$(command -v python3)"
fi
case "$PYTHON_BIN" in
    /*) ;;
    *)
        PYTHON_BIN="$(
            CDPATH= cd -- "$(dirname -- "$PYTHON_BIN")" &&
                printf '%s/%s' "$PWD" "$(basename -- "$PYTHON_BIN")"
        )"
        ;;
esac

if [ "$SKIP_DEPS" -eq 0 ]; then
    if ! "$PYTHON_BIN" -c 'import PyQt6' >/dev/null 2>&1; then
        cat >&2 <<EOF
install.sh: PyQt6 is missing for $PYTHON_BIN

Install it with your package manager, for example:
  Arch / CachyOS / Manjaro : sudo pacman -S python-pyqt6
  Debian / Ubuntu          : sudo apt install python3-pyqt6
  Fedora                   : sudo dnf install python3-pyqt6
  openSUSE                 : sudo zypper install python3-PyQt6

Or install with a virtual environment and pass its interpreter:
  PYTHON=.venv/bin/python ./install.sh --user
EOF
        exit 1
    fi
    command -v pkexec >/dev/null 2>&1 || {
        printf 'Warning: pkexec was not found. Root writes will need sudo.\n' >&2
    }
fi

VERSION="$(
    sed -n 's/^APP_VERSION = "\([^"]*\)"$/\1/p' "$SRC_DIR/upp_gui.py" |
        head -n 1
)"
[ -n "$VERSION" ] || VERSION="unknown"

if [ -n "$DESTDIR" ]; then
    mkdir -p "$(stage "$APP_DIR")" "$(stage "$BIN_DIR")" \
        "$(stage "$DESKTOP_DIR")" "$(stage "$ICON_THEME_DIR")"
else
    install -d "$APP_DIR" "$BIN_DIR" "$DESKTOP_DIR" "$ICON_THEME_DIR"
fi

install -m 0644 "$SRC_DIR/upp_gui.py" "$(stage "$APP_DIR/upp_gui.py")"
install -m 0644 "$SRC_DIR/upp-gui.svg" "$(stage "$APP_DIR/upp-gui.svg")"
if [ -f "$SRC_DIR/README.md" ]; then
    install -m 0644 "$SRC_DIR/README.md" "$(stage "$APP_DIR/README.md")"
fi
rm -rf "$(stage "$APP_DIR")/vendor"
cp -a "$SRC_DIR/vendor" "$(stage "$APP_DIR")/"
find "$(stage "$APP_DIR")/vendor" -type d -name __pycache__ \
    -prune -exec rm -rf {} + 2>/dev/null || true
rm -rf "$(stage "$APP_DIR")/icons"
cp -a "$SRC_DIR/icons" "$(stage "$APP_DIR")/"

# Install raster icon sizes in the hicolor theme.  Plasma picks a PNG at the
# requested menu size instead of relying on an absolute SVG path.
cp -a "$SRC_DIR/icons/hicolor/." "$(stage "$ICON_THEME_DIR")/"
rm -f "$(stage "$ICON_THEME_DIR")/scalable/apps/upp-gui.svg"

cat > "$(stage "$LAUNCHER")" <<EOF
#!/bin/sh
exec "$PYTHON_BIN" "$APP_DIR/upp_gui.py" "\$@"
EOF
chmod 0755 "$(stage "$LAUNCHER")"

cat > "$(stage "$DESKTOP_FILE")" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=$APP_TITLE
GenericName=AMD Radeon PowerPlay editor
Comment=Tune Radeon voltages, clocks, power limits and PowerPlay table
Exec="$LAUNCHER" %U
TryExec=$LAUNCHER
Path=$APP_DIR
Icon=$ICON_VALUE
Terminal=false
Categories=System;HardwareSettings;
StartupWMClass=upp-gui
Keywords=amd;radeon;gpu;undervolt;overclock;powerplay;upp;
EOF

if [ -z "$DESTDIR" ]; then
    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true
    fi
    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
        gtk-update-icon-cache -q "$PREFIX/share/icons/hicolor" \
            >/dev/null 2>&1 || true
    fi
    if [ "$(id -u)" -ne 0 ] &&
        command -v kbuildsycoca6 >/dev/null 2>&1; then
        kbuildsycoca6 --noincremental >/dev/null 2>&1 || true
    fi
fi

printf 'Installed %s %s\n' "$APP_TITLE" "$VERSION"
printf '  Application : %s%s\n' "$DESTDIR" "$APP_DIR"
printf '  Launcher    : %s%s\n' "$DESTDIR" "$LAUNCHER"
printf '  Desktop file: %s%s\n' "$DESTDIR" "$DESKTOP_FILE"
printf '  Icon        : %s%s\n' "$DESTDIR" "$ICON_FILE"
printf '\nRun it from the application menu (search for "UPP GUI") or with: %s\n' \
    "$LAUNCHER"
if [ "$MODE" = "system" ]; then
    printf 'If the menu entry does not appear, log out and back in, or run '
    printf 'kbuildsycoca6 as your desktop user.\n'
fi
printf 'The source folder is still usable with: python3 upp_gui.py\n'
case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *) printf 'Note: %s is not in PATH; use the launcher path above.\n' \
        "$BIN_DIR" ;;
esac
