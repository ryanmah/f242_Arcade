"""Starting mpv, and everything that talks to it about itself rather than
about a programme: options, crash handling, volume, the on-screen display."""

import logging
import os
from pathlib import Path

from python_mpv_jsonipc import MPV

from fs42 import ipc, paths, platform_compat
from fs42.station_manager import StationManager


def _remember_volume(level: int):
    """Keep the volume in main_config.json so the next start uses it."""
    try:
        import json

        from fs42.platform_compat import atomic_write_text

        path = paths.confs("main_config.json")
        try:
            with open(path) as f:
                config = json.load(f)
            if not isinstance(config, dict):
                config = {}
        except FileNotFoundError:
            config = {}
        if config.get("volume") == level:
            return
        config["volume"] = level
        atomic_write_text(path, json.dumps(config, indent=4))
    except Exception as e:
        logging.getLogger("FieldPlayer").debug("Could not save the volume: %s", e)

def _caption_options(on: bool) -> dict:
    if on:
        return {"sid": "auto", "sub_auto": "exact", "sub_visibility": True}
    return {"sid": "no", "sub_auto": "no", "sub_visibility": False}


class MpvHostMixin:
    # Called (on mpv's reader thread) when mpv dies without being asked to.
    on_mpv_crash = None

    def _start_mpv(self, start_it):
        """Start (or attach to) mpv with this machine's options."""
        self._l.info("Starting MPV instance")

        # python-mpv-jsonipc adds the \\.\pipe\ prefix itself on Windows,
        # so this must be a bare name there and a real path elsewhere.
        self.ipc_endpoint = platform_compat.mpv_ipc_name()
        mpv_binary = paths.bin_path("mpv") if start_it else None
        if start_it and mpv_binary is None:
            self._l.error(
                "Could not find mpv. Install it or set \"mpv_path\" in %s",
                paths.confs("main_config.json"),
            )

        mpv_kwargs = {
            "start_mpv": start_it,
            "ipc_socket": self.ipc_endpoint,
            "input_default_bindings": False,
            # "View: Fullscreen / Windowed" on the menu.
            "fs": bool(StationManager().server_conf.get("fullscreen", True)),
            # A window, when there is one, never bigger than the screen.
            "autofit_larger": "80%x80%",
            # Captions: off unless turned on from the menu.  sid=no stops
            # mpv picking an embedded or side-by-side subtitle track at
            # all; sub-visibility hides one even if a remote selects it.
            **_caption_options(bool(StationManager().server_conf.get("captions", False))),
            "idle": True,
            "force_window": True,
            # Still images (title cards, PPV art) stay up until replaced.
            "image_display_duration": "inf",
            "script_opts": "osc-idlescreen=no",
            "hr_seek": "yes",
        }
        if self.headless:
            # Upstream's "headless": audio only, no video window at all.
            mpv_kwargs.pop("fs", None)
            mpv_kwargs.pop("force_window", None)
            mpv_kwargs.pop("autofit_larger", None)
            mpv_kwargs["vo"] = "null"
            mpv_kwargs["audio_display"] = "no"
        saved_volume = StationManager().server_conf.get("volume")
        if isinstance(saved_volume, (int, float)):
            mpv_kwargs["volume"] = max(0, min(100, int(saved_volume)))
        from fs42 import gamescope

        if start_it and not self.headless and gamescope.active():
            # Under gamescope mpv's Vulkan output trips gamescope's own
            # WSI layer ("vkroots.h: Assertion `obj' failed") and mpv
            # aborts as soon as its window opens.  The same renderer
            # over OpenGL is fine.
            mpv_kwargs["vo"] = "gpu"
            mpv_kwargs["gpu_api"] = StationManager().server_conf.get("gamescope_gpu_api") or "opengl"
            self._l.info("gamescope: mpv uses vo=gpu, gpu-api=%s", mpv_kwargs["gpu_api"])
        # Hardware decoding, then the user's own "mpv_options" - last, so
        # they can overrule anything above.
        from fs42 import mpv_setup

        if start_it:
            mpv_setup.prepare_environment()
        mpv_kwargs.update(mpv_setup.machine_options(
            StationManager().server_conf, headless=self.headless, vo=mpv_kwargs.get("vo")))
        if start_it and not self.headless:
            self._l.info("mpv decoding: hwdec=%s", mpv_kwargs.get("hwdec"))
        if mpv_binary is not None:
            mpv_kwargs["mpv_location"] = str(mpv_binary)
        if start_it and self._mpv_supports(mpv_binary, "osd-fonts-dir"):
            # Lets the OSD (channel number and name) use the same VCR
            # face as the menu without installing the font.  mpv 0.40+;
            # older builds only know sub-fonts-dir, which leaves the OSD
            # on its default face.
            mpv_kwargs["osd_fonts_dir"] = str(paths.menu_fonts_dir())
        if start_it:
            # Closing the mpv window or pressing q is the only "I want out"
            # affordance in a windowed build with no console.
            mpv_kwargs["quit_callback"] = self._on_mpv_quit

        self.mpv = MPV(**mpv_kwargs)
        if start_it:
            # So whoever outlives this process can find its mpv.
            ipc.set_state(ipc.KEY_PLAYER_PID, os.getpid())
            ipc.set_state(ipc.KEY_VIDEO_PID, self._mpv_pid())
        if start_it and not self.headless:
            self._bind_menu_keys()
            self._load_portal_input()
            self._focus_video_window()
            self.apply_video_effects()
        return self.mpv

    @staticmethod
    def _mpv_supports(binary, option: str) -> bool:
        """Whether this mpv knows an option (only probed for non-bundled mpv)."""
        if binary is None:
            return False
        try:
            if paths.bin_dir() in Path(binary).parents:
                return True         # the bundled build is recent enough
            result = platform_compat.run_hidden(
                [str(binary), "--no-config", "--list-options"], capture_output=True, text=True, timeout=10
            )
            return f"--{option}" in (result.stdout or "")
        except Exception:
            return False

    def _on_mpv_quit(self):
        """mpv is gone.

        Closed by the user (or by us): bring the whole app down with it.
        Crashed - a GPU driver hiccup, a resume from sleep - is different:
        this is an appliance, so the player bows out and the supervisor
        starts a fresh one, picture and all, instead of the app vanishing.
        """
        if getattr(self, "_mpv_crash_handled", False):
            return
        code = None if getattr(self, "_mpv_closed", False) else self._mpv_exit_code()
        crashed = code is not None and code not in (0, 4)
        if crashed and callable(self.on_mpv_crash):
            self._l.error("mpv died unexpectedly (exit code %s) - restarting the player", code)
            self._mpv_crash_handled = True
            try:
                self.on_mpv_crash()
                return
            except Exception as e:
                self._mpv_crash_handled = False
                self._l.debug("crash handler failed: %s", e)
        self._l.info("mpv exited - requesting application shutdown")
        try:
            ipc.request_shutdown("mpv_quit")
        except Exception:
            pass

    def _mpv_exit_code(self):
        """mpv's exit status once it has stopped, or None if unknown."""
        try:
            process = self.mpv.mpv_process.process
        except AttributeError:
            return None
        try:
            return process.wait(timeout=2)
        except Exception:
            return process.poll()

    def attach_osd(self):
        """Create the on-screen display bound to this mpv instance."""
        try:
            from fs42.osd.backends import create_backend

            self.osd = create_backend(self.mpv)
        except Exception as e:
            self._l.warning("On-screen display unavailable: %s", e)
            self.osd = None
        return self.osd

    def tick_osd(self):
        self.poll_menu()
        if self.osd is not None:
            try:
                self.osd.tick()
            except Exception as e:
                self._l.debug("OSD tick failed: %s", e)
                self.osd = None

    def set_volume(self, action):
        """Volume through mpv rather than the system mixer.

        Upstream shelled out to amixer/pactl/wpctl, none of which exist on
        Windows.  Driving mpv's own properties also scopes volume to the TV
        rather than the whole machine, which is what an appliance should do.
        """
        step = StationManager().server_conf.get("volume_step", 5)
        try:
            current = self.mpv.volume
            current = 100 if current is None else float(current)
            if action == "up":
                self.mpv.volume = min(100.0, current + step)
            elif action == "down":
                self.mpv.volume = max(0.0, current - step)
            elif action == "mute":
                self.mpv.mute = not bool(self.mpv.mute)
            elif str(action).isdigit():
                # An absolute level, from the menu's volume slider.
                self.mpv.volume = float(max(0, min(100, int(action))))
                if self.mpv.mute:
                    self.mpv.mute = False
            muted = bool(self.mpv.mute)
            level = int(round(float(self.mpv.volume or 0)))
        except Exception as e:
            self._l.warning("Volume command '%s' failed: %s", action, e)
            return None
        if action != "mute":
            _remember_volume(level)

        response = {
            "volume": f"{level}%",
            "level": level,
            "muted": muted,
            "method": "mpv",
        }
        ipc.set_volume(response)
        return response

    def _mpv_pid(self):
        try:
            return self.mpv.mpv_process.process.pid
        except AttributeError:
            return None

    def _close_mpv(self):
        if getattr(self, "_mpv_closed", False):
            return
        self._mpv_closed = True
        try:
            self.mpv.terminate()
        except Exception as e:
            self._l.debug("mpv terminate raised: %s", e)

    def _set_start(self, seconds):
        """Where the next file mpv opens starts playing (None: the beginning)."""
        try:
            self.mpv.start = f"{float(seconds):.3f}" if seconds else "none"
        except Exception as e:
            self._l.debug("Could not set the start position: %s", e)
