"""mpv options that depend on the machine rather than on the channel.

Kept out of ``station_player`` so the choices are in one readable place and
testable without starting mpv.

**Hardware decoding.**  mpv decodes in software unless told otherwise, which
is fine for standard-definition tapes and wasteful for HD, HEVC or AV1 files
- on a Steam Deck that is the difference between one busy core and an idle
one.  ``"hwdec"`` in main_config.json:

* ``"auto"`` (the default) - decode on the GPU with the methods mpv itself
  whitelists as safe for the platform.  Where the player's own picture
  effects are GPU shaders (see ``fs42.player.effects_host``) decoded frames
  stay on the graphics card from decoder to screen (zero-copy), with the
  *copy* methods next in line; where the effects are ffmpeg filters, which
  need the picture in system memory, only the copy methods are used.  mpv
  falls back to software by itself when the GPU cannot decode a file.
* ``"copy"`` - GPU decoding, always in the copy form.
* ``"no"`` - software decoding, as upstream.
* anything else - passed to mpv as is (``"auto-safe"``, ``"vaapi"``, ...).

**Signal effects.**  ``"signal_effects"``: ``"auto"``, ``"gpu"`` or ``"cpu"``
- where the tune-in static and scrambles are drawn.

**Everything else.**  ``"mpv_options": {"profile": "fast"}`` passes any mpv
option through, for tuning a particular machine without a code change.
"""

import glob
import logging
import os
import sys

_l = logging.getLogger("MPV")

_AUTO_HWDEC = {
    "win32": "d3d11va-copy,nvdec-copy",
    "linux": "vaapi-copy,nvdec-copy",
    "darwin": "videotoolbox-copy",
}
# The same decoders, handing frames straight to the renderer when they can.
_AUTO_HWDEC_ZERO_COPY = {
    "win32": "d3d11va,nvdec,d3d11va-copy,nvdec-copy",
    "linux": "vaapi,nvdec,vaapi-copy,nvdec-copy",
    "darwin": "videotoolbox,videotoolbox-copy",
}
# mpv video outputs that run user shaders.
GPU_RENDERERS = ("gpu-next", "gpu")
_OFF = {"no", "off", "false", "none", "software", ""}
_ON = {"auto", "on", "true", "yes", "default"}
_COPY = {"copy", "auto-copy"}

# The player owns these; a stray entry in "mpv_options" must not break it.
_RESERVED = {
    "start_mpv", "ipc_socket", "mpv_location", "quit_callback", "idle", "input_ipc_server",
    "log_handler", "loglevel",
}

# Where distributions keep VA-API drivers.  The bundled mpv carries its own
# libva, which only knows the first of these.
_VA_DRIVER_DIRS = (
    "/usr/lib/dri",
    "/usr/lib64/dri",
    "/usr/lib/x86_64-linux-gnu/dri",
    "/usr/lib/aarch64-linux-gnu/dri",
)


def signal_setting(conf) -> str:
    """``"signal_effects"`` from main_config: "auto", "gpu" or "cpu"."""
    value = (conf or {}).get("signal_effects", "auto")
    if value is False:
        return "cpu"
    text = str(value).strip().lower()
    if text in ("cpu", "ffmpeg", "filter", "filters", "off", "no"):
        return "cpu"
    if text in ("gpu", "shader", "shaders"):
        return "gpu"
    return "auto"


def gpu_effects_expected(conf, vo=None, headless=False) -> bool:
    """Before mpv starts: will the signal effects be shaders?

    ``vo`` is the video output mpv is being told to use, None for its own
    default - a GPU renderer in any mpv this app can use.  A wrong guess costs
    nothing but a decoder restart: the player checks what mpv really chose
    and moves to copy decoding before it uses a CPU filter.
    """
    if headless:
        return False
    setting = signal_setting(conf)
    if setting != "auto":
        return setting == "gpu"
    return not vo or str(vo).split(",")[0].strip() in GPU_RENDERERS


def copy_form(hwdec) -> str:
    """An ``hwdec`` value limited to methods that return frames to memory."""
    out = []
    # mpv reports the option as a list; main_config has it as a string.
    entries = hwdec if isinstance(hwdec, (list, tuple)) else str(hwdec or "no").split(",")
    for entry in entries:
        entry = str(entry).strip()
        if not entry:
            continue
        if entry in ("no", "auto-copy", "auto-copy-safe") or entry.endswith("-copy"):
            pass
        elif entry in ("auto", "auto-safe", "yes"):
            entry = "auto-copy-safe"
        else:
            entry += "-copy"
        if entry not in out:
            out.append(entry)
    return ",".join(out) or "no"


def hwdec_value(conf, platform=None, zero_copy=False) -> str:
    """The value for mpv's ``--hwdec`` from main_config's ``"hwdec"``."""
    platform = platform or sys.platform
    setting = (conf or {}).get("hwdec", "auto")
    if setting is None or setting is True:
        setting = "auto"
    if setting is False:
        return "no"
    text = str(setting).strip().lower()
    if text in _OFF:
        return "no"
    if text in _ON or text in _COPY:
        table = _AUTO_HWDEC_ZERO_COPY if zero_copy and text in _ON else _AUTO_HWDEC
        for prefix, value in table.items():
            if platform.startswith(prefix):
                return value
        return "auto-copy-safe"
    return str(setting).strip()


def user_options(conf) -> dict:
    """``"mpv_options"`` from main_config as keyword arguments for MPV()."""
    raw = (conf or {}).get("mpv_options")
    if not isinstance(raw, dict):
        return {}
    options = {}
    for key, value in raw.items():
        name = str(key).strip().lstrip("-").replace("-", "_")
        if not name or name in _RESERVED:
            _l.warning('Ignoring "%s" in mpv_options', key)
            continue
        options[name] = value
    return options


def machine_options(conf, headless=False, vo=None) -> dict:
    """Decode settings plus the user's own overrides, the latter winning.

    ``vo`` is the video output the player has already settled on, if any.
    Apply the result last: ``"mpv_options"`` is the user's final word.
    """
    user = user_options(conf)
    options = {}
    if not headless:
        zero_copy = gpu_effects_expected(conf, vo=user.get("vo", vo))
        options["hwdec"] = hwdec_value(conf, zero_copy=zero_copy)
    options.update(user)
    return options


def va_driver_path(candidates=_VA_DRIVER_DIRS):
    """A VA-API driver folder to hand a bundled mpv, or None to leave it be."""
    if not sys.platform.startswith("linux") or os.environ.get("LIBVA_DRIVERS_PATH"):
        return None
    found = [d for d in candidates if glob.glob(os.path.join(d, "*_drv_video.so"))]
    if not found or found[0] == candidates[0]:
        return None          # nothing to find, or libva's own default works
    return os.pathsep.join(found)


def prepare_environment():
    """Call before starting mpv (it inherits this process's environment)."""
    path = va_driver_path()
    if path:
        os.environ["LIBVA_DRIVERS_PATH"] = path
        _l.info("VA-API drivers: %s", path)
