#!/bin/sh
# Adds Photo Selector to the app menu for the current user.
# The menu entry points at this folder, so run it again if you move the folder.
set -eu
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
apps="${XDG_DATA_HOME:-$HOME/.local/share}/applications"

/usr/bin/python3 - <<'PY' || { echo "GTK 4.14 or newer with Python bindings is required. On Ubuntu 24.04: sudo apt install python3-gi gir1.2-gtk-4.0" >&2; exit 1; }
import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk
raise SystemExit(Gtk.check_version(4, 14, 0) is not None)
PY

mkdir -p "$apps"
cat > "$apps/photo-selector.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Photo Selector
Comment=Swipe through photos and copy the ones to keep
Exec=/usr/bin/python3 "$here/photo_selector.py"
Icon=$here/icon-camera-tomato.svg
Terminal=false
Categories=Graphics;
StartupWMClass=io.local.PhotoSelector
EOF
echo "Installed. Look for Photo Selector in your app menu."
