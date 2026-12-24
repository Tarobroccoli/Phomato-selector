<img src="icon-camera-tomato.svg" width="96" alt="">

# Phomato

*Photo + tomato.* Sort a big folder of photos by swiping. Keepers are copied to another folder;
your originals are never moved, changed or deleted.

![Sorting photos](docs/screenshot.png)

## Keys

| Key | Action |
|---|---|
| `→` or drag right | Keep: copy to the destination folder |
| `←` or drag left | Discard: skip it, nothing is deleted |
| `↑` | Later: put it back in the pile at random |
| `↓` | Undo |

Progress is saved after every photo, so you can close the app and carry on later.
If a different photo with the same name is already in the destination, the copy
gets a new name instead of overwriting it.

## Install

Needs Linux with GTK 4.14 or newer and its Python bindings. Developed on
Ubuntu 24.04:

```sh
sudo apt install python3-gi gir1.2-gtk-4.0
./install.sh
```

Or run it without installing: `/usr/bin/python3 photo_selector.py`

## Good to know

- Opens JPG, PNG, WebP, HEIC, AVIF, TIFF, BMP and GIF, as far as your system's
  image loaders support them. No RAW or video.
- Subfolders are not searched.

## Tests

```sh
/usr/bin/python3 -m unittest
```

## License

Copyright (C) 2026 Tarobroccoli. The code is free software under the
[GNU General Public License](LICENSE), version 3 or later. The bundled font is a
separate work with its own license, see below.

## Credits

- Handwriting font: [xkcd Script](https://github.com/ipython/xkcd-font),
  licensed CC BY-NC 3.0 (non-commercial use only, see `fonts/LICENSE`).
- The look is inspired by [xkcd](https://xkcd.com). Not affiliated with it.
- Built with the help of Claude Code.
