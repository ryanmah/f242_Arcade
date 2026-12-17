# How this fork differs from upstream

Fork of [shane-mason/FieldStation42](https://github.com/shane-mason/FieldStation42),
branched from `143f0bf` (which is upstream `3e13bc8` plus seven local commits),
and last merged with upstream `7941843` (December 2026: visual station editor,
Manage page, `main_config` editor, API keys, live schedule agent).
Goal: one executable, containing the player, on-screen display, web console and
phone remote, that runs on both Windows and Linux with nothing else to install.

Keeping future upstream merges cheap is an explicit design constraint. New
behaviour lives in new files that upstream will never touch; edits to existing
upstream files are one-line substitutions wherever possible.

## Added

| File | Why |
|---|---|
| `fieldstation42.py` | Single entry point. Roles are selected by a hidden `--fs42-role` flag or a subcommand. |
| `fs42/app/` | CLI dispatch, process supervisor, role table, `doctor` self-check. |
| `fs42/paths.py` | Separates bundled read-only resources from writable user data. Upstream resolved everything against the working directory, which cannot work for a frozen binary. |
| `fs42/ipc.py` | SQLite WAL state bus replacing the `runtime/*.socket` files and the `shelve`. |
| `fs42/platform_compat.py` | Process liveness, console-free subprocesses, mpv IPC naming, file locking, atomic writes. |
| `fs42/ffmpeg_tools.py` | Direct ffprobe/ffmpeg calls, replacing `ffmpeg-python`. |
| `fs42/osd/backends/` | On-screen display rendered by mpv. |
| `fs42/osd/config.py`, `fs42/osd/logo_selector.py` | The configuration models and logo-selection logic, extracted from the GLFW implementation. |
| `fs42/fs42_server/overlay_static.py` | Serves bundled and user-supplied web assets from one mount. |
| `fs42/menu/` | The on-screen channel menu (Escape): a Qt window in its own process, driven by keyboard, the phone remote's D-pad, or a gamepad, all through the state bus. Drawn as a VCR on-screen display with the bundled VCR OSD Mono font (`fs42/menu/fonts/`). Includes the *Add input* controller-mapping page and *Open web portal* / *Close FieldStation42* entries. |
| `fs42/menu/portal.py`, `fs42/menu/portal_input.lua` | *Open web portal* shows the web console inside the TV window (QtWebEngine). In Game Mode it is drawn into mpv like the menu, and the Lua script forwards mouse, touch and typing from mpv's window. |
| `fs42/mpv_setup.py` | The mpv options that depend on the machine: hardware decoding (`"hwdec"`), where the signal effects run (`"signal_effects"`) and the `"mpv_options"` passthrough. |
| `fs42/player/` | The fork's additions to the player, as mixins of `StationPlayer`, so `fs42/station_player.py` stays close to upstream's and merges cleanly: `mpv_host.py` (starting mpv, crash handling, volume, OSD), `menu_host.py` (the menu process and its frames), `effects_host.py` (picture effects), `guide_host.py`, `intro.py`, `outcome.py`. |
| `fs42/player/signal_shaders.py`, `fs42/player/shaders.py` | The tune-in static and the twelve `video_scramble_fx` effects as mpv GLSL shaders, and the one owner of mpv's shader list (signal effect first, CRT look second). |
| `fs42/build_jobs.py` | Catalog/schedule jobs shared by the web console's build endpoints and the menu. |
| `packaging/menu_e2e.py` | Drives the menu over HTTP against a live player and checks what the player did. |
| `packaging/` | PyInstaller spec, runtime hook, binary fetcher, smoke tests. |
| `packaging/windows/FieldStation42.iss` | Inno Setup script: per-user installer, Start Menu entries, optional autostart and firewall rule, data-preserving uninstall. |
| `fs42/app/setup_wizard.py` | Qt install/uninstall wizard (`FieldStation42 install` / `uninstall`) that the `.run` starts from its own payload, so the Linux installer has a GUI without depending on anything from the host; it drives `install.sh` / `uninstall.sh` underneath. |
| `packaging/linux/` | Self-extracting `.run` installer for Linux and SteamOS: home-directory install, `.desktop` entry, autostart, gamepad-on and Steam library entry on a Deck (`steam_shortcut.py` edits `shortcuts.vdf`), uninstaller. |

| `fs42/fs42_server/static/app_settings.html` | The desktop app's own settings (data folder, updates, logs, restart). Upstream's `settings.html` is now its `main_config` editor and is linked from here as *All settings*. |
| `fs42/fs42_server/static/vendor/` | Pure.css and Monaco served locally instead of from unpkg/jsDelivr, so the console (and the station editor's JSON tab) works offline. |

## Removed

| Path | Reason |
|---|---|
| `fs42/pi/` | Raspberry Pi cable box and IR remote controller. `evdev` has no Windows build at all, so its presence in requirements made `pip install` fail outright on Windows. |
| `fs42/pico/` | RP2040 CircuitPython firmware; not host code. |
| `fs42/command_input.py`, `fs42/hot_start.sh` | Opened `/dev/ttyAMA0` at import time. |
| `fs42/remote/` | A second FastAPI app duplicating the web remote already served at `/remote`. Nothing imported it. |
| `fs42/diagchannel/` | Imported by nothing. |
| `fs42/osd/render.py`, `fs42/osd/logo_display.py` | The GLFW/OpenGL renderer, replaced by mpv overlays. |
| `fs42/osd/rating_display.py`, `fs42/osd/stream_artwork_display.py`, `fs42/osd/osd_layout.py` | Upstream's Qt OSD elements. The content-rating badge and stream artwork are drawn by `fs42/osd/backends/mpv_osd.py` instead (`_RatingElement`, `_StreamArtElement`), from the same `osd.json` entries and settings. `fs42/stream_agent.py` is kept, adapted: see the 1.2 notes. |
| the `ffmpeg` binary, `moviepy`, `numpy` | Only `ffprobe` is used at run time; upstream dropped moviepy and black-frame detection, and the menu's CRT tiles no longer need numpy. Together about 220MB installed. |
| `plugins/` in the data folder | Existed for the QtWebEngine add-on, which is bundled now. Folders there are no longer put on the import path. |
| `install/systemd/fs42-cable-box.service.template`, `fs42-remote-controller.service.template` | Follow the Pi support. |

Resolving a merge conflict in any of these trees means `git rm`.

## Changed behaviour

**On-screen display.** Upstream floated a transparent GLFW window over mpv.
That window is created as *exclusive fullscreen* GL, and `GLFW_TRANSPARENT_FRAMEBUFFER`
is only honoured for windowed-mode windows with a compositor — so on Windows
the OSD and mpv fight for the display mode and one of them loses. The OSD now
draws through mpv's own `osd-overlay` (ASS text) and `overlay-add` (BGRA
bitmaps for logos). `osd/osd.json` is unchanged field for field.

**Volume.** Upstream shelled out to `amixer`, `pactl` or `wpctl` and returned
HTTP 500 when none existed, which is every Windows machine. Volume now goes
through mpv's own `volume` and `mute` properties. The HTTP endpoints are
unchanged, so the web remote needed no edit. As a side effect volume now
scopes to FieldStation42 rather than the system master, which is what a TV
appliance should do.

**Inter-process state.** The `runtime/*.socket` files were plain files, read
and truncated without locking. On Windows a writer's `open(path, "w")` raises
`PermissionError` while a reader holds the file. State now lives in
`runtime/fs42_state.db` (SQLite, WAL). Status is still mirrored to
`runtime/play_status.socket` — atomically, which also fixes upstream's torn
reads — so existing user scripts keep working. Set `legacy_socket_files: false`
in `main_config.json` to turn the mirror off.

**Player commands from the console.** Every API endpoint that talks to the
player (`reload_data` after a catalog build, PPV `play_file`, PPV web keys,
guide, ticker, stop, mpv commands, volume) now goes through one
`send_player_command` helper that uses the in-process queue when it exists and
the state bus otherwise. Under upstream, several of these silently did nothing
when the API ran as a separate process.

**Station edits reach the running player.** Upstream's `StationManager` is a
per-process singleton; a station added in the web console (a separate
process) was invisible to the player until restart, and deleting the station
currently playing crashed `play_slot`. There is now a `reload_stations`
player command that re-reads the files, keeps the current channel if it still
exists and retunes if not; the API and menu call `reload_if_changed()` before
listing stations so they never show a stale list. The menu also verifies every
config it writes by running it through the same load path first, because
`write_station_config` calls `exit(-1)` on a bad file *after* writing it.

**Process model.** `multiprocessing` uses the `spawn` start method on every
platform, not just Windows, so there is one behaviour to test rather than two.

**Paths.** From a source checkout, the data directory is still the repo root,
so nothing changes. In the packaged build it is `%LOCALAPPDATA%\FieldStation42`
or `~/.local/share/fieldstation42`. `FS42_HOME` overrides it; `--portable`
keeps everything beside the executable. Relative paths in station configs
(`catalog/nbc_catalog`) resolve against that root, so existing configs work
unmodified.

## Bugs fixed in passing

These are upstream bugs found while porting, worth reporting back:

- `fs42/overlay/ticker.py` and `now_playing.py` passed **closures** as
  `multiprocessing.Process` targets. Closures cannot be pickled, so both
  crash under the `spawn` start method (i.e. always, on Windows).
- Both files probed process liveness with `os.kill(pid, 0)`. On Windows
  `os.kill` maps to `TerminateProcess` for every signal except `CTRL_C_EVENT`
  and `CTRL_BREAK_EVENT` — so the probe *kills* whatever owns that pid.
- `fs42/fs42_server/api/media.py`'s `safe_resolve` checked containment with
  `str.startswith`, so a path under `/opt/fs42-evil` passed a check rooted at
  `/opt/fs42`. It also stripped leading slashes but not a Windows drive
  letter, which `os.path.join` then treats as absolute.
- `fs42/osd/main.py`'s `HybridDisplay` branch appended `logo` and `osd` —
  names bound by *previous* loop iterations — instead of the `status_logo`
  and `status_osd` it had just built.
- `fs42/station_player.py` imported `fs42.guide_tk` (and therefore tkinter)
  unconditionally at module scope, so a missing tk stopped playback entirely
  even with no guide channel configured.
- `fs42/fs42_server/api/build.py` and `ppv.py` wrote straight to the
  in-process command queue, so post-build reloads, PPV playback and PPV web
  keys silently did nothing when the API ran as a separate process.
- `StationManager.delete_station_config` removed the config file but left the
  station's catalog rows and schedule blocks in the database.
- `fs42/guide_builder.py` took `template_dir` and `static_dir` arguments
  pointing at `fs42/guide_render/templates/`, a directory that does not exist
  in the repository. Neither was ever read.
- `install/requirements.txt` was out of date with `requirements.in`, missing
  `jsonschema`, `requests` and `mutagen` — all imported by the code. CI
  installed from the `.txt`, so it tested a different dependency set than
  users got.

## Notes from the December 2026 upstream merge

- **Player commands.** Upstream's endpoints fail with 503 when the API has no
  in-process queue. Here the API is its own process, so commands fall back to
  the state bus; 503 is returned only when the bus is unavailable too.
- **Manage page.** Restart and stop go through the supervisor
  (`FS42_SUPERVISED=1`) instead of systemd. Git update is disabled in the
  installed app; *Settings > Updates* replaces it.
- **API keys.** When no `api_key` is set, requests from the same machine are
  treated as the local console, so the Manage page works out of the box.
- **Relative paths** in station configs (content folders, break-in videos) are
  relative to the data folder, not to a checkout.
- **History.** The merge reached GitHub as an ordinary commit (synced into
  a clone and committed from GitHub Desktop), so git does not know upstream
  `7941843` is already in. Before the next upstream merge, tell it:
  `git replace --graft <that commit> <its parent> 7941843`.
- **Config schema.** `main_config_schema.json` also documents the fork's keys
  (`mpv_path`, `gamepad`, `menu_render`, `intro_video`, ...).

## Notes from the 1.1.1 review

- **mpv dying is not the user quitting.** Exit code 0 (window closed) still
  shuts the app down; anything else makes the player leave so the supervisor
  starts a new one (`StationPlayer.on_mpv_crash`).
- **Leftovers.** The player records its own and mpv's process ids on the
  state bus. The supervisor stops a dead player's mpv (this is what POSIX
  process groups already did; Windows had nothing), and at start-up asks
  anything a killed supervisor left running to exit before it begins.
- **Channel stepping** cannot loop forever when every station is hidden
  (`field_player.next_visible_channel`).
- **Schedules are read from the database** by the pre-warmer and the menu's
  station summaries too; neither constructs `LiquidManager` (which loads
  every block of every schedule) any more.
- **Menu frames for mpv** (Game Mode) are written to `/dev/shm`, compared in
  place, and checked less often while nothing changes.

## Notes from 1.2

- **`station_player.py` is upstream's file again, plus calls.** Everything
  the fork added to the player lives in `fs42/player/`. When a merge touches
  a place where upstream sets `self.mpv.vf`, the fork's side is a call into
  `EffectsHostMixin` (`show_reception`, `show_scramble`, `update_scramble`,
  `show_fade_out`, `clear_picture_effects`); a test fails if a direct `vf`
  assignment comes back.
- **Signal effects on the GPU.** Upstream's `noise`/`scroll`/`geq` filters
  run on the CPU and need the decoded picture in system memory. Here they are
  shaders whenever mpv draws with `vo=gpu` or `vo=gpu-next`, which also lets
  hardware-decoded frames stay on the graphics card (`hwdec` lists the
  zero-copy methods first, then the copy ones). Upstream's filters remain for
  any other video output, for a station's own `station_fx` string (the
  player switches decoding to its copy form first), when mpv refuses a
  shader, and behind `"signal_effects": "cpu"`.
- **The fade at the end of a clipped programme** is a ramp of mpv's
  `brightness` on the GPU path. Upstream's `fade=t=out:st=0` filter, inserted
  mid-file, is past its end time at once, so it cuts to black; the CPU path
  still does that.
- **Software OpenGL is not a test of `vo=gpu`.** Under llvmpipe (Xvfb, CI)
  `vo=gpu` with its default `lanczos` scaler comes up black about half the
  time with no shaders loaded at all; `--scale=bilinear` avoids it. It looks
  like a shader problem and is not one.
- **The warm menu.** The player keeps one menu process running hidden
  (`fs42.menu.app._Host`): a thread waits on a pipe from the player, so it
  uses no CPU, and opening the menu is building a window (about 20 ms)
  rather than starting Qt. "Menu open" on the player side is therefore the
  `KEY_MENU_OPEN` state, not whether the process is alive. The process exits
  after the web portal has been used and is replaced. `"menu_warm": false`
  restores a process per visit.
- **`StreamAgent`** is a thread in the player, started only when `osd.json`
  has a `StreamArtworkDisplay`. It reads the status from the state bus
  instead of `runtime/play_status.socket`, keeps its result in memory and on
  the bus (`ipc.KEY_STREAM_METADATA`; mirrored to
  `runtime/stream_metadata.socket` where the legacy files are on), and puts
  artwork in the cache folder. The fetching and parsing code is upstream's.
- **`main_config.json` keys must be listed** in
  `StationManager.load_main_config` to reach the player. 1.1.1 added `hwdec`
  and `mpv_options` to the schema and the docs but not to that list, so they
  did nothing until 1.2.
- **Overlay positions are window pixels.** `overlay-add` is not scaled with
  the video; logos used the video's resolution and were misplaced on
  anything but a screen-sized video.
