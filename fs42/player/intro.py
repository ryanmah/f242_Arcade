"""The start-up video."""

import os
import time

from fs42 import paths
from fs42.station_manager import StationManager


class IntroMixin:
    INTRO_MAX_SECONDS = 60

    def intro_path(self):
        """The start-up video to play, or None.

        "intro_video" in main_config.json: true (the default) plays the
        bundled one, false skips it, and a path plays that file instead.
        """
        setting = StationManager().server_conf.get("intro_video", True)
        if setting is False or setting in ("", "off", "none", "false"):
            return None
        if isinstance(setting, str) and setting.lower() not in ("true", "on", "default"):
            path = paths.resolve_user_path(setting)
            if path and os.path.exists(str(path)):
                return str(path)
            self._l.warning("intro_video %s not found; using the built-in intro", setting)
        path = paths.resources("docs", "intro.mp4")
        return str(path) if path.exists() else None

    def play_intro(self):
        """Play the start-up video once, before the first channel.

        Any channel change or exit ends it early and is returned for the main
        loop to act on; other commands (the menu, volume) are handled as
        usual and the intro carries on.  Returns None when it simply ended.
        """
        path = self.intro_path()
        if not path:
            return None
        self._l.info(f"Playing the intro {path}")
        try:
            self.clear_picture_effects()
            self.mpv.loop_playlist = "no"
            self.mpv.loop_file = "no"
            from fs42 import picture

            picture.apply_to_mpv(self.mpv, {"mode": "fit", "zoom": 1.0})
            self._set_start(None)
            self.mpv.command("playlist-clear")
            self.mpv.play(path)
        except Exception as e:
            self._l.warning("Could not play the intro: %s", e)
            return None

        started = False
        result = None
        deadline = time.time() + self.INTRO_MAX_SECONDS
        while time.time() < deadline:
            try:
                position = self.mpv.time_pos
                idle = bool(self.mpv.idle_active)
            except Exception:
                position, idle = None, False
            if position is not None:
                started = True
            elif started and idle:
                break
            elif not started and idle and time.time() > deadline - self.INTRO_MAX_SECONDS + 5:
                self._l.warning("The intro did not start; skipping it")
                break
            response = self.input_check_fn()
            if response:
                if self.handle_runtime_command_outcome(response):
                    continue
                result = response
                break
            self.tick_osd()
            time.sleep(0.05)

        # The intro ends on static; cut straight to the channel like a tune
        # rather than fading up from black.
        self._startup_fade = False
        try:
            self.mpv.command("stop")
        except Exception:
            pass
        self.update_filters()
        return result
