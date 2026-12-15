# tchrome

![tchrome](tchrome.png)

## Quickstart (Docker)

Run in a SIXEL-capable terminal:

```bash
docker run --rm -it debian:bookworm-slim bash -lc 'apt-get update && apt-get install -y --no-install-recommends chromium libsixel-bin python3-websockets python3-pil python3-markdown ca-certificates git && git clone https://github.com/emchan/tchrome.git /app && cd /app && ./tchrome --chrome /usr/bin/chromium --no-sandbox https://wikipedia.org'
```

Notes: each run clones the repository and installs packages inside the container; `-it` is required for terminal input/SIXEL output; `--no-sandbox` is used because Chromium sandboxing is commonly restricted in containers.

> **Warning: AI-generated project.** This repository was generated with AI assistance and may contain mistakes, incomplete implementations, or unsafe assumptions. It is provided for **educational purposes only** and is **not intended for production use**. Review the code and validate behavior before relying on it.

`tchrome` is a small prototype text-based Chromium browser for sixel-capable terminals.

It runs Chromium in headless mode, receives rendered frames through the Chrome DevTools Protocol (CDP) screencast API, converts those frames to SIXEL using libsixel's `img2sixel`, and forwards terminal keyboard/mouse input back to Chromium through CDP input events.

This repository is a starter port/prototype, not a production browser. It is intentionally small so the rendering and input pipeline is easy to inspect and reproduce.

## Reference

This port was inspired by [emchan/vnt](https://github.com/emchan/vnt), a VNC client that renders remote desktops in the terminal using SIXEL.

Relevant vnt ideas reused here:

- **SIXEL full-screen rendering in terminal**: alternate screen, hidden cursor, DECSDM/sixel display mode behavior, shared palette mode.
- **Terminal pixel sizing matters**: `TIOCGWINSZ` may not report pixel dimensions; cell-size fallback/override is needed.
- **Mouse mapping must use the same geometry as rendering**: convert terminal cell coordinates to image pixels, then to remote/browser coordinates.
- **Viewport/fill bugs are geometry bugs**: if the rendered image size, origin, or assumed cell size is wrong, the GUI appears not to fill the viewport and clicks land at offset positions.

vnt's pipeline is:

```text
remote desktop -> libvncclient framebuffer -> RGB24 -> scale -> libsixel -> terminal
```

tchrome's pipeline is:

```text
Chromium --headless=new
    -> CDP screencast (JPEG frames)
    -> PIL decode/resize (only if needed)
    -> img2sixel / libsixel SIXEL
    -> terminal

terminal keyboard/mouse
    -> input parser
    -> cell/pixel/image/css coordinate mapping
    -> CDP Input.dispatch* events
    -> Chromium
```

## Repository contents

```text
.
├── LICENSE             # MIT license
├── README.md           # This document
├── requirements.txt    # Python dependencies
├── tchrome             # Launcher script (./tchrome)
└── tchrome.py          # Prototype implementation
```

## Environment used for this port

The prototype was authored and smoke-checked in this environment:

- OS: Linux
- Python: 3.11.13
- Chromium: `chromium-browser` available (`/usr/bin/chromium-browser`)
- libsixel: `1.10.3`, with `img2sixel` available (`/usr/bin/img2sixel`)
- Python packages installed: `websockets`, `Pillow`

Smoke checks performed:

```bash
python3 -m py_compile tchrome.py
python3 tchrome.py --help
python3 -c "from PIL import Image; import io,subprocess; \
img=Image.new('RGB',(100,100),'red'); b=io.BytesIO(); img.save(b,format='PNG'); \
p=subprocess.run(['img2sixel','-'], input=b.getvalue(), stdout=subprocess.PIPE); \
print(p.returncode, len(p.stdout))"
```

Expected: compile succeeds, help prints, and `img2sixel` returns a SIXEL payload.

> Note: I did not run a full interactive visual session in this non-interactive environment. The code is a runnable starter; visual behavior should be validated in a real SIXEL-capable terminal.

## Requirements

### System

- Linux
- A SIXEL-capable terminal emulator. Common options: xterm (`-ti vt340`), mlterm, foot, contour, WezTerm (SIXEL support varies by build/config). Kitty does not support SIXEL.
- Chromium or Google Chrome binary
- SIXEL encoder: libsixel runtime library (`libsixel.so`) for in-process encoding, or `img2sixel` on `PATH` as fallback (`--sixel-encoder=auto` prefers libsixel when available)

### Python

- Python 3.11+ recommended
- Packages from `requirements.txt`:

```text
websockets>=12.0
Pillow>=10.0
```

## Install

From the repository root, create a local virtualenv and install the dependencies:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

The `./tchrome` launcher automatically uses `.venv/bin/python` when the
virtualenv exists, and falls back to the system `python3` otherwise.

Install system dependencies as needed for your distro. For Debian/Ubuntu, the packages are typically:

```bash
sudo apt-get update
sudo apt-get install -y chromium-browser libsixel-bin python3-pip
```

Package names may vary (`chromium`, `libsixel-bin`, `libsixel-utils`, etc.).

## Run

Basic:

```bash
./tchrome https://wikipedia.org
./tchrome youtube.com  # bare domains get https:// prepended
./tchrome README.md   # local files/paths are converted to file:// URLs
``` 

Local `.md`/`.markdown` files are rendered to styled HTML for readable display (using Python `markdown` when available; falls back to `<pre>`).

Explicit Chrome binary:

```bash
python3 tchrome.py --chrome /usr/bin/chromium-browser https://example.com
```

Debug mouse mapping:

```bash
python3 tchrome.py --debug-mouse https://example.com 2>mouse.log
```

Override terminal cell size when the terminal reports no pixel dimensions or reports them incorrectly:

```bash
python3 tchrome.py --cell-size 10,20 https://example.com
```

CLI options:

```text
positional arguments:
  url                   URL to open (default: last visited page, or https://wikipedia.org)

options:
  --chrome CHROME              Path to Chromium/Chrome binary
  --quality QUALITY            JPEG screencast quality, 1-100 (default: 70)
  --cell-size W,H              Override terminal cell size in pixels (default fallback: 10,20)
  --no-status                  Hide status bar
  --debug-mouse                Log mouse coordinate mapping to stderr
  --no-sandbox                 Pass --no-sandbox to Chromium (needed in some containers)
  --no-skip-unchanged          Do not skip unchanged frames (default: skip unchanged frames)
  --sixel-colors N             Sixel palette size (default: 64; 256 for full palette)
  --sixel-dither MODE          Sixel dithering: auto, none, fs, atkinson, etc. (default: none)
  --sixel-encoder {auto,libsixel,img2sixel}
                               SIXEL encoder backend (default: auto; prefers libsixel if available)
  --hq                         High quality: full sixel palette and auto dithering
  --retro-green                Retro monochrome green display mode
  --retro-amber                Retro monochrome amber display mode
  --profile PATH               Profile directory (default: ~/.tchrome; existing ./.tchrome overrides; '.' uses ./.tchrome)
```

Controls:

- `q` / `Ctrl-Q` or click `Quit (q)` in the status bar: quit tchrome (`Q` debug-quit with state dump)
- `Ctrl-L`: full redraw/refresh
- `?`: help overlay
- `o`: open URL prompt (blank); clicking the address in the status bar opens URL prompt prefilled with current URL
- `s`: search the web with DuckDuckGo
- `/`: find in page, `n`: next match
- `j`/`k`: scroll, `Space`/`b`: page down/up, `g`/`G`: top/bottom
- `[` / `]` or Backspace (when not editing text): back/forward
- `r`: reload
- `a`: add bookmark, `h`: history (bookmarks/history also available from the status menu)
- `t`: new tab, `x`: close tab, `1-4`: switch tab (max 4 tabs; tab strip shown in status bar)
- `c`: cycle color mode (normal, green/amber flicker, green, amber, mono)
- Mouse click/drag/move/scroll: forwarded to the page
- Printable keys, arrows, Enter, Backspace, Tab, Esc, Ctrl keys: forwarded to Chromium
- Video detection: tchrome periodically scans the page for media/embeds that yt-dlp may support and shows the count in the status bar; detected URLs are written to `tchrome-videos.txt` in the active profile directory. Click the `DL videos: N` status-bar indicator to download the detected video closest to 720p with `yt-dlp` (into `./downloads/`) or cancel/restart with the `d` key; progress is shown in the status bar.

## How it works

### 1. Launch Chromium headless

`tchrome.py` starts Chromium with remote debugging enabled:

```text
--headless=new
--remote-debugging-port=0
--remote-debugging-address=127.0.0.1
--no-first-run
--no-default-browser-check
--disable-background-networking
--user-data-dir=./chrome-profile
about:blank
```

It reads Chromium stderr until it sees:

```text
DevTools listening on ws://...
```

That WebSocket URL is used for CDP.

### 2. Attach to a page target

Over the browser CDP WebSocket:

1. `Target.getTargets`
2. Pick an existing `page` target, or create one with `Target.createTarget`
3. `Target.attachToTarget(..., flatten=true)`
4. Use the returned `sessionId` for page commands/events on the same connection

### 3. Configure viewport to terminal image area

The terminal size is queried with `TIOCGWINSZ`:

```c
struct winsize { rows, cols, xpixel, ypixel };
```

`tchrome.py` computes:

- `cell_w = xpixel / cols` (or fallback/override)
- `cell_h = ypixel / rows` (or fallback/override)
- `pixel_w/pixel_h` from terminal-reported pixels or `cols*cell_w / rows*cell_h`
- available image area = terminal pixels minus status bar row

Then it sets Chromium's viewport to that image area:

```json
Emulation.setDeviceMetricsOverride({
  "width": viewport_w,
  "height": viewport_h,
  "deviceScaleFactor": 1,
  "mobile": false,
  "screenWidth": viewport_w,
  "screenHeight": viewport_h
})
```

This is the main fix for the "GUI did not fill the viewport" problem: the browser is rendered at the same pixel size the terminal will display.

### 4. Start screencast

The prototype uses:

```json
Page.startScreencast({
  "format": "jpeg",
  "quality": 70,
  "maxWidth": viewport_w,
  "maxHeight": viewport_h,
  "everyNthFrame": 1
})
```

For every `Page.screencastFrame` event:

1. Send `Page.screencastFrameAck` immediately (so Chromium can continue).
2. Decode base64 JPEG frame.
3. Resize with Pillow only if frame size differs from target.
4. Encode pixels to SIXEL: prefer in-process `libsixel` (ctypes) when available/selected; fall back to piping image bytes to `img2sixel -`.
5. Write SIXEL to terminal at image origin.

### 5. Terminal setup

On startup, `tchrome.py` puts the terminal into raw mode and writes:

- `ESC[?1049h` - alternate screen
- `ESC[?25l` - hide cursor
- `ESC[?1000h` - mouse button events
- `ESC[?1002h` - button-event motion
- `ESC[?1006h` - SGR extended mouse encoding
- `ESC[?80l` - DECSDM reset (sixel display mode, no scrolling)
- `ESC[?1070l` - shared SIXEL palette mode
- `ESC[2J ESC[H` - clear/home

On exit, it restores mouse/cursor/screen and original termios.

### 6. Input forwarding

Keyboard bytes are parsed from stdin in raw mode. Supported mappings include printable UTF-8 text, Enter, Backspace, Tab, Escape, arrows, Home/End/PageUp/PageDown/Delete/Insert, and Ctrl-modified keys. `Ctrl-Q` is reserved for local quit.

Mouse events are parsed from SGR sequences (`ESC[<Cb;Cx;CyM/m`) and translated to CDP:

- press/release -> `Input.dispatchMouseEvent` mousePressed/mouseReleased
- motion -> mouseMoved
- wheel -> mouseWheel

## Mouse mapping and viewport-fill details

This is the critical geometry. The prototype keeps one invariant:

```text
css_x = (term_px_x - img_origin_x) * viewport_w / img_w
css_y = (term_px_y - img_origin_y) * viewport_h / img_h
```

Where:

```text
term_px_x = (mouse_col - 1) * cell_w + cell_w/2
term_px_y = (mouse_row - 1) * cell_h + cell_h/2
```

- `mouse_col/mouse_row` are 1-based SGR cell coordinates from the terminal.
- `cell_w/cell_h` are terminal cell pixel sizes from `TIOCGWINSZ` or `--cell-size`.
- `img_origin_x/y` is where the SIXEL image is placed in terminal pixels.
- `img_w/img_h` is the displayed SIXEL image size.
- `viewport_w/viewport_h` is the Chromium CSS viewport set via CDP.

In the current prototype, the image fills the available area:

```text
img_origin = (0, 0)
img_w = viewport_w = terminal_pixel_width
img_h = viewport_h = terminal_pixel_height - status_bar_height
deviceScaleFactor = 1
```

That makes the mapping direct and avoids the common offset/fill bugs seen when:

- terminal reports 0 pixel size and code assumes wrong cell dimensions;
- image is centered/letterboxed but mouse mapping assumes origin 0,0;
- browser viewport differs from displayed image size;
- status bar row is not subtracted from available image area.

Debug with:

```bash
python3 tchrome.py --debug-mouse https://example.com 2>mouse.log
```

Log lines look like:

```text
mouse cell=..., ... px=..., ... img=..., ... css=..., ...
```

## Reproducing the port from scratch

These are the minimal steps to recreate this prototype.

1. **Create project**

   ```bash
   mkdir tchrome && cd tchrome
   python3 -m venv .venv   # optional
   ```

2. **Install deps**

   ```bash
   python3 -m pip install websockets Pillow
   # install chromium-browser/chromium and libsixel/img2sixel via OS packages
   ```

3. **Implement terminal layer** (`Terminal` class in `tchrome.py`)

   - Query terminal size via `fcntl.ioctl(TIOCGWINSZ)`.
   - Enter raw mode with `termios`/`tty.setraw`.
   - Enable alt screen, hide cursor, SGR mouse, DECSDM reset, shared SIXEL palette.
   - Restore termios and terminal modes on exit.

4. **Implement Chromium launcher**

   - Spawn Chromium with `--headless=new --remote-debugging-port=0 ...`.
   - Parse DevTools WebSocket URL from stderr.
   - Use a persistent `--user-data-dir` (e.g. `./chrome-profile`) to keep cookies/sessions.

5. **Implement minimal CDP client**

   - Connect with `websockets`.
   - Assign incrementing message IDs.
   - Resolve pending command futures by `id`.
   - Dispatch events by `method`.
   - For flatten sessions, include top-level `sessionId`.

6. **Attach and configure page**

   - `Target.getTargets` / `Target.attachToTarget(flatten=true)`.
   - `Page.enable`, `Runtime.enable`.
   - `Emulation.setDeviceMetricsOverride` to computed terminal pixel area.
   - `Page.startScreencast`.

7. **Render screencast frames**

   - On `Page.screencastFrame`, ack first.
   - Base64 decode JPEG.
   - Resize if needed.
   - Encode to SIXEL via libsixel (ctypes, if available) or pipe image bytes to `img2sixel -`.
   - Write SIXEL at top-left image origin.
   - Draw status bar on last row if enabled.

8. **Forward input**

   - Read stdin bytes asynchronously (`loop.add_reader`).
   - Parse SGR mouse and key escape sequences.
   - Map mouse cell -> pixel -> image -> CSS.
   - Send `Input.dispatchMouseEvent` / `Input.dispatchKeyEvent`.

9. **Handle resize**

   - On `SIGWINCH` or polling, recompute layout.
   - Re-send device metrics override.
   - Clear and redraw last frame.

10. **Smoke test**

    ```bash
    python3 -m py_compile tchrome.py
    python3 tchrome.py --help
    python3 tchrome.py --debug-mouse https://example.com
    ```

## Known limitations

This prototype is deliberately minimal. Known gaps:

- **Performance**: optional in-process libsixel (ctypes) encoding is available (`--sixel-encoder=auto|libsixel|img2sixel`), but frames are still encoded full-frame and the libsixel path does not yet reuse a stable palette/body-only updates across frames.
- **Full-frame only**: no dirty-rect/damage tracking; static pages can still cause unnecessary encode work.
- **Keyboard coverage**: basic keys only; no full IME, clipboard integration, function/media keys, or robust modifier/layout handling.
- **Mouse granularity**: terminal mouse is cell-granular; sub-cell positioning is limited.
- **Terminal capability detection**: no DA/`CSI c` SIXEL probe yet; no tmux passthrough mode.
- **Browser features**: no URL bar UI, tabs, history UI, downloads, dialogs, permissions, or certificate/error UX.
- **Security**: remote debugging is local-only, but running a browser always has security implications; use an isolated profile.
- **No visual automated tests**: only syntax/help/sixel smoke checks were run here.

## Troubleshooting

### No image / garbled output

- Confirm your terminal supports SIXEL. `tchrome` checks device attributes (DA1) on startup and exits with a polite message if the terminal explicitly reports no SIXEL support.
- Test SIXEL directly:

  ```bash
  python3 -c "from PIL import Image,io; import subprocess; \
i=Image.new('RGB',(200,100),'red'); b=io.BytesIO(); i.save(b,'PNG'); \
subprocess.run(['img2sixel','-'], input=b.getvalue())"
  ```

- If inside tmux/screen, SIXEL passthrough may need configuration.

### Chromium fails to start

- Pass `--chrome /path/to/chromium`.
- Check stderr output; `tchrome.py` waits for `DevTools listening on ...`.
- Ensure the temp user-data dir is writable.

### Clicks are offset

- Run with `--debug-mouse`.
- Try `--cell-size W,H` if terminal pixel size is unavailable/wrong.
- Check whether terminal/font/cell metrics match actual rendered cell size.
- If adding centering/letterboxing, update both rendering origin and mouse mapping.

### GUI does not fill terminal

- Confirm terminal reports sensible size; try without status bar (`--no-status`).
- Ensure `Emulation.setDeviceMetricsOverride` uses the computed image area.
- Avoid scaling the SIXEL image to a size different from the browser viewport unless you also apply the same scale in mouse mapping.

## Startup viewport sizing resolution

On some terminals, `TIOCGWINSZ` reports a constant/stale pixel size (e.g. `640x480`) even when the terminal is resized. That caused tchrome to compute an incorrect initial viewport, so the GUI did not fill the terminal on startup.

Resolution:

- **Prefer CSI 14t pixel size**: tchrome requests terminal window pixel size with `ESC[14t` and parses `ESC[4;<h>;<w>t` responses, preferring that reported size over ioctl `xpixel/ypixel`.
- **Stale ioctl detection**: if ioctl pixel dimensions remain unchanged while cols/rows change, those axes are treated as stale and not trusted.
- **Startup/layout reapply**: the input loop starts early so CSI 14t responses are processed during setup; tchrome applies a startup resize pass, runs an immediate resize-loop check, and retries layout apply periodically to catch late size reports.
- **Screencast/viewport sync**: on layout changes, tchrome updates CDP device metrics and restarts screencast with the new `maxWidth/maxHeight` so frames match the viewport.

## License

This project is licensed under the [MIT License](LICENSE).

It is provided for **educational purposes only** and is **not intended for production use**.

## Upstream notes

This prototype is inspired by [emchan/vnt](https://github.com/emchan/vnt). If you reuse code or ideas from upstream projects, keep their licenses and attribution requirements.

All third-party libraries and projects used by or referenced by this project - including Chromium/Chrome, libsixel/img2sixel, Pillow, websockets, and any other dependencies or system packages - retain their original licenses and terms.
