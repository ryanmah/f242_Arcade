"""Everything drawn over or into the picture: the CRT look, the tune-in
static, scrambled channels, the fade at the end of a clipped programme, and
the see-through layer that carries the CRT look over the guide channel.

**Where the signal effects run.**  Upstream draws static and scrambles with
ffmpeg filters on the CPU.  Here they are GPU shaders
(``fs42.player.signal_shaders``) whenever mpv is drawing with one of its GPU
renderers (``vo=gpu-next``, the default on Windows and the Linux desktop, or
``vo=gpu``, which Steam's Game Mode uses), and the original filters
otherwise.  ``"signal_effects"`` in main_config.json:

* ``"auto"`` (default) - shaders on a GPU renderer, filters on anything else.
* ``"gpu"`` - shaders whatever the renderer.
* ``"cpu"`` - always the filters, as upstream.

A station's own ``station_fx`` is an ffmpeg filter string, so it always runs
on the CPU; the player switches hardware decoding to its copy form first, the
one case where decoded frames have to come back to system memory.
"""

import multiprocessing
import time

from fs42 import mpv_setup
from fs42.player import shaders, signal_shaders


class EffectsHostMixin:
    # Set lazily: these are also read on players built without __init__.
    _fx_stack = None          # ShaderStack for this mpv
    _fx_gpu = None            # None until mpv has said which renderer it is using
    _fx_waited = False        # have we waited for mpv's window once already?
    _fx_cpu_filter = True     # is something (possibly) in mpv's vf list?
    _fx_scramble_gpu = False  # is the current scramble a shader?
    _fx_fade = None           # (started, seconds) while fading to black
    _fx_dimmed = False        # has the fade left mpv's brightness changed?
    _fx_copy_decode = False   # has hwdec been checked/switched for CPU filters?

    # ------------------------------------------------------- GPU or CPU

    def _shader_stack(self):
        if self._fx_stack is None:
            shaders.cleanup_stale_files()
            self._fx_stack = shaders.ShaderStack(self.mpv)
        return self._fx_stack

    def _effects_on_gpu(self) -> bool:
        """Whether the static and scrambles are shaders on this mpv."""
        if self._fx_gpu is not None:
            return self._fx_gpu
        if self.mpv is None or getattr(self, "headless", False):
            return False
        setting = mpv_setup.signal_setting(self._server_conf())
        vo = None
        if setting == "cpu":
            decided = False
        elif setting == "gpu":
            decided = True
        else:
            vo = self._current_vo()
            if not vo and not self._fx_waited:
                # mpv opens its window a moment after it starts.  Wait for
                # it once rather than start on the wrong path.
                self._fx_waited = True
                deadline = time.monotonic() + 2.0
                while not vo and time.monotonic() < deadline:
                    time.sleep(0.05)
                    vo = self._current_vo()
            if not vo:
                return False            # no window (yet): ask again next time
            decided = vo in mpv_setup.GPU_RENDERERS
        self._fx_gpu = decided
        self._l.info("Signal effects (static, scrambles) run on the %s (%s)", "GPU" if decided else "CPU",
                     f"mpv renderer: {vo}" if vo else f'"signal_effects": "{setting}"')
        return decided

    def _current_vo(self):
        try:
            return self.mpv.command("get_property", "current-vo")
        except Exception:
            return None

    @staticmethod
    def _server_conf():
        from fs42.station_manager import StationManager

        return StationManager().server_conf

    def _set_signal_shader(self, source) -> bool:
        return self._shader_stack().set("signal", source)

    def _set_cpu_filter(self, value):
        """mpv's ``vf``, the upstream way.  Lets a TimeoutError through."""
        if value:
            self._use_copy_decoding()
        elif not self._fx_cpu_filter and self._fx_gpu:
            return                      # nothing of ours in there to clear
        self.mpv.vf = value
        self._fx_cpu_filter = bool(value)

    def _use_copy_decoding(self):
        """CPU filters need frames in system memory: make sure they are."""
        if self._fx_copy_decode:
            return
        self._fx_copy_decode = True
        if getattr(self, "headless", False):
            return
        try:
            current = self.mpv.command("get_property", "hwdec")
            if isinstance(current, (list, tuple)):
                current = ",".join(str(entry) for entry in current)
            wanted = mpv_setup.copy_form(current)
            if wanted != current:
                self.mpv.command("set_property", "hwdec", wanted)
                self._l.info("A CPU video filter is in use: hwdec %s -> %s", current, wanted)
        except Exception as e:
            self._l.debug("Could not check hwdec for a CPU filter: %s", e)

    # ------------------------------------------------------- the effects

    def show_reception(self):
        """Tune-in static, as strong as the reception is bad (none if perfect)."""
        perfect = self.reception.is_perfect()
        if self._effects_on_gpu():
            source = None if perfect else signal_shaders.reception(self.reception.chaos)
            if self._set_signal_shader(source):
                self._fx_scramble_gpu = False
                self._set_cpu_filter("")
                return
        self._set_cpu_filter("" if perfect else self.reception.filter())

    def show_scramble(self, name):
        """One of ``scramble_effects`` (or the station's own ``station_fx``)."""
        self._end_fade()
        if self._effects_on_gpu():
            source = signal_shaders.scramble(name)
            if source and self._set_signal_shader(source):
                self._fx_scramble_gpu = True
                self._set_cpu_filter("")
                return
            self._set_signal_shader(None)
        self._fx_scramble_gpu = False
        self._set_cpu_filter(self.scramble_effects[name])

    def update_scramble(self):
        """Keep a scramble moving.  The shaders animate by themselves."""
        if self._fx_scramble_gpu or self.scrambler is None:
            return
        self._set_cpu_filter(self.scrambler.update_filter())

    def show_fade_out(self, seconds):
        """Fade the picture to black over ``seconds``."""
        if self._effects_on_gpu():
            self._fx_fade = (time.monotonic(), max(0.05, float(seconds)))
            self._tick_fade()
        else:
            self._set_cpu_filter(f"fade=t=out:st=0:d={seconds}")

    def _tick_fade(self):
        """Called every pass of the playback loop."""
        if self._fx_fade is None:
            return
        started, seconds = self._fx_fade
        done = min(1.0, (time.monotonic() - started) / seconds)
        try:
            self.mpv.command("set_property", "brightness", -100.0 * done)
            self._fx_dimmed = True
        except Exception as e:
            self._l.debug("Could not fade the picture: %s", e)
            self._fx_fade = None
            return
        if done >= 1.0:
            self._fx_fade = None        # stays black until cleared

    def _end_fade(self):
        self._fx_fade = None
        if self._fx_dimmed:
            self._fx_dimmed = False
            try:
                self.mpv.command("set_property", "brightness", 0)
            except Exception as e:
                self._l.debug("Could not restore brightness: %s", e)

    def clear_picture_effects(self, keep_reception=False):
        """Back to a clean picture.  ``keep_reception`` leaves tune-in static
        that is still clearing (a channel change in progress) alone."""
        self._end_fade()
        self._fx_scramble_gpu = False
        if keep_reception and not self.reception.is_perfect():
            self.show_reception()
            return
        if self._effects_on_gpu():
            self._set_signal_shader(None)
        self._set_cpu_filter("")

    def cleanup_shaders(self):
        shaders.cleanup_files()

    # ------------------------------------------------------- CRT overlay

    def _overlay_alive(self):
        process = getattr(self, "overlay_process", None)
        return process is not None and process.is_alive()

    def _overlay_send(self, message, values=None):
        """Show/hide/update the see-through CRT layer used over the guide."""
        from fs42 import video_effects

        values = video_effects.clean(values) if values is not None else video_effects.load()
        if message == "show" and video_effects.is_off(values):
            message = "hide"
        if message in ("hide", "values") and not self._overlay_alive():
            return
        if message == "show" and not self._overlay_alive():
            if self._overlay_supported is None:
                from fs42.effects_overlay import compositing_available

                self._overlay_supported = compositing_available()
                if not self._overlay_supported:
                    self._l.info("No compositor: video effects will not cover the guide channel")
            if not self._overlay_supported:
                return
            try:
                from fs42.effects_overlay import _overlay_entry

                self.overlay_queue = multiprocessing.Queue()
                self.overlay_process = multiprocessing.Process(
                    target=_overlay_entry, args=(self.overlay_queue,), name="fs42-effects")
                self.overlay_process.daemon = True
                self.overlay_process.start()
            except Exception as e:
                self._l.warning("Could not start the effects overlay: %s", e)
                self.overlay_process = None
                return
        try:
            if message == "hide":
                self.overlay_queue.put(("hide",))
            else:
                self.overlay_queue.put((message, values))
        except Exception:
            pass

    def _stop_overlay(self):
        if self.overlay_process is None:
            return
        try:
            if self.overlay_process.is_alive():
                self.overlay_queue.put(("exit",))
                self.overlay_process.join(timeout=2)
            if self.overlay_process.is_alive():
                self.overlay_process.terminate()
        except Exception:
            pass
        self.overlay_process = None
        self.overlay_queue = None

    def apply_video_effects(self, values=None):
        """Put the CRT scanline/noise shader on mpv (saved settings by default)."""
        from fs42 import video_effects

        values = video_effects.clean(values) if values is not None else video_effects.load()
        # (Called once from __init__ before the overlay attributes exist.)
        if getattr(self, "_guide_showing", False):
            self._overlay_send("show", values)
        elif hasattr(self, "overlay_process"):
            self._overlay_send("values", values)
        if self.mpv is None:
            return
        source = None if video_effects.is_off(values) else video_effects.shader_source(values)
        if self._shader_stack().set("crt", source):
            self._l.info("Video effects: scanlines %.0f%% every %dpx, noise %.0f%% at %dpx",
                         values["scanline_opacity"] * 100, values["scanline_size"],
                         values["noise_opacity"] * 100, values["noise_grain"])
