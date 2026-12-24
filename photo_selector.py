#!/usr/bin/python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Tarobroccoli
"""Phomato: swipe through a folder and copy the photos worth keeping.

Right = keep (copied to the destination), left = discard (nothing happens),
up = undecided (back into the pile at random), down = undo.
Source photos are only ever read, never moved, changed or deleted.
"""
import ctypes
import filecmp
import functools
import hashlib
import itertools
import json
import math
import os
import random
import re
import shutil
import tempfile
import threading
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import gi


def load_font(path):
    """Make a bundled font usable by this program only, without installing it."""
    try:
        fontconfig = ctypes.CDLL("libfontconfig.so.1")
        fontconfig.FcConfigAppFontAddFile.argtypes = [ctypes.c_void_p,
                                                      ctypes.c_char_p]
        fontconfig.FcConfigAppFontAddFile(None, os.fsencode(path))
    except (OSError, AttributeError) as error:
        print(f"handwriting font not loaded: {error}")


# Must happen before GTK sets up its fonts.
load_font(Path(__file__).resolve().parent / "fonts" / "xkcd-script.ttf")

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Graphene", "1.0")
gi.require_version("Gsk", "4.0")
from gi.repository import (  # noqa: E402
    Gdk, GdkPixbuf, Gio, GLib, Graphene, Gsk, Gtk, Pango)

# The app was first called Photo Selector. These two keep the old name so that
# saved progress and pinned launchers still work.
APP_ID = "io.local.PhotoSelector"
CONFIG_DIR = Path(GLib.get_user_config_dir()) / "photo-selector"
EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".avif",
              ".bmp", ".gif", ".tif", ".tiff"}
MAX_PIXELS = 1920       # longest side of a decoded preview
PRELOAD = 3             # photos decoded ahead and shown as previews
SWIPE_DISTANCE = 120    # px dragged before a release counts as a decision
FLY_SECONDS = 0.18


# ---------------------------------------------------------------- file logic

def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def read_json(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def natural_key(name):
    return [(0, int(part), "") if part.isdecimal() else (1, 0, part.lower())
            for part in re.split(r"(\d+)", name) if part]


def list_photos(folder):
    return sorted((p.name for p in Path(folder).iterdir()
                   if p.suffix.lower() in EXTENSIONS
                   and not p.name.startswith(".") and p.is_file()),
                  key=natural_key)


class Session:
    """Decisions for one source/destination pair, saved after every swipe."""

    def __init__(self, source, dest, config_dir=CONFIG_DIR):
        self.source = Path(source).expanduser().resolve()
        self.dest = Path(dest).expanduser().resolve()
        if self.source == self.dest:
            raise ValueError("The two folders must be different.")
        photos = list_photos(self.source)
        if not photos:
            raise ValueError("No photos in this folder (subfolders are not searched).")
        self.dest.mkdir(parents=True, exist_ok=True)

        key = hashlib.sha256(f"{self.source}\0{self.dest}".encode()).hexdigest()
        self.state_file = Path(config_dir) / "sessions" / f"{key[:20]}.json"
        present = set(photos)
        state = read_json(self.state_file)
        self.history = [h for h in state.get("history", [])
                        if h["name"] in present]
        decided = {h["name"] for h in self.history}
        # Saved order first (it may be shuffled), then photos added since.
        order = dict.fromkeys(state.get("queue", []) + photos)
        self.queue = deque(n for n in order
                           if n in present and n not in decided)
        self.shuffled = []  # (len(history) at the time, name), for undo
        self.total = len(photos)

    @property
    def current(self):
        return self.queue[0] if self.queue else None

    @property
    def kept(self):
        return sum(h["keep"] for h in self.history)

    def decide(self, keep):
        name = self.queue[0]
        entry = {"name": name, "keep": keep}
        if keep:
            entry.update(self._copy(name))
        self.history.append(entry)
        self.queue.popleft()
        self._save()

    def shuffle(self):
        """Put the undecided photo back at random, past the previews if possible."""
        if len(self.queue) < 2:
            return False
        name = self.queue.popleft()
        first = min(PRELOAD + 1, len(self.queue))
        self.queue.insert(random.randint(first, len(self.queue)), name)
        self.shuffled.append((len(self.history), name))
        self._save()
        return True

    @property
    def can_undo(self):
        return bool(self.history or self.shuffled)

    def undo(self):
        """Take back the last step, removing a copy only if we made it."""
        if self.shuffled and self.shuffled[-1][0] == len(self.history):
            _count, name = self.shuffled.pop()
            self.queue.remove(name)
            self.queue.appendleft(name)
            self._save()
            return True
        if not self.history:
            return False
        entry = self.history[-1]
        if entry.get("created"):
            copy = self.dest / entry["copy"]
            try:
                info = copy.stat()
                if [info.st_size, info.st_mtime_ns] == entry["stamp"]:
                    copy.unlink()
            except FileNotFoundError:
                pass
        self.history.pop()
        self.queue.appendleft(entry["name"])
        self._save()
        return True

    def _save(self):
        write_json(self.state_file, {"source": str(self.source),
                                     "dest": str(self.dest),
                                     "history": self.history,
                                     "queue": list(self.queue)})

    def _copy(self, name):
        source = self.source / name
        target = self.dest / name
        number = 1
        while target.exists():
            if filecmp.cmp(source, target, shallow=False):
                return {"copy": target.name, "created": False}
            target = self.dest / f"{Path(name).stem}_{number}{Path(name).suffix}"
            number += 1
        # Copy under a temporary name so a full disk never leaves half a photo.
        fd, tmp = tempfile.mkstemp(prefix=".photo-selector-", dir=self.dest)
        os.close(fd)
        try:
            shutil.copy2(source, tmp)
            os.replace(tmp, target)
        except BaseException:
            os.unlink(tmp)
            raise
        info = target.stat()
        return {"copy": target.name, "created": True,
                "stamp": [info.st_size, info.st_mtime_ns]}


# ------------------------------------------------------------------- preview

def load_texture(path):
    path = str(path)
    _fmt, width, height = GdkPixbuf.Pixbuf.get_file_info(path)
    if max(width, height) > MAX_PIXELS:
        pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(
            path, MAX_PIXELS, MAX_PIXELS, True)
    else:
        pixbuf = GdkPixbuf.Pixbuf.new_from_file(path)
    return Gdk.Texture.new_for_pixbuf(pixbuf.apply_embedded_orientation())


class Loader:
    """Decodes the next few photos in the background."""

    def __init__(self, on_ready):
        self.on_ready = on_ready
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.lock = threading.Lock()
        self.wanted = set()
        self.pending = set()
        self.cache = OrderedDict()  # path -> texture, or None if unreadable

    def want(self, paths):
        with self.lock:
            self.wanted = set(paths)
        for path in paths:
            if path in self.cache:
                self.cache.move_to_end(path)
            elif path not in self.pending:
                self.pending.add(path)
                self.pool.submit(self._work, path)
        while len(self.cache) > PRELOAD + 3:
            self.cache.popitem(last=False)

    def _work(self, path):
        with self.lock:
            needed = path in self.wanted
        texture = None
        if needed:
            try:
                texture = load_texture(path)
            except Exception as error:  # any decoder failure: show a message
                print(f"cannot open {path}: {error}")
        GLib.idle_add(self._done, path, needed, texture)

    def _done(self, path, loaded, texture):
        self.pending.discard(path)
        if loaded:
            self.cache[path] = texture
        self.on_ready(path)
        return GLib.SOURCE_REMOVE


# --------------------------------------------------------- hand-drawn widgets

def rgba(text):
    color = Gdk.RGBA()
    color.parse(text)
    return color


PAPER = rgba("#ffffff")
INK = rgba("#222222")
FAINT = rgba("#b5b5b5")
TOMATO = rgba("#ef4026")        # "tomato" in the xkcd colour survey
TOMATO_DARK = rgba("#c92f18")
BLUSH = rgba("#fdece8")


@functools.lru_cache(maxsize=256)
def wobbly_line(x1, y1, x2, y2, seed=0):
    """A straight line as drawn by a slightly unsteady hand."""
    rng = random.Random(f"{seed}/{x1 < x2}/{y1 < y2}/{x1 > x2}")
    length = max(math.hypot(x2 - x1, y2 - y1), 1)
    ux, uy = (x2 - x1) / length, (y2 - y1) / length
    waves = [(rng.uniform(0.5, 0.9), rng.uniform(70, 130), rng.uniform(0, 6.28)),
             (rng.uniform(0.2, 0.4), rng.uniform(18, 34), rng.uniform(0, 6.28))]
    builder = Gsk.PathBuilder.new()
    steps = max(int(length / 7), 2)
    for i in range(steps + 1):
        along = length * i / steps
        off = sum(a * math.sin(along / wl * 6.28 + ph) for a, wl, ph in waves)
        x, y = x1 + ux * along - uy * off, y1 + uy * along + ux * off
        (builder.line_to if i else builder.move_to)(x, y)
    return builder.to_path()


def pen(width):
    stroke = Gsk.Stroke.new(width)
    stroke.set_line_cap(Gsk.LineCap.ROUND)
    stroke.set_line_join(Gsk.LineJoin.ROUND)
    return stroke


def draw_line(snapshot, x1, y1, x2, y2, color=INK, width=2.0, seed=0):
    path = wobbly_line(round(x1), round(y1), round(x2), round(y2), seed)
    snapshot.append_stroke(path, pen(width), color)


def draw_box(snapshot, x, y, w, h, color=INK, width=2.0, fill=None, seed=0):
    if fill:
        snapshot.append_color(fill, Graphene.Rect().init(x, y, w, h))
    # One stroke per side: cheap to redraw, and corners overlap like ink.
    draw_line(snapshot, x, y, x + w, y, color, width, seed)
    draw_line(snapshot, x + w, y, x + w, y + h, color, width, seed + 1)
    draw_line(snapshot, x + w, y + h, x, y + h, color, width, seed + 2)
    draw_line(snapshot, x, y + h, x, y, color, width, seed + 3)


def draw_outline(widget, snapshot, color, width, fill, seed):
    """Box around the whole widget; get_width() would leave out the padding."""
    _ok, box = widget.compute_bounds(widget)
    draw_box(snapshot, box.get_x() + 3, box.get_y() + 3, box.get_width() - 6,
             box.get_height() - 6, color, width, fill, seed)


class SketchButton(Gtk.Button):
    """Hand-drawn button. Primary buttons are filled with tomato."""

    def __init__(self, label, primary=False, **kwargs):
        super().__init__(label=label, **kwargs)
        self.primary = primary
        self.seed = len(label)
        self.set_css_classes(["sketch", "primary"] if primary else ["sketch"])
        self.connect("state-flags-changed", lambda *_a: self.queue_draw())

    def do_snapshot(self, snapshot):
        flags = self.get_state_flags()
        hover = bool(flags & Gtk.StateFlags.PRELIGHT)
        disabled = bool(flags & Gtk.StateFlags.INSENSITIVE)
        edge, fill = INK, PAPER
        if disabled:
            edge = FAINT
        elif self.primary:
            fill = TOMATO_DARK if hover else TOMATO
        elif hover:
            fill = BLUSH
        width = 3.5 if flags & Gtk.StateFlags.FOCUS_VISIBLE else 2
        draw_outline(self, snapshot, edge, width, fill, self.seed)
        Gtk.Button.do_snapshot(self, snapshot)


class SketchEntry(Gtk.Entry):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.connect("state-flags-changed", lambda *_a: self.queue_draw())

    def do_snapshot(self, snapshot):
        focused = self.get_state_flags() & Gtk.StateFlags.FOCUS_WITHIN
        draw_outline(self, snapshot, TOMATO if focused else INK, 2, PAPER, 5)
        Gtk.Entry.do_snapshot(self, snapshot)


class SketchProgress(Gtk.Widget):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.fraction = 0.0

    def set_fraction(self, fraction):
        self.fraction = fraction
        self.queue_draw()

    def do_snapshot(self, snapshot):
        w, h = self.get_width() - 6, self.get_height() - 6
        snapshot.append_color(
            TOMATO, Graphene.Rect().init(3, 3, w * self.fraction, h))
        draw_box(snapshot, 3, 3, w, h, seed=9)


class Doodle(Gtk.Widget):
    """A stick figure holding up a photo next to the pile."""

    def __init__(self):
        super().__init__(width_request=230, height_request=150,
                         halign=Gtk.Align.CENTER)

    def do_snapshot(self, s):
        head = Gsk.PathBuilder.new()
        head.add_circle(Graphene.Point().init(70, 34), 17)
        s.append_stroke(head.to_path(), pen(2.5), INK)
        for i, line in enumerate(((70, 51, 70, 100), (70, 100, 54, 143),
                                  (70, 100, 87, 143), (70, 64, 48, 88),
                                  (70, 64, 104, 48))):
            draw_line(s, *line, width=2.5, seed=20 + i)
        draw_box(s, 104, 22, 40, 30, fill=TOMATO, seed=30)
        for i, (x, y) in enumerate(((166, 116), (172, 104), (163, 92))):
            draw_box(s, x, y, 44, 28, fill=PAPER, seed=40 + i)
        draw_line(s, 20, 145, 218, 145, seed=50)


class Card(Gtk.Widget):
    """Draws the current photo, following the drag, and the one flying away."""

    def __init__(self):
        super().__init__(hexpand=True, vexpand=True,
                         overflow=Gtk.Overflow.HIDDEN)
        self.texture = None
        self.broken = False  # draw a crossed-out panel instead of a photo
        self.offset = 0.0
        self.flying = None  # (texture, start offset, x direction, y direction)
        self.fly_start = 0
        self.tick = 0

    def show(self, texture):
        self.texture = texture
        self.offset = 0.0
        self.queue_draw()

    def drag(self, offset):
        self.offset = offset
        self.queue_draw()

    def fly(self, dx, dy=0):
        self.flying = (self.texture, self.offset, dx, dy)
        self.fly_start = GLib.get_monotonic_time()
        if not self.tick:
            self.tick = self.add_tick_callback(self._on_tick)

    def _progress(self):
        elapsed = GLib.get_monotonic_time() - self.fly_start
        return elapsed / 1e6 / FLY_SECONDS

    def _on_tick(self, *_args):
        self.queue_draw()
        if self._progress() < 1:
            return GLib.SOURCE_CONTINUE
        self.flying = None
        self.tick = 0
        return GLib.SOURCE_REMOVE

    def do_snapshot(self, snapshot):
        self._draw(snapshot, self.texture, self.offset)
        if self.flying:
            texture, start, dx, dy = self.flying
            travel = min(self._progress(), 1) * 1.2
            self._draw(snapshot, texture,
                       start + dx * travel * self.get_width(),
                       dy * travel * self.get_height())

    def _draw(self, snapshot, texture, offset, rise=0):
        width, height = self.get_width(), self.get_height()
        if self.broken and texture is None:
            draw_box(snapshot, 4, 4, width - 8, height - 8, FAINT, seed=3)
            draw_line(snapshot, 4, 4, width - 4, height - 4, FAINT)
            draw_line(snapshot, width - 4, 4, 4, height - 4, FAINT)
            return
        if texture is None or not width or not height:
            return
        # Leave a little room for the ink around the photo.
        scale = min((width - 10) / texture.get_width(),
                    (height - 10) / texture.get_height(), 1)
        w, h = texture.get_width() * scale, texture.get_height() * scale
        snapshot.save()
        snapshot.translate(Graphene.Point().init(
            width / 2 + offset, height / 2 + rise))
        snapshot.rotate(offset / width * 12)
        snapshot.append_texture(texture, Graphene.Rect().init(-w / 2, -h / 2, w, h))
        draw_box(snapshot, -w / 2, -h / 2, w, h, width=2.5, seed=1)
        snapshot.restore()


# ------------------------------------------------------------------------ UI

CSS = """
window, headerbar { background: #ffffff; color: #222222; }
headerbar { box-shadow: none; border: none; }
window.csd { border-radius: 12px; }
window.csd.maximized, window.csd.fullscreen, window.csd.tiled,
window.csd.tiled-top, window.csd.tiled-bottom, window.csd.tiled-left,
window.csd.tiled-right { border-radius: 0; }
/* Always ink on paper, also when the desktop uses a dark theme. */
windowcontrols button, windowcontrols button:backdrop {
    color: #222222; opacity: 1; filter: none; }
windowcontrols button image { color: #222222; background: none;
                              box-shadow: none; opacity: 1; filter: none;
                              -gtk-icon-size: 18px; }
windowcontrols button:hover image { background: #fdece8; }
windowcontrols button.close:hover image { background: #ef4026; color: #ffffff; }
headerbar:backdrop > windowhandle { opacity: 1; filter: none; }
window, button.sketch { font-family: "xkcd Script", "Comic Neue", sans-serif;
                        font-size: 19px; }
.title-big { font-size: 40px; }
.heading { font-size: 21px; }
/* File names and paths keep the normal font: exact letters matter there. */
.path, entry { font-family: sans-serif; font-size: 14px; }
.dim { color: #666666; }
.error { color: #c92f18; }
.message { font-size: 26px; }
button.sketch { background: none; border: none; box-shadow: none;
                outline: none; text-shadow: none; color: #222222;
                font-weight: normal; padding: 8px 20px; min-height: 28px; }
button.sketch.primary { color: #ffffff; }
button.sketch:disabled { color: #a0a0a0; }
button.sketch.small { font-size: 16px; padding: 4px 14px; min-height: 24px; }
entry { background: none; border: none; box-shadow: none; outline: none;
        color: #222222; caret-color: #ef4026; padding: 8px 14px; }
entry selection { background: #ef4026; color: #ffffff; }
.badge { font-size: 38px; padding: 4px 22px; margin: 24px;
         border: 3px solid #222222; background: #ffffff; color: #222222; }
.badge.keep { background: #ef4026; color: #ffffff; }
"""


class Window(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Phomato",
                         default_width=1000, default_height=720)
        self.session = None
        self.held = set()
        self.loader = Loader(self.on_loaded)
        self.stack = Gtk.Stack()
        self.set_child(self.stack)
        self.stack.add_named(self.build_setup(), "setup")
        self.stack.add_named(self.build_viewer(), "viewer")

        keys = Gtk.EventControllerKey(
            propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self.on_key)
        keys.connect("key-released", lambda _c, key, *_a: self.held.discard(key))
        self.add_controller(keys)
        self.connect("notify::is-active", lambda *_a: self.held.clear())

        last = read_json(CONFIG_DIR / "last.json")
        self.source_entry.set_text(last.get("source", ""))
        self.dest_entry.set_text(last.get("dest", ""))

    # setup page

    def build_setup(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER,
                      width_request=620)
        box.append(Doodle())
        box.append(self.label("Phomato", "title-big", margin_bottom=14))
        self.source_entry = self.folder_row(
            box, "Photos to sort", self.on_source_picked)
        self.dest_entry = self.folder_row(
            box, "Copy the keepers to",
            lambda path: self.dest_entry.set_text(path))
        box.append(self.label("Created if it doesn't exist. "
                              "Your originals are never changed.",
                              "dim", xalign=0))
        self.error = self.label("", "error", xalign=0, wrap=True)
        box.append(self.error)
        start = SketchButton("Start sorting", primary=True,
                             halign=Gtk.Align.CENTER)
        start.connect("clicked", self.on_start)
        box.append(start)
        return box

    def label(self, text, css, **kwargs):
        label = Gtk.Label(label=text, **kwargs)
        label.add_css_class(css)
        return label

    def folder_row(self, box, title, picked):
        box.append(self.label(title, "heading", xalign=0))
        row = Gtk.Box(spacing=8, margin_bottom=8)
        entry = SketchEntry(hexpand=True)
        button = SketchButton("Browse")
        button.connect("clicked", lambda _b: self.pick_folder(title, entry, picked))
        row.append(entry)
        row.append(button)
        box.append(row)
        return entry

    def pick_folder(self, title, entry, picked):
        dialog = Gtk.FileDialog(title=title)
        start = entry.get_text() or self.source_entry.get_text()
        if start and Path(start).expanduser().is_dir():
            dialog.set_initial_folder(
                Gio.File.new_for_path(str(Path(start).expanduser())))

        def finish(dlg, result):
            try:
                path = dlg.select_folder_finish(result).get_path()
            except GLib.Error:
                return  # cancelled
            if path:
                picked(path)

        dialog.select_folder(self, None, finish)

    def on_source_picked(self, path):
        self.source_entry.set_text(path)
        self.dest_entry.set_text(path.rstrip("/") + "_selected")

    def on_start(self, _button):
        source = self.source_entry.get_text().strip()
        dest = self.dest_entry.get_text().strip()
        if not source or not dest:
            self.error.set_text("Pick both folders first.")
            return
        try:
            self.session = Session(source, dest)
            write_json(CONFIG_DIR / "last.json",
                       {"source": str(self.session.source),
                        "dest": str(self.session.dest)})
        except (OSError, ValueError) as error:
            self.session = None
            self.error.set_text(str(error))
            return
        self.error.set_text("")
        self.stack.set_visible_child_name("viewer")
        self.refresh()
        self.card.grab_focus()

    # viewer page

    def build_viewer(self):
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

        top = Gtk.Box(spacing=14, margin_start=12, margin_end=12,
                      margin_top=6, margin_bottom=8)
        self.filename = self.label("", "path", xalign=0, hexpand=True,
                                   ellipsize=Pango.EllipsizeMode.MIDDLE)
        self.status = Gtk.Label()
        self.progress = SketchProgress(valign=Gtk.Align.CENTER,
                                       width_request=150, height_request=20)
        top.append(self.button("Change folders", self.go_setup, small=True))
        top.append(self.filename)
        top.append(self.status)
        top.append(self.progress)
        top.append(self.button("Open keepers", self.open_dest, small=True))
        page.append(top)

        overlay = Gtk.Overlay()
        self.card = Card()
        self.card.set_focusable(True)
        overlay.set_child(self.card)
        self.message = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER,
                                 halign=Gtk.Align.CENTER,
                                 valign=Gtk.Align.CENTER, can_target=False)
        self.message.add_css_class("message")
        overlay.add_overlay(self.message)
        self.keep_badge = self.badge("KEEP", "keep", Gtk.Align.START)
        self.drop_badge = self.badge("DISCARD", "drop", Gtk.Align.END)
        overlay.add_overlay(self.keep_badge)
        overlay.add_overlay(self.drop_badge)
        middle = Gtk.Box(spacing=14, margin_start=12, margin_end=12)
        middle.append(overlay)
        middle.append(self.build_previews())
        page.append(middle)

        drag = Gtk.GestureDrag()
        drag.connect("drag-update", self.on_drag)
        drag.connect("drag-end", self.on_drag_end)
        drag.connect("cancel", lambda *_a: self.set_drag(0))
        self.card.add_controller(drag)

        bottom = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER,
                         margin_top=10, margin_bottom=12)
        self.drop_button = self.button("←  Discard", lambda: self.decide(False))
        self.undo_button = self.button("↓  Undo", self.undo)
        self.shuffle_button = self.button("↑  Later", self.shuffle)
        self.keep_button = self.button("Keep  →", lambda: self.decide(True),
                                       primary=True)
        for item in (self.drop_button, self.undo_button, self.shuffle_button,
                     self.keep_button):
            bottom.append(item)
        page.append(bottom)
        return page

    def build_previews(self):
        strip = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                        hexpand=False, valign=Gtk.Align.CENTER)
        self.up_next = self.label("Up next", "heading")
        strip.append(self.up_next)
        self.previews = []
        for _ in range(PRELOAD):
            preview = Card()
            preview.set_hexpand(False)
            preview.set_vexpand(False)
            preview.set_size_request(150, 112)
            self.previews.append(preview)
            strip.append(preview)
        return strip

    def button(self, label, action, primary=False, small=False):
        button = SketchButton(label, primary, focusable=False)
        if small:
            button.add_css_class("small")
        button.connect("clicked", lambda _b: action())
        return button

    def badge(self, text, css, align):
        label = Gtk.Label(label=text, halign=align, valign=Gtk.Align.START,
                          opacity=0, can_target=False)
        label.add_css_class("badge")
        label.add_css_class(css)
        return label

    def path_of(self, name):
        return str(self.session.source / name)

    def ready(self):
        """True once the current photo has been shown (or found unreadable)."""
        return bool(self.session and self.session.current
                    and self.path_of(self.session.current) in self.loader.cache)

    def refresh(self):
        session = self.session
        self.loader.want(self.upcoming())
        done = len(session.history)
        self.filename.set_text(session.current or "")
        self.status.set_text(f"{done} / {session.total}     kept {session.kept}")
        self.progress.set_fraction(done / session.total)
        self.undo_button.set_sensitive(session.can_undo)
        self.show_current()
        self.show_previews()

    def upcoming(self):
        """Paths of the current photo and the previews after it."""
        return [self.path_of(n) for n in
                itertools.islice(self.session.queue, PRELOAD + 1)]

    def show_previews(self):
        paths = self.upcoming()[1:]
        self.up_next.set_opacity(1 if paths else 0)
        for preview, path in itertools.zip_longest(self.previews, paths):
            preview.set_opacity(1 if path else 0)
            texture = self.loader.cache.get(path)
            preview.broken = path in self.loader.cache and texture is None
            preview.show(texture)

    def show_current(self):
        session = self.session
        texture = None
        if not session.current:
            text = (f"All done!\nKept {session.kept} of {session.total} photos.")
        elif not self.ready():
            text = "Loading..."
        else:
            texture = self.loader.cache[self.path_of(session.current)]
            text = "" if texture else "Can't open this photo."
        self.message.set_text(text)
        self.card.show(texture)
        self.set_drag(0)
        self.keep_button.set_sensitive(self.ready())
        self.drop_button.set_sensitive(self.ready())
        self.shuffle_button.set_sensitive(self.ready() and len(session.queue) > 1)

    def on_loaded(self, path):
        if not self.session:
            return
        upcoming = self.upcoming()
        if path not in upcoming:
            return
        if path not in self.loader.cache:
            self.loader.want(upcoming)  # was skipped as not needed, now it is
        elif path == upcoming[0]:
            self.show_current()
        else:
            self.show_previews()

    def decide(self, keep):
        if not self.ready():
            return
        try:
            self.session.decide(keep)
        except OSError as error:
            self.set_drag(0)
            self.alert("Could not save. This photo was not counted.", error)
            return
        self.card.fly(1 if keep else -1)
        self.refresh()

    def shuffle(self):
        if not self.ready():
            return
        try:
            moved = self.session.shuffle()
        except OSError as error:
            self.alert("Could not save the photo order.", error)
            moved = True  # the photo did move, only saving failed
        if moved:
            self.card.fly(0, -1)
            self.refresh()

    def undo(self):
        try:
            if self.session.undo():
                self.refresh()
        except OSError as error:
            self.alert("Could not undo.", error)

    def alert(self, title, error):
        Gtk.AlertDialog(message=title, detail=str(error)).show(self)

    def open_dest(self):
        folder = Gio.File.new_for_path(str(self.session.dest))
        Gtk.FileLauncher(file=folder).launch(self, None, None)

    def go_setup(self):
        self.session = None
        self.stack.set_visible_child_name("setup")

    def set_drag(self, offset):
        self.card.drag(offset)
        strength = min(abs(offset) / SWIPE_DISTANCE, 1)
        self.keep_badge.set_opacity(strength if offset > 0 else 0)
        self.drop_badge.set_opacity(strength if offset < 0 else 0)

    def on_drag(self, _gesture, x, _y):
        if self.ready():
            self.set_drag(x)

    def on_drag_end(self, _gesture, x, _y):
        if self.ready() and abs(x) >= SWIPE_DISTANCE:
            self.decide(x > 0)
        else:
            self.set_drag(0)

    def on_key(self, _controller, key, _code, state):
        if self.stack.get_visible_child_name() != "viewer":
            return False
        undo = key in (Gdk.KEY_Down, Gdk.KEY_BackSpace) or (
            key in (Gdk.KEY_z, Gdk.KEY_Z)
            and state & Gdk.ModifierType.CONTROL_MASK)
        if key not in (Gdk.KEY_Left, Gdk.KEY_Right, Gdk.KEY_Up) and not undo:
            return False
        if key in self.held:  # holding a key must not decide many photos
            return True
        self.held.add(key)
        if undo:
            self.undo()
        elif key == Gdk.KEY_Up:
            self.shuffle()
        else:
            self.decide(key == Gdk.KEY_Right)
        return True


class App(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID)

    def do_activate(self):
        window = self.get_active_window()
        if not window:
            provider = Gtk.CssProvider()
            provider.load_from_string(CSS)
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(), provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            window = Window(self)
        window.present()


if __name__ == "__main__":
    App().run()
