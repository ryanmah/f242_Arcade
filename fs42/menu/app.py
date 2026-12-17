"""The menu window and its process entry point.

One fullscreen, frameless, always-on-top window with a centred panel.  Pages
are stacked inside the panel.  Input arrives two ways and is treated the
same: Qt key events when this window has focus, and actions on the state bus
when a key landed on the mpv window instead, or came from the phone remote or
a gamepad.
"""

import logging
import multiprocessing
import signal
import sys

from fs42 import ipc, paths

_l = logging.getLogger("MENU")

BUS_POLL_MS = 50
PLAYER_POLL_MS = 1000


def _build_window():
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtGui import QPainter
    from PySide6.QtWidgets import QApplication, QWidget

    from fs42.menu import theme
    from fs42.menu.input import Action, qt_key_to_action
    from fs42.menu.pages import HomePage
    from fs42.menu.effects import EffectsOverlay

    class MenuWindow(QWidget):
        # What closing the menu does.  None: end the process (a menu started
        # for one visit).  A warm menu hides instead (see _Host).
        on_close = None

        def __init__(self):
            super().__init__()
            self.setWindowTitle("FieldStation42 Menu")
            self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
            self.setAttribute(Qt.WA_TranslucentBackground)
            surface = _surface()
            if surface:
                # Drawn into mpv: our "screen" is mpv's OSD canvas.
                from PySide6.QtCore import QRect

                screen = QRect(0, 0, surface["width"], surface["height"])
            else:
                screen = QApplication.primaryScreen().geometry()
            self.setGeometry(screen)
            self.scale = theme.scale_for(screen.height())
            theme.load_fonts()
            self.setStyleSheet(theme.stylesheet(self.scale * theme.TEXT_SCALE))

            # The "screen" of the VCR: a centred column of text with the
            # generous margins a CRT's overscan would have needed.
            self.panel = QWidget(self)
            width = int(min(screen.width() * 0.74, 1440 * self.scale))
            height = int(min(screen.height() * 0.93, 1040 * self.scale))
            self.panel.setGeometry((screen.width() - width) // 2, (screen.height() - height) // 2, width, height)

            # Anything queued before this window existed was aimed at a menu
            # that is gone (or at nothing); start from a clean queue.  This
            # must happen before the first page is published, because the
            # remote treats a published page as "ready for input".
            while ipc.pop(ipc.TOPIC_MENU_INPUT, "menu"):
                pass

            # CRT scanlines and noise over the whole menu, matching what the
            # player puts over the video.
            self.effects = EffectsOverlay(self)
            self.effects.setGeometry(self.rect())

            self.stack = []
            self.push(HomePage(self))

            self.bus_timer = QTimer(self)
            self.bus_timer.timeout.connect(self._drain_bus)
            self.bus_timer.start(BUS_POLL_MS)

            self.player_timer = QTimer(self)
            self.player_timer.timeout.connect(self._check_player)
            self.player_timer.start(PLAYER_POLL_MS)

            self.portal = None
            self.mpv_surface = None
            if surface:
                # mpv's own CRT shader covers the picture; the menu's animated
                # noise would only force a new frame every tick.
                self.effects.hide()
                self.mpv_surface = _MpvSurface(self, surface["width"], surface["height"])
            else:
                # Game Mode with menu_render "window": ask gamescope to draw
                # this window over the video.
                from fs42 import gamescope

                gamescope.mark_overlay(self)

        # ------------------------------------------------------ navigation

        def push(self, page):
            if self.stack:
                self.stack[-1].hide()
            page.setGeometry(0, 0, self.panel.width(), self.panel.height())
            self.stack.append(page)
            page.on_show()
            page.show()
            self.effects.raise_()

        def replace(self, page):
            if self.stack:
                old = self.stack.pop()
                old.hide()
                old.deleteLater()
            self.push(page)

        def pop(self):
            if len(self.stack) <= 1:
                self.close_menu()
                return
            page = self.stack.pop()
            page.hide()
            page.deleteLater()
            self.stack[-1].on_show()
            self.stack[-1].show()

        def pop_to(self, page_type):
            while len(self.stack) > 1 and not isinstance(self.stack[-1], page_type):
                page = self.stack.pop()
                page.hide()
                page.deleteLater()
            self.stack[-1].on_show()
            self.stack[-1].show()

        def close_menu(self):
            top = self.stack[-1] if self.stack else None
            if getattr(top, "busy", False):
                top.say("Still working - please wait", "warn")
                return
            _hand_focus_to_video()
            if self.on_close is not None:
                self.on_close()
            else:
                QApplication.quit()

        # ----------------------------------------------------------- input

        def open_portal(self, url):
            """Replace the menu with the web console (fs42.menu.portal)."""
            from fs42.menu import portal

            surface = self.mpv_surface is not None
            self.portal = portal.build(self.geometry(), url, offscreen=surface, on_close=self.close_menu)
            self.portal.show()
            if surface:
                self.mpv_surface.window = self.portal
                # The player now forwards mouse and typing from mpv's window.
                ipc.set_state(ipc.KEY_PORTAL_INPUT, True)
            else:
                from fs42 import gamescope

                gamescope.mark_overlay(self.portal)
                self.portal.raise_()
                self.portal.activateWindow()
            # Hidden only now, so the video never shows through in between.
            self.hide()

        def dispatch(self, action):
            if self.portal is not None:
                self.portal.handle_action(action)
                return
            if action == Action.MENU.value:
                self.close_menu()
                return
            if self.stack:
                self.stack[-1].handle(action)

        def keyPressEvent(self, event):
            action = qt_key_to_action(event.key(), event.text())
            if action is None:
                return super().keyPressEvent(event)
            self.dispatch(action)
            event.accept()

        def _drain_bus(self):
            for _ in range(64 if self.portal is not None else 8):
                message = ipc.pop(ipc.TOPIC_MENU_INPUT, "menu")
                if not message:
                    break
                if self.mpv_surface is not None:
                    self.mpv_surface.wake()
                if message.get("raw") and self.portal is not None:
                    self.portal.inject(message["raw"])
                    continue
                action = message.get("action")
                if action:
                    self.dispatch(action)

        def _check_player(self):
            # If the player went away (or asked everything to stop), so do we.
            if ipc.shutdown_requested():
                self.close_menu()
                return
            from fs42 import platform_compat

            try:
                player = ipc.get_state(ipc.KEY_PLAYER_PID)
            except Exception:
                player = None
            if player and not platform_compat.pid_alive(int(player)):
                _l.info("The player is gone; closing the menu")
                QApplication.quit()

        # --------------------------------------------------------- painting

        def paintEvent(self, event):
            # One flat VCR blue over the whole picture; no panel outline.
            painter = QPainter(self)
            painter.fillRect(self.rect(), theme.BACKDROP)
            painter.end()

    return MenuWindow


def _hand_focus_to_video():
    """Give the keyboard back to the video window as the menu goes away.

    On Windows only the foreground app may move the foreground, and while
    the menu is up that is us; the player, in the background, cannot do it
    reliably afterwards.  Without this the arrow keys could land on the
    desktop until the video was clicked.
    """
    from fs42 import platform_compat

    if not platform_compat.IS_WINDOWS:
        return
    try:
        pid = ipc.get_state(ipc.KEY_VIDEO_PID)
    except Exception:
        pid = None
    platform_compat.allow_any_foreground()
    if pid:
        platform_compat.focus_window_of_pid(int(pid))


def _surface():
    """{"width", "height"} when the player wants the menu drawn inside mpv."""
    try:
        surface = ipc.get_state(ipc.KEY_MENU_SURFACE)
        if surface and int(surface.get("width", 0)) > 0 and int(surface.get("height", 0)) > 0:
            return {"width": int(surface["width"]), "height": int(surface["height"])}
    except Exception:
        pass
    return None


class _MpvSurface:
    """Render the menu off screen and publish frames for mpv's overlay-add.

    gamescope (Steam Deck Game Mode) shows a single window per game, so a
    menu window of our own is never seen over the video.  Instead the menu
    is painted into a premultiplied BGRA image - exactly the layout mpv's
    ``overlay-add ... bgra`` reads - written to one of two files in turn, and
    the player tells mpv to show it.  Only changed frames are published.
    """

    INTERVAL_MS = 60
    # Nothing has changed for a while: look less often until something does.
    IDLE_INTERVAL_MS = 240
    IDLE_AFTER_TICKS = 25

    def __init__(self, window, width, height):
        import os

        from PySide6.QtCore import QTimer

        self.window = window
        self.width = width
        self.height = height
        folder = paths.frame_dir()
        self.files = [folder / f"menu-frame-{os.getpid()}-{i}.bgra" for i in (0, 1)]
        self.turn = 0
        self.serial = 0
        self.last = None            # the frame mpv is showing
        self.quiet_ticks = 0
        self.timer = QTimer(window)
        self.timer.timeout.connect(self.publish)
        self.timer.start(self.INTERVAL_MS)

    def render(self):
        """The window as a premultiplied BGRA QImage."""
        from PySide6.QtCore import QPoint
        from PySide6.QtGui import QImage, QRegion
        from PySide6.QtWidgets import QWidget

        image = QImage(self.width, self.height, QImage.Format_ARGB32_Premultiplied)
        image.fill(0)
        if hasattr(self.window, "render_frame"):
            self.window.render_frame(image)      # the web portal, with its dropdowns
        else:
            self.window.render(image, QPoint(0, 0), QRegion(), QWidget.RenderFlag.DrawChildren)
        return image

    def publish(self):
        try:
            image = self.render()
            # Most ticks nothing moved.  Comparing the two images in place is
            # a memcmp; this used to copy the frame out and hash it.
            if self.last is not None and image == self.last:
                self.quiet_ticks += 1
                if self.quiet_ticks == self.IDLE_AFTER_TICKS:
                    self.timer.setInterval(self.IDLE_INTERVAL_MS)
                return
            self.wake()
            path = self.files[self.turn]
            with open(path, "wb") as f:
                f.write(image.constBits())
            self.turn ^= 1
            self.serial += 1
            self.last = image
            ipc.set_state(ipc.KEY_MENU_FRAME, {
                "path": str(path), "width": self.width, "height": self.height,
                "stride": image.bytesPerLine(), "serial": self.serial,
            })
        except Exception as e:
            _l.warning("Could not publish a menu frame: %s", e)

    def wake(self):
        """Input arrived or the picture changed: back to the fast cadence."""
        if self.quiet_ticks >= self.IDLE_AFTER_TICKS:
            self.timer.setInterval(self.INTERVAL_MS)
        self.quiet_ticks = 0

    def close(self):
        self.timer.stop()
        try:
            ipc.set_state(ipc.KEY_MENU_FRAME, None)
        except Exception:
            pass
        for path in self.files:
            try:
                path.unlink()
            except OSError:
                pass


class _Host:
    """Owns the menu window for the life of the process.

    A menu started for one visit shows its window and the process ends when
    the window closes.  A *warm* menu (``standby``) is started ahead of time
    by the player and waits, hidden, with Qt and the menu's modules already
    loaded - the slow part of opening - then builds a fresh window each time
    it is asked to appear and goes back to waiting when that closes.

    Waiting costs nothing: a thread sleeps on the player's pipe, and a
    once-a-second timer checks the player is still there.
    """

    def __init__(self, app, standby=None):
        self.app = app
        self.standby = standby
        self.window = None
        self.MenuWindow = _build_window()
        self.timer = None
        self.wake = None
        if standby:
            self._listen(standby["requests"])

    def _listen(self, requests):
        import threading

        from PySide6.QtCore import QObject, QTimer, Signal

        class Wake(QObject):
            requested = Signal(object)

        self.wake = Wake()
        # Emitted on the listening thread, delivered on this one.
        self.wake.requested.connect(self._on_request)

        def listen():
            try:
                while True:
                    self.wake.requested.emit(requests.recv())
            except (EOFError, OSError):
                self.wake.requested.emit(None)      # the player closed the pipe
            except RuntimeError:
                pass                                # Qt is shutting down

        threading.Thread(target=listen, name="fs42-menu-wake", daemon=True).start()
        self.timer = QTimer()
        self.timer.timeout.connect(self._watch_player)
        self.timer.start(PLAYER_POLL_MS)
        self._set_waiting(True)

    @staticmethod
    def _set_waiting(waiting):
        import os

        try:
            if waiting:
                ipc.set_state(ipc.KEY_MENU_WARM, os.getpid())
            elif ipc.get_state(ipc.KEY_MENU_WARM) == os.getpid():
                ipc.set_state(ipc.KEY_MENU_WARM, None)
        except Exception:
            pass

    def show(self):
        window = self.MenuWindow()
        if self.standby:
            # Bound to this window: a page's delayed "close the menu" from an
            # earlier visit must not close the one that is up now.
            window.on_close = lambda: self.hide(window)
        self.window = window
        window.show()
        window.raise_()
        window.activateWindow()
        return window

    def _watch_player(self):
        from fs42 import platform_compat

        if self.window is not None:
            return                  # the window keeps its own watch
        player = self.standby.get("player")
        if ipc.shutdown_requested() or (player and not platform_compat.pid_alive(int(player))):
            self._set_waiting(False)
            self.app.quit()

    def _on_request(self, request):
        if request is None:
            if self.window is None:
                self.app.quit()
            return
        if self.window is not None or not isinstance(request, dict):
            return
        import time

        started = time.monotonic()
        try:
            # A menu started fresh reads everything from disk; so must this.
            from fs42.station_manager import StationManager

            StationManager().reload()
            window = self.show()
            ipc.set_state(ipc.KEY_MENU_SHOWN, request.get("serial"))
        except Exception:
            _l.exception("The warm menu could not open; leaving it to a new one")
            self.window = None
            self._set_waiting(False)
            self.app.quit()
            return
        _l.info("Menu shown in %.0f ms", (time.monotonic() - started) * 1000)
        if window.mpv_surface is None:
            _take_focus()

    def hide(self, window=None):
        """The window's close, for a warm menu: back to waiting."""
        if window is not None and window is not self.window:
            return
        window = self.window
        if window is None:
            return
        if window.portal is not None:
            # The web engine holds a few hundred megabytes; let the process
            # go and the player start a clean one.
            self._set_waiting(False)
            self.app.quit()
            return
        self.window = None
        window.bus_timer.stop()
        window.player_timer.stop()
        if window.mpv_surface is not None:
            window.mpv_surface.close()
        window.hide()
        window.deleteLater()
        self._set_waiting(True)
        _reset_states()

    def close(self):
        """The process is ending."""
        if self.timer is not None:
            self.timer.stop()
            self._set_waiting(False)
        if self.window is None:
            return              # hidden: the states are not ours to touch
        if self.window.mpv_surface is not None:
            self.window.mpv_surface.close()
        _reset_states()


def _reset_states():
    ipc.set_state(ipc.KEY_PORTAL_INPUT, False)
    ipc.set_state(ipc.KEY_INPUT_CAPTURE, False)
    ipc.set_state(ipc.KEY_MENU_PAGE, None)
    # Last: this is what tells the player the menu has gone.
    ipc.set_state(ipc.KEY_MENU_OPEN, False)


def _take_focus():
    """Windows: a window opened by a background process is not given the
    keyboard, and the warm menu has been in the background all along."""
    import os

    from fs42 import platform_compat

    if platform_compat.IS_WINDOWS and not os.environ.get("FS42_NO_FOCUS"):
        platform_compat.focus_window_of_pid_soon(os.getpid(), attempts=4, interval=0.15)


def run_menu_app(standby=None) -> int:
    """Body of the menu process.

    ``standby``: None to show the menu now and exit when it closes, or
    ``{"offscreen": bool, "player": pid, "requests": Connection}`` to wait
    hidden for the player's requests (see ``_Host``).
    """
    import os

    offscreen = bool(standby["offscreen"]) if standby else bool(_surface())
    if offscreen:
        # Nothing of ours appears on screen; mpv shows what we render.
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from fs42.menu import portal

    portal.prepare_environment(offscreen=offscreen)
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication(sys.argv)
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    if standby:
        app.setQuitOnLastWindowClosed(False)

    # Whatever the player has seen, we need our own view of the stations.
    paths.first_run_seed()
    from fs42.station_manager import StationManager

    StationManager()

    host = _Host(app, standby)
    if not standby:
        host.show()
    try:
        return app.exec()
    finally:
        host.close()


def _menu_entry(standby=None):
    """Module-level process target (closures cannot be pickled under spawn)."""
    sys.exit(run_menu_app(standby))


def run_menu(standby=None):
    """Start the menu in its own process; returns the Process."""
    process = multiprocessing.Process(
        target=_menu_entry, args=(standby,), name="fs42-menu-standby" if standby else "fs42-menu")
    if standby:
        # It must never keep the player from exiting.
        process.daemon = True
    process.start()
    return process


if __name__ == "__main__":
    sys.exit(run_menu_app())
