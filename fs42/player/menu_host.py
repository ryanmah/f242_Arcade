"""Hosting the on-screen menu: its process, its frames drawn inside mpv
(Game Mode), the keys and gamepad that drive it, and the web portal's input."""

import json
import os
import time
from pathlib import Path

from fs42 import ipc, paths, platform_compat
from fs42.station_manager import StationManager

MENU_OVERLAY_ID = 42

# The warm menu: a hidden menu process, ready to appear ("menu_warm" in
# main_config.json turns it off).
MENU_WARM_FIRST_DELAY = 4.0     # after the player starts, out of start-up's way
MENU_WARM_RETRY = 5.0           # before replacing one that has gone
MENU_WARM_CHECK = 1.0           # how often to look in on it
MENU_WARM_GIVE_UP = 3           # consecutive early deaths
MENU_SHOW_TIMEOUT = 3.0         # an unanswered request falls back to a new process


class MenuHostMixin:
    # Read on players built without __init__, too.
    _menu_standby = None            # the hidden process, while the menu is closed
    _menu_pipe = None               # our end of its request pipe
    _menu_standby_offscreen = None  # how it was started: drawing into mpv, or a window
    _menu_standby_started = 0.0
    _menu_warm_at = None            # when to start (or replace) it
    _menu_warm_next_check = 0.0
    _menu_warm_failures = 0
    _menu_shown_warm = False        # is the open menu the warm process?
    _menu_show_serial = 0
    _menu_show_deadline = None      # until the warm menu has answered

    def _focus_video_window(self):
        """Give the video window keyboard focus (Windows).

        Escape, the arrows and the number keys are read by mpv, so the
        window must own the keyboard; Windows does not hand focus to windows
        opened by background processes, which every one of ours is.
        """
        if platform_compat.IS_WINDOWS and not os.environ.get("FS42_NO_FOCUS"):
            platform_compat.focus_window_of_pid_soon(self._mpv_pid())

    def _bind_menu_keys(self):
        """Route keys pressed on the mpv window to the menu.

        mpv owns the fullscreen window, so this is where a keyboard (or an IR
        remote that presents as one) lands.  Escape opens the menu; while it is
        open, navigation keys are forwarded over the state bus so the menu works
        even if the window manager never hands the Qt window keyboard focus.
        The callbacks run on the IPC thread, so they only push messages.
        """
        from fs42.menu.input import MPV_KEY_ACTIONS, Action

        # mpv re-fires a held key at its autorepeat rate.  Navigation may
        # repeat, but slowly; anything that opens, closes or activates must
        # not, or one long press on Escape opens and closes the menu in a loop.
        navigation = {Action.UP.value, Action.DOWN.value, Action.LEFT.value, Action.RIGHT.value,
                      Action.PAGE_UP.value, Action.PAGE_DOWN.value}
        last_fired = {}

        def make(action):
            def callback():
                now = time.monotonic()
                try:
                    menu_open = bool(ipc.get_state(ipc.KEY_MENU_OPEN))
                except Exception:
                    menu_open = False
                gap = 0.12 if (action in navigation and menu_open) else 0.35
                if now - last_fired.get(action, 0.0) < gap:
                    return
                last_fired[action] = now
                try:
                    if menu_open:
                        ipc.push(ipc.TOPIC_MENU_INPUT, {"action": action})
                    elif action == Action.BACK.value:
                        # Escape with no menu up: open it.
                        ipc.push(ipc.TOPIC_PLAYER_CMD, {"command": "menu"})
                    elif action in (Action.UP.value, Action.DOWN.value):
                        # No menu: the arrow keys surf channels, like the
                        # controller's D-pad.
                        ipc.push(ipc.TOPIC_CHANNEL, {"command": "up" if action == Action.UP.value else "down"})
                except Exception as e:
                    self._l.debug("menu key forward failed: %s", e)
            return callback

        try:
            for key, action in MPV_KEY_ACTIONS.items():
                self.mpv.bind_key_press(key, make(action))
        except Exception as e:
            self._l.warning("Could not bind menu keys on mpv: %s", e)

    def _load_portal_input(self):
        """Let the web portal, drawn inside mpv in Game Mode, be clicked and typed into.

        ``portal_input.lua`` stays idle until ``_set_portal_input(True)``.
        """
        self._portal_input = False
        script = Path(__file__).resolve().parent.parent / "menu" / "portal_input.lua"
        if not script.is_file():
            return
        try:
            self.mpv.command("load-script", str(script))
            self.mpv.bind_event("client-message", self._on_client_message)
        except Exception as e:
            self._l.warning("Web portal input unavailable inside mpv: %s", e)

    def _on_client_message(self, data):
        """``script-message fs42-portal-input <json>`` from portal_input.lua."""
        args = (data or {}).get("args") or []
        if len(args) < 2 or args[0] != "fs42-portal-input":
            return
        try:
            raw = json.loads(args[1])
        except (TypeError, ValueError):
            return
        try:
            ipc.push(ipc.TOPIC_MENU_INPUT, {"raw": raw})
        except Exception as e:
            self._l.debug("portal input forward failed: %s", e)

    def _set_portal_input(self, on: bool):
        if bool(on) == bool(getattr(self, "_portal_input", False)):
            return
        self._portal_input = bool(on)
        try:
            self.mpv.command("script-message", "fs42-portal", "on" if on else "off")
        except Exception as e:
            self._l.debug("Could not switch portal input %s: %s", "on" if on else "off", e)

    def _start_gamepad(self):
        try:
            from fs42.menu.gamepad import GamepadReader

            self._gamepad = GamepadReader()
            self._gamepad.start()
        except Exception as e:
            self._l.warning("Gamepad support unavailable: %s", e)

    def _restart_gamepad(self):
        """Pick up a new button map (or a freshly enabled controller)."""
        if self._gamepad is not None:
            try:
                self._gamepad.stop()
            except Exception:
                pass
            self._gamepad = None
        try:
            from fs42.station_io import StationIO

            config = StationIO().load_main_config() or {}
        except Exception:
            config = {}
        if config.get("gamepad", StationManager().server_conf.get("gamepad")):
            self._l.info("Restarting the gamepad reader")
            self._start_gamepad()

    def menu_is_open(self) -> bool:
        process = self.menu_process
        if process is None or not process.is_alive():
            return False
        if self._menu_shown_warm:
            # A warm menu stays alive when it closes; the bus says which.
            try:
                if not self._warm_menu_answered():
                    return True         # still coming up
                return bool(ipc.get_state(ipc.KEY_MENU_OPEN))
            except Exception:
                return True
        return True

    def _warm_menu_answered(self) -> bool:
        """Has the warm menu put its window up for the last request?"""
        if self._menu_show_deadline is None:
            return True
        if ipc.get_state(ipc.KEY_MENU_SHOWN) == self._menu_show_serial:
            self._menu_show_deadline = None
            return True
        return False

    def open_menu(self):
        if self.menu_is_open():
            return
        if self.menu_process is not None:
            # It closed a moment ago and the loop has not tidied up yet.
            self.close_menu()
        from fs42.menu.app import run_menu

        self._l.info("Opening the channel menu")
        ipc.set_state(ipc.KEY_MENU_OPEN, True)
        ipc.set_state(ipc.KEY_INPUT_CAPTURE, False)
        ipc.set_state(ipc.KEY_MENU_FRAME, None)
        ipc.set_state(ipc.KEY_PORTAL_INPUT, False)
        ipc.set_state(ipc.KEY_MENU_PAGE, None)
        ipc.set_state(ipc.KEY_VIDEO_PID, self._mpv_pid())
        self._menu_frame_serial = None
        in_mpv = self._menu_in_mpv()
        if in_mpv:
            width, height = self._osd_size()
            self._l.info("Drawing the menu inside mpv (%dx%d)", width, height)
            ipc.set_state(ipc.KEY_MENU_SURFACE, {"width": width, "height": height})
        else:
            ipc.set_state(ipc.KEY_MENU_SURFACE, None)
        if StationManager().server_conf.get("menu_drop_fullscreen"):
            try:
                self.mpv.fs = False
                self.mpv.ontop = False
                self._menu_fullscreen_dropped = True
            except Exception:
                pass
        standby, self._menu_standby = self._menu_standby, None
        if standby is not None and self._menu_standby_offscreen == in_mpv and self._ask_warm_menu(standby):
            self._menu_shown_warm = True
            self._menu_show_deadline = time.monotonic() + MENU_SHOW_TIMEOUT
            self.menu_process = standby
            return
        self._stop_menu_process(standby)
        self._menu_shown_warm = False
        self._menu_show_deadline = None
        self.menu_process = run_menu()

    def _ask_warm_menu(self, standby) -> bool:
        """Tell the hidden menu to appear.  It only has to build its window."""
        if not standby.is_alive() or self._menu_pipe is None:
            return False
        # Clock-based to start with, so a restarted player never repeats one.
        self._menu_show_serial = max(self._menu_show_serial + 1, int(time.time() * 1000))
        try:
            self._menu_pipe.send({"serial": self._menu_show_serial})
            return True
        except Exception as e:
            self._l.debug("The warm menu's pipe is gone: %s", e)
            return False

    @staticmethod
    def _menu_is_waiting(process) -> bool:
        try:
            return ipc.get_state(ipc.KEY_MENU_WARM) == process.pid
        except Exception:
            return False

    def _stop_menu_process(self, process):
        if process is None:
            return
        self._close_menu_pipe()
        try:
            if process.is_alive():
                process.terminate()
            process.join(timeout=1)
        except Exception:
            pass

    def _close_menu_pipe(self):
        pipe, self._menu_pipe = self._menu_pipe, None
        if pipe is not None:
            try:
                pipe.close()
            except Exception:
                pass

    def _menu_warm_enabled(self) -> bool:
        if getattr(self, "headless", False) or self._menu_warm_failures >= MENU_WARM_GIVE_UP:
            return False
        return bool(StationManager().server_conf.get("menu_warm", True))

    def _keep_menu_warm(self):
        """Start the hidden menu, and replace it when it has gone.

        Called from the playback loops whenever no menu is open.
        """
        now = time.monotonic()
        if now < self._menu_warm_next_check:
            return
        self._menu_warm_next_check = now + MENU_WARM_CHECK
        standby = self._menu_standby
        if standby is not None:
            if standby.is_alive():
                return
            self._menu_standby = None
            self._close_menu_pipe()
            self._menu_warm_at = now + MENU_WARM_RETRY
            if now - self._menu_standby_started < 10:
                self._menu_warm_failures += 1
                if self._menu_warm_failures >= MENU_WARM_GIVE_UP:
                    self._l.warning("The warm menu keeps exiting; the menu will start on demand instead")
            else:
                self._menu_warm_failures = 0
            return
        if not self._menu_warm_enabled():
            return
        if self._menu_warm_at is None:
            self._menu_warm_at = now + MENU_WARM_FIRST_DELAY
            return
        if now < self._menu_warm_at:
            return
        import multiprocessing

        from fs42.menu.app import run_menu

        theirs = None
        try:
            self._close_menu_pipe()
            self._menu_pipe, theirs = multiprocessing.Pipe()
            self._menu_standby_offscreen = self._menu_in_mpv()
            self._menu_standby_started = now
            self._menu_standby = run_menu({
                "offscreen": self._menu_standby_offscreen,
                "player": os.getpid(),
                "requests": theirs,
            })
            self._l.info("Menu warmed up (pid %s)", self._menu_standby.pid)
        except Exception as e:
            self._l.warning("Could not warm up the menu: %s", e)
            self._menu_standby = None
            self._close_menu_pipe()
            self._menu_warm_failures += 1
            self._menu_warm_at = now + MENU_WARM_RETRY
        finally:
            if theirs is not None:
                theirs.close()      # the child has its own copy

    def stop_menu(self):
        """Shutting down: end the menu, shown or hidden."""
        self._stop_menu_process(self.menu_process)
        self._stop_menu_process(self._menu_standby)
        self.menu_process = None
        self._menu_standby = None

    def close_menu(self):
        """Called once the menu has gone: its process exited, or (warm) it hid."""
        process = self.menu_process
        if process is not None:
            if self._menu_shown_warm and process.is_alive() and self._menu_is_waiting(process):
                # Hidden again, and ready for next time.
                self._menu_standby = process
            else:
                # Gone, or on its way out (it leaves after the web portal).
                try:
                    process.join(timeout=0.5)
                except Exception:
                    pass
                if self._menu_shown_warm:
                    self._close_menu_pipe()
                self._menu_warm_at = time.monotonic() + 1.0
        self.menu_process = None
        self._menu_shown_warm = False
        self._menu_show_deadline = None
        ipc.set_state(ipc.KEY_MENU_OPEN, False)
        ipc.set_state(ipc.KEY_INPUT_CAPTURE, False)
        if getattr(self, "_menu_frame_serial", None) is not None:
            try:
                self.mpv.command("overlay-remove", MENU_OVERLAY_ID)
            except Exception:
                pass
        self._menu_frame_serial = None
        ipc.set_state(ipc.KEY_MENU_SURFACE, None)
        ipc.set_state(ipc.KEY_MENU_FRAME, None)
        ipc.set_state(ipc.KEY_PORTAL_INPUT, False)
        self._set_portal_input(False)
        # A menu that was killed leaves its last frames behind.
        paths.clear_frames()
        self._focus_video_window()
        if self._menu_fullscreen_dropped:
            try:
                self.mpv.fs = self._fullscreen
            except Exception:
                pass
            self._menu_fullscreen_dropped = False

    def poll_menu(self):
        """Notice the menu closing.  Cheap enough for the 50ms wait loops."""
        process = self.menu_process
        if process is None:
            self._keep_menu_warm()
            return
        if not process.is_alive():
            self.close_menu()
            return
        if self._menu_shown_warm and not self._poll_warm_menu(process):
            return
        self._show_menu_frame()
        try:
            self._set_portal_input(bool(ipc.get_state(ipc.KEY_PORTAL_INPUT)))
        except Exception:
            pass

    def _poll_warm_menu(self, process) -> bool:
        """False once the warm menu has hidden itself (or been replaced)."""
        try:
            if not self._warm_menu_answered():
                if time.monotonic() > self._menu_show_deadline:
                    from fs42.menu.app import run_menu

                    self._l.warning("The warm menu did not answer; starting a new one")
                    self._stop_menu_process(process)
                    self._menu_shown_warm = False
                    self._menu_show_deadline = None
                    self.menu_process = run_menu()
                    return False
            elif not ipc.get_state(ipc.KEY_MENU_OPEN):
                self.close_menu()
                return False
        except Exception as e:
            self._l.debug("Could not check on the warm menu: %s", e)
        return True

    def _menu_in_mpv(self) -> bool:
        """Draw the menu inside the video window instead of as its own window.

        "menu_render" in main_config.json: "mpv", "window", or "auto" (the
        default: inside mpv under gamescope, where a second window would
        never be shown over the video).
        """
        mode = str(StationManager().server_conf.get("menu_render") or "auto").lower()
        if mode == "mpv":
            return True
        if mode == "window":
            return False
        from fs42 import gamescope

        return gamescope.active()

    def _osd_size(self):
        try:
            width, height = int(self.mpv.osd_width or 0), int(self.mpv.osd_height or 0)
            if width > 0 and height > 0:
                return width, height
        except Exception:
            pass
        return 1280, 800

    def _show_menu_frame(self):
        """Hand the menu's latest off-screen frame to mpv."""
        try:
            frame = ipc.get_state(ipc.KEY_MENU_FRAME)
        except Exception:
            return
        if not frame or frame.get("serial") == self._menu_frame_serial:
            return
        try:
            self.mpv.command("overlay-add", MENU_OVERLAY_ID, 0, 0, frame["path"], 0, "bgra",
                             int(frame["width"]), int(frame["height"]), int(frame["stride"]))
            self._menu_frame_serial = frame.get("serial")
        except Exception as e:
            self._l.debug("Could not show the menu frame: %s", e)
