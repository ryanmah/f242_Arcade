"""mpv's list of user shaders, owned in one place.

Two things want a shader on the picture at the same time: the signal effect
of the moment (tune-in static, a scrambled channel) and the CRT look.  mpv
has a single ``glsl-shaders`` list, so this keeps the layers in order and
hands mpv the whole list whenever one of them changes.

Sources are written to files named after their content.  mpv only reloads
when the list changes, and it keeps compiled shaders around, so coming back
to a shader it has seen (every tune-in replays the same ten static levels)
costs nothing.
"""

import hashlib
import logging
import os

from fs42 import paths

_l = logging.getLogger("SHADERS")

LAYERS = ("signal", "crt")          # drawn in this order
PREFIX = "fs42_fx_"
OLD_PREFIXES = ("fs42_crt_",)       # what 1.1 and earlier called them


class ShaderStack:
    def __init__(self, mpv, folder=None):
        self.mpv = mpv
        self.folder = folder or paths.cache()
        self.sources = {layer: None for layer in LAYERS}
        self.applied = None
        self._files = {}

    def _path(self, source):
        digest = hashlib.sha1(source.encode("utf-8")).hexdigest()[:16]
        path = self._files.get(digest)
        if path is None:
            self.folder.mkdir(parents=True, exist_ok=True)
            path = self.folder / f"{PREFIX}{os.getpid()}_{digest}.glsl"
            path.write_text(source, encoding="utf-8")
            self._files[digest] = path
        return str(path)

    def set(self, layer, source) -> bool:
        """Put ``source`` (or nothing, for None) on a layer.  True if mpv has it."""
        if layer not in self.sources:
            raise KeyError(layer)
        self.sources[layer] = source or None
        return self.push()

    def get(self, layer):
        return self.sources.get(layer)

    def push(self) -> bool:
        try:
            wanted = [self._path(self.sources[layer]) for layer in LAYERS if self.sources[layer]]
        except OSError as e:
            _l.warning("Could not write a shader: %s", e)
            return False
        if wanted == self.applied:
            return True
        try:
            # One property write, so mpv never renders a half-built list.
            self.mpv.command("set_property", "glsl-shaders", wanted)
        except Exception as e:
            _l.warning("Could not hand mpv its shaders: %s", e)
            return False
        self.applied = wanted
        return True

    def cleanup(self):
        cleanup_files(self.folder)
        self._files = {}


def cleanup_files(folder=None):
    """Remove this process's shader files."""
    folder = folder or paths.cache()
    try:
        for path in folder.glob(f"{PREFIX}{os.getpid()}_*.glsl"):
            path.unlink()
    except OSError:
        pass


def cleanup_stale_files(folder=None):
    """Remove shader files left by players that are no longer running."""
    folder = folder or paths.cache()
    try:
        import psutil

        for prefix in (PREFIX,) + OLD_PREFIXES:
            for path in folder.glob(f"{prefix}*.glsl"):
                owner = path.name[len(prefix):].split("_", 1)[0]
                if owner.isdigit() and int(owner) != os.getpid() and not psutil.pid_exists(int(owner)):
                    path.unlink()
    except Exception:
        pass
