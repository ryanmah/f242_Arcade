"""mpv options that depend on the machine rather than on the channel.

Kept out of ``station_player`` so the choices are in one readable place and
testable without starting mpv.

**Hardware decoding.**  mpv decodes in software unless told otherwise, which
is fine for standard-definition tapes and wasteful for HD, HEVC or AV1 files
- on a Steam Deck that is the difference between one busy core and an idle
one.  ``"hwdec"`` in main_config.json:

* ``"auto"`` (the default) - decode on the GPU with the methods mpv itself
  whitelists as safe for the platform, in their *copy* form: frames come back
  to system memory, so every video filter the player uses (the tune-in
  static, the scramble effects, fades) works exactly as it does with
  software decoding.  mpv falls back to software by itself when the GPU
  cannot decode a file.
* ``"no"`` - software decoding, as before.
* anything else - passed to mpv as is (``"auto-safe"`` for zero-copy,
  ``"vaapi"``, ...).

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
_OFF = {"no", "off", "false", "none", "software", ""}
_ON = {"auto", "on", "true", "yes", "default"}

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


def hwdec_value(conf, platform=None) -> str:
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
    if text in _ON:
        for prefix, value in _AUTO_HWDEC.items():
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


def machine_options(conf, headless=False) -> dict:
    """Decode settings plus the user's own overrides, the latter winning."""
    options = {}
    if not headless:
        options["hwdec"] = hwdec_value(conf)
    options.update(user_options(conf))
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
