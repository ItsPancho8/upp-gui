#!/usr/bin/env bash
#
# Remove an upp-gui installation.  Saved profiles and settings are kept
# unless --purge is given.
#
set -euo pipefail

APP_TITLE="UPP GUI"
SRC_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"

MODE="user"
MODE_SET=0
PREFIX=""
PURGE=0
DRY_RUN=0
REMOVED=0

usage() {
    cat <<'EOF'
Usage: ./uninstall.sh [options]

Removes upp-gui, its launcher, desktop entry, autostart entry and icon files.
By default it removes the per-user installation in ~/.local. Run it with sudo,
or pass --system, to remove a system-wide installation in /usr/local.

Options:
  --user              Remove the per-user installation (default).
  --system            Remove the system-wide installation (default with sudo).
  --prefix PATH       Remove an installation under PATH.
  --purge             Also delete saved profiles, backups, settings and cache.
  --dry-run           Show what would be removed without deleting anything.
  -h, --help          Show this help.

Environment:
  DESTDIR=/staging/root  Operate on a staged installation tree.

Saved profiles and settings live in ~/.local/share/upp-gui and are kept
unless --purge is used.
EOF
}

die() {
    printf 'uninstall.sh: %s\n' "$*" >&2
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
        --purge)
            PURGE=1
            ;;
        --dry-run)
            DRY_RUN=1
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

# sudo without an explicit mode should act on the system installation.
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
    die "system uninstall needs root; run: sudo $0 --system"
fi

APP_DIR="$PREFIX/lib/upp-gui"
BIN_DIR="$PREFIX/bin"
DESKTOP_DIR="$PREFIX/share/applications"
ICON_THEME_DIR="$PREFIX/share/icons/hicolor"
LAUNCHER="$BIN_DIR/upp-gui"
DESKTOP_FILE="$DESKTOP_DIR/upp-gui.desktop"

# When uninstalling a system copy with sudo, clean the invoking user's
# desktop/autostart files and icon copies too.
if [ "$(id -u)" -eq 0 ] && [ -n "${SUDO_USER:-}" ] &&
    [ "$SUDO_USER" != "root" ]; then
    USER_HOME="$(getent passwd "$SUDO_USER" 2>/dev/null | cut -d: -f6)"
    [ -n "$USER_HOME" ] || USER_HOME="/home/$SUDO_USER"
else
    USER_HOME="$HOME"
fi

USER_DATA_HOME="${XDG_DATA_HOME:-$USER_HOME/.local/share}"
USER_CONFIG_HOME="${XDG_CONFIG_HOME:-$USER_HOME/.config}"
USER_CACHE_HOME="${XDG_CACHE_HOME:-$USER_HOME/.cache}"
USER_DESKTOP="$USER_DATA_HOME/applications/upp-gui.desktop"
USER_AUTOSTART="$USER_CONFIG_HOME/autostart/upp-gui.desktop"
USER_ICON_ROOT="$USER_DATA_HOME/icons/hicolor"
USER_DATA_DIR="$USER_DATA_HOME/upp-gui"
USER_CACHE_DIR="$USER_CACHE_HOME/upp-gui"

# Only touch the user's menu/autostart files when removing the per-user
# installation or when cleaning up after a system-wide uninstall.  A custom
# prefix may coexist with a working per-user install.
CLEAN_USER_FILES=0
if [ -z "$DESTDIR" ]; then
    if [ "$PREFIX" = "$USER_HOME/.local" ] || [ "$MODE" = "system" ]; then
        CLEAN_USER_FILES=1
    fi
fi

stage() {
    printf '%s%s' "$DESTDIR" "$1"
}

remove_file() {
    local path="$1"
    if [ -e "$path" ] || [ -L "$path" ]; then
        if [ "$DRY_RUN" -eq 1 ]; then
            printf 'Would remove %s\n' "$path"
        else
            rm -f -- "$path"
            printf 'Removed %s\n' "$path"
        fi
        REMOVED=$((REMOVED + 1))
    fi
}

remove_tree() {
    local path="$1"
    if [ -e "$path" ] || [ -L "$path" ]; then
        if [ "$DRY_RUN" -eq 1 ]; then
            printf 'Would remove %s\n' "$path"
        else
            rm -rf -- "$path"
            printf 'Removed %s\n' "$path"
        fi
        REMOVED=$((REMOVED + 1))
    fi
}

remove_file "$(stage "$LAUNCHER")"
remove_file "$(stage "$DESKTOP_FILE")"
remove_tree "$(stage "$APP_DIR")"

for size in 16 22 24 32 48 64 128 256; do
    remove_file "$(stage "$ICON_THEME_DIR")/${size}x${size}/apps/upp-gui.png"
done
remove_file "$(stage "$ICON_THEME_DIR")/scalable/apps/upp-gui.svg"

if [ "$CLEAN_USER_FILES" -eq 1 ]; then
    if [ "$USER_DESKTOP" != "$(stage "$DESKTOP_FILE")" ]; then
        remove_file "$USER_DESKTOP"
    fi
    remove_file "$USER_AUTOSTART"
    if [ "$USER_ICON_ROOT" != "$(stage "$ICON_THEME_DIR")" ]; then
        for size in 16 22 24 32 48 64 128 256; do
            remove_file "$USER_ICON_ROOT/${size}x${size}/apps/upp-gui.png"
        done
        remove_file "$USER_ICON_ROOT/scalable/apps/upp-gui.svg"
    fi
    remove_tree "$USER_CACHE_DIR"
fi

if [ "$PURGE" -eq 1 ] && [ -z "$DESTDIR" ]; then
    remove_tree "$USER_DATA_DIR"
fi

if [ -z "$DESTDIR" ] && [ "$DRY_RUN" -eq 0 ]; then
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

if [ "$REMOVED" -eq 0 ]; then
    printf 'No %s installation was found under %s%s.\n' \
        "$APP_TITLE" "$DESTDIR" "$PREFIX"
    exit 0
fi

if [ "$DRY_RUN" -eq 1 ]; then
    printf '\n%s would be removed from %s%s.\n' \
        "$APP_TITLE" "$DESTDIR" "$PREFIX"
else
    printf '\n%s was removed from %s%s.\n' \
        "$APP_TITLE" "$DESTDIR" "$PREFIX"
fi

if [ -z "$DESTDIR" ]; then
    if [ "$PURGE" -eq 1 ]; then
        if [ "$DRY_RUN" -eq 1 ]; then
            printf 'Saved profiles, backups and settings would be removed from %s.\n' \
                "$USER_DATA_DIR"
        else
            printf 'Saved profiles, backups and settings were removed from %s.\n' \
                "$USER_DATA_DIR"
        fi
    elif [ -d "$USER_DATA_DIR" ]; then
        printf 'Saved profiles and settings were kept in %s.\n' "$USER_DATA_DIR"
    fi
fi

if [ "$DRY_RUN" -eq 1 ]; then
    printf 'Dry run: nothing was deleted.\n'
fi
