"""The web console, opened inside the TV window.

"Open web portal" on the menu used to hand the console to the system browser,
which on a Steam Deck in Game Mode never appears (gamescope shows one window
per game) and on a TV box means reaching for another device.  Instead the
menu process swaps its own window for this one: the real web console in a
QtWebEngine view with a slim toolbar, covering the video.

Two ways it reaches the screen, the same two the menu uses:

* **Window** (Windows, Linux desktop, SteamOS Desktop Mode): a frameless,
  always-on-top window over the video.  Mouse, touch and keyboard arrive as
  ordinary Qt input.
* **Inside mpv** (Game Mode): rendered off screen and shown through mpv's
  ``overlay-add``, exactly like the menu.  mpv owns the only visible window,
  so ``portal_input.lua`` forwards clicks, wheel, touch (which arrives as a
  mouse) and typing over the state bus; ``inject`` replays them here.

Either way, the gamepad and the phone remote still work: B / Back returns to
the TV, the D-pad scrolls and moves between fields, A clicks.
"""

import logging
import os
import sys

from fs42 import ipc, paths

_l = logging.getLogger("PORTAL")

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]", ""}

# mpv key names (from portal_input.lua) -> Qt key name, text.
_MPV_KEYS = {
    "BS": ("Key_Backspace", ""),
    "DEL": ("Key_Delete", ""),
    "ENTER": ("Key_Return", "\r"),
    "KP_ENTER": ("Key_Enter", "\r"),
    "TAB": ("Key_Tab", "\t"),
    "LEFT": ("Key_Left", ""),
    "RIGHT": ("Key_Right", ""),
    "UP": ("Key_Up", ""),
    "DOWN": ("Key_Down", ""),
    "HOME": ("Key_Home", ""),
    "END": ("Key_End", ""),
    "PGUP": ("Key_PageUp", ""),
    "PGDWN": ("Key_PageDown", ""),
    "SPACE": ("Key_Space", " "),
    "ESC": ("Key_Escape", ""),
}


# ------------------------------------------------------------------ settings

def mode() -> str:
    """"app" (the console in the TV window) or "browser" (system browser).

    ``web_portal`` in main_config.json; anything else means "app".
    """
    try:
        from fs42.station_io import StationIO

        value = str((StationIO().load_main_config() or {}).get("web_portal", "app")).lower()
    except Exception:
        value = "app"
    return "browser" if value == "browser" else "app"


def available() -> bool:
    """QtWebEngine is importable (bundled, or installed when run from source)."""
    try:
        import PySide6.QtWebEngineWidgets  # noqa: F401
        return True
    except Exception as e:
        _l.info("QtWebEngine unavailable, the portal opens in a browser: %s", e)
        return False


def portal_url(port=None, path="/") -> str:
    if port is None:
        from fs42.station_manager import StationManager

        port = StationManager().server_conf.get("server_port", 4242)
    return f"http://127.0.0.1:{int(port)}{path}"


def is_local(url) -> bool:
    """True for pages FieldStation42 serves itself (and about:/data: URLs)."""
    scheme = url.scheme()
    if scheme in ("about", "data", "blob", "qrc", "chrome-error"):
        return True
    return scheme in ("http", "https") and url.host().lower() in LOCAL_HOSTS


def prepare_environment(offscreen: bool):
    """Settings QtWebEngine reads once.  Call before QApplication exists.

    Cheap - only QtCore is imported - so the menu does it every time and only
    loads QtWebEngine itself if the portal is actually opened.
    """
    flags = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "").split()
    if offscreen:
        # No GPU context exists off screen; Chromium and Qt Quick both have
        # to draw in software for the frames to be readable.
        os.environ.setdefault("QT_QUICK_BACKEND", "software")
        if "--disable-gpu" not in flags:
            flags.append("--disable-gpu")
    if sys.platform.startswith("linux"):
        # Chromium's sandbox needs user namespaces that Flatpak, the Steam
        # runtime and some distros refuse.  The portal only shows pages this
        # app serves itself (other hosts are refused below).
        os.environ.setdefault("QTWEBENGINE_DISABLE_SANDBOX", "1")
    if flags:
        os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = " ".join(flags)
    try:
        from PySide6.QtCore import QCoreApplication, Qt

        QCoreApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
    except Exception:
        pass


def _api_key():
    try:
        from fs42.station_manager import StationManager

        return StationManager().api_key()
    except Exception:
        return None


def _scale(height: int) -> float:
    return max(1.0, height / 800.0)


# -------------------------------------------------------------------- window

def build(geometry, url, offscreen, on_close):
    """Create the portal window.  Imports QtWebEngine; call only when needed."""
    from PySide6.QtCore import QEvent, QEventLoop, QPoint, QPointF, Qt, QTimer, QUrl
    from PySide6.QtGui import (
        QColor, QDesktopServices, QKeyEvent, QKeySequence, QMouseEvent, QPainter, QShortcut, QWheelEvent,
    )
    from PySide6.QtWidgets import (
        QApplication, QHBoxLayout, QLabel, QLineEdit, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
    )
    from PySide6.QtWebEngineCore import (
        QWebEnginePage, QWebEngineProfile, QWebEngineUrlRequestInterceptor,
    )
    from PySide6.QtWebEngineWidgets import QWebEngineView

    scale = _scale(geometry.height())

    class _KeyInterceptor(QWebEngineUrlRequestInterceptor):
        """Sign requests to our own server when an API key is configured."""

        def __init__(self, key, parent=None):
            super().__init__(parent)
            self.key = key.encode()

        def interceptRequest(self, info):
            if info.requestUrl().host().lower() in LOCAL_HOSTS:
                info.setHttpHeader(b"X-API-Key", self.key)

    class _Dialog(QWidget):
        """alert / confirm / prompt drawn inside the window.

        Qt's own dialogs would be separate windows, which neither gamescope
        nor the off-screen frames would ever show.
        """

        def __init__(self, host):
            super().__init__(host)
            self.host = host
            self.loop = None
            self.result = False
            self.setAttribute(Qt.WA_StyledBackground, True)
            self.setObjectName("portalDialog")
            box = QWidget(self)
            box.setObjectName("portalDialogBox")
            self.box = box
            layout = QVBoxLayout(box)
            layout.setContentsMargins(int(22 * scale), int(18 * scale), int(22 * scale), int(18 * scale))
            layout.setSpacing(int(14 * scale))
            self.text = QLabel(box)
            self.text.setWordWrap(True)
            self.text.setTextFormat(Qt.PlainText)
            layout.addWidget(self.text)
            self.edit = QLineEdit(box)
            layout.addWidget(self.edit)
            row = QHBoxLayout()
            row.addStretch(1)
            self.cancel_button = QPushButton("Cancel", box)
            self.ok_button = QPushButton("OK", box)
            self.cancel_button.clicked.connect(lambda: self.finish(False))
            self.ok_button.clicked.connect(lambda: self.finish(True))
            row.addWidget(self.cancel_button)
            row.addWidget(self.ok_button)
            layout.addLayout(row)
            self.hide()

        def ask(self, message, cancel=True, prompt=None):
            self.text.setText(message)
            self.cancel_button.setVisible(cancel)
            self.edit.setVisible(prompt is not None)
            self.edit.setText(prompt or "")
            self.result = False
            self.setGeometry(self.host.rect())
            width = min(int(560 * scale), self.width() - int(40 * scale))
            self.box.setFixedWidth(width)
            self.box.adjustSize()
            self.box.move((self.width() - width) // 2, (self.height() - self.box.height()) // 3)
            self.show()
            self.raise_()
            (self.edit if prompt is not None else self.ok_button).setFocus()
            self.loop = QEventLoop()
            self.loop.exec()
            self.loop = None
            self.hide()
            self.host.view.setFocus()
            return self.result

        def finish(self, result):
            self.result = bool(result)
            if self.loop is not None:
                self.loop.exit(0)

        def is_open(self):
            return self.loop is not None

        def handle_key(self, name):
            if name == "Key_Escape":
                self.finish(False)
                return True
            if name in ("Key_Return", "Key_Enter"):
                focused = QApplication.focusWidget()
                self.finish(focused is not self.cancel_button)
                return True
            if name in ("Key_Left", "Key_Right", "Key_Tab") and self.cancel_button.isVisible():
                target = self.ok_button if QApplication.focusWidget() is self.cancel_button else self.cancel_button
                target.setFocus()
                return True
            return False

    class _Page(QWebEnginePage):
        def __init__(self, profile, host):
            super().__init__(profile, host)
            self.host = host

        def acceptNavigationRequest(self, url, nav_type, is_main_frame):
            if not is_main_frame or is_local(url):
                return True
            self.host.external_link(url)
            return False

        def createWindow(self, _type):
            # target=_blank: open in place (external hosts are then refused
            # by acceptNavigationRequest like any other link).
            return self

        def javaScriptAlert(self, origin, message):
            self.host.dialog.ask(message, cancel=False)

        def javaScriptConfirm(self, origin, message):
            return self.host.dialog.ask(message, cancel=True)

        def javaScriptPrompt(self, origin, message, default, *rest):
            ok = self.host.dialog.ask(message, cancel=True, prompt=default or "")
            return (ok, self.host.dialog.edit.text()) if ok else (False, "")

    class PortalWindow(QWidget):
        def __init__(self):
            super().__init__()
            self.setWindowTitle("FieldStation42 Web Portal")
            self.offscreen = offscreen
            if not offscreen:
                self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
            self.setGeometry(geometry)
            self.setAttribute(Qt.WA_StyledBackground, True)
            self.setObjectName("portal")
            self.setStyleSheet(_stylesheet(scale))
            self._closing = False
            self._grab = None           # widget holding the injected mouse
            self._buttons = Qt.NoButton
            self._last_pos = QPoint(0, 0)

            layout = QVBoxLayout(self)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(0)

            bar = QWidget(self)
            bar.setObjectName("portalBar")
            bar.setFixedHeight(int(44 * scale))
            row = QHBoxLayout(bar)
            row.setContentsMargins(int(8 * scale), int(5 * scale), int(8 * scale), int(5 * scale))
            row.setSpacing(int(6 * scale))
            self.close_button = self._button(bar, "◀  Back to TV", self.close_portal, "close")
            row.addWidget(self.close_button)
            row.addSpacing(int(10 * scale))
            for text, slot, name in (
                ("←", lambda: self.view.back(), "back"),
                ("→", lambda: self.view.forward(), "forward"),
                ("↻", lambda: self.view.reload(), "reload"),
                ("Home", lambda: self.view.setUrl(QUrl(url)), "home"),
                ("A−", lambda: self.zoom(-0.1), "zoom_out"),
                ("A+", lambda: self.zoom(+0.1), "zoom_in"),
            ):
                row.addWidget(self._button(bar, text, slot, name))
            self.title = QLabel("FieldStation42", bar)
            self.title.setObjectName("portalTitle")
            self.title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            row.addSpacing(int(10 * scale))
            row.addWidget(self.title, 1)
            if not offscreen:
                row.addWidget(self._button(bar, "Open in browser", self.open_in_browser, "browser"))
            layout.addWidget(bar)

            profile = QWebEngineProfile("fs42-portal", self)
            storage = paths.cache() / "portal"
            try:
                storage.mkdir(parents=True, exist_ok=True)
                profile.setPersistentStoragePath(str(storage))
                profile.setCachePath(str(storage / "cache"))
            except Exception:
                pass
            key = _api_key()
            if key:
                self._interceptor = _KeyInterceptor(key, self)
                profile.setUrlRequestInterceptor(self._interceptor)
            self.profile = profile
            self.view = QWebEngineView(self)
            self.page = _Page(profile, self)
            self.view.setPage(self.page)
            self.view.titleChanged.connect(self._set_title)
            self.view.loadFinished.connect(self._loaded)
            layout.addWidget(self.view, 1)
            if offscreen:
                # Off screen there is no device pixel ratio to lean on; size
                # text for the surface (a docked Deck may be 1080p or 4K).
                self.view.setZoomFactor(max(1.0, min(2.5, geometry.height() / 900.0)))
            self.dialog = _Dialog(self)
            self.view.setUrl(QUrl(url))
            self.view.setFocus()
            if not offscreen:
                # Escape returns to the TV.  A shortcut rather than an
                # application event filter: a Python filter sees every
                # Chromium event, and crashes PySide on some of them.
                self._escape = QShortcut(QKeySequence(Qt.Key_Escape), self)
                self._escape.setContext(Qt.WindowShortcut)
                self._escape.activated.connect(self._escape_pressed)

        # --------------------------------------------------------- helpers

        def _button(self, parent, text, slot, name):
            button = QPushButton(text, parent)
            button.setObjectName(f"portal_{name}")
            button.setFocusPolicy(Qt.NoFocus)
            button.clicked.connect(slot)
            return button

        def _set_title(self, text):
            self.title.setText(text or "FieldStation42")
            publish_page(text)

        def _loaded(self, ok):
            if not ok:
                self.say("The web console is not answering - is FieldStation42 still starting?")

        def say(self, text):
            self.title.setText(text)

        def zoom(self, step):
            factor = max(0.5, min(3.0, round(self.view.zoomFactor() + step, 2)))
            self.view.setZoomFactor(factor)

        def external_link(self, url):
            if self.offscreen:
                self.say("Links to other sites open on another device")
            else:
                QDesktopServices.openUrl(url)

        def open_in_browser(self):
            QDesktopServices.openUrl(self.view.url())
            self.close_portal()

        def close_portal(self):
            if self._closing:
                return
            self._closing = True
            if self.dialog.is_open():
                self.dialog.finish(False)
            QTimer.singleShot(0, self._release)
            QTimer.singleShot(0, on_close)

        def _release(self):
            # The page must go before its profile, or Chromium complains (and
            # may crash) as the process exits.
            try:
                import shiboken6

                if shiboken6.isValid(self.page):
                    shiboken6.delete(self.page)
            except Exception as e:
                _l.debug("Could not release the portal page: %s", e)

        def _escape_pressed(self):
            if self.dialog.is_open():
                self.dialog.finish(False)
            else:
                self.close_portal()

        def keyPressEvent(self, event):
            # Keys the page did not use bubble up to here.
            if event.key() == Qt.Key_Escape:
                self._escape_pressed()
                event.accept()
                return
            super().keyPressEvent(event)

        # ---------------------------------------------- gamepad and remote

        def handle_action(self, action):
            """A menu action (gamepad, phone remote, keys that landed on mpv)."""
            from fs42.menu.input import Action, digit_value

            if self.dialog.is_open():
                name = {
                    Action.BACK.value: "Key_Escape", Action.MENU.value: "Key_Escape",
                    Action.SELECT.value: "Key_Return", Action.LEFT.value: "Key_Left",
                    Action.RIGHT.value: "Key_Right",
                }.get(action)
                if name:
                    self.dialog.handle_key(name)
                return
            if action in (Action.BACK.value, Action.MENU.value):
                self.close_portal()
            elif action in (Action.UP.value, Action.DOWN.value, Action.PAGE_UP.value, Action.PAGE_DOWN.value):
                step = {Action.UP.value: -1, Action.DOWN.value: 1,
                        Action.PAGE_UP.value: -6, Action.PAGE_DOWN.value: 6}[action]
                self.page.runJavaScript(_JS_STEP % step)
            elif action == Action.RIGHT.value:
                self.key("Key_Tab", "\t")
            elif action == Action.LEFT.value:
                self.key("Key_Backtab", "", Qt.ShiftModifier)
            elif action == Action.SELECT.value:
                self.page.runJavaScript(_JS_ACTIVATE)
            elif action == Action.DELETE.value:
                self.key("Key_Backspace")
            elif digit_value(action) is not None:
                self.text(str(digit_value(action)))

        # ------------------------------------------- input from mpv (Lua)

        def inject(self, raw):
            """Replay one input event forwarded from mpv's window."""
            kind = raw.get("t")
            if kind == "key":
                name = raw.get("k", "")
                if name == "TEXT":
                    self.text(raw.get("text", ""))
                    return
                mods = Qt.NoModifier
                for mod in str(raw.get("mods", "")).split(","):
                    mods |= {"shift": Qt.ShiftModifier, "ctrl": Qt.ControlModifier,
                             "alt": Qt.AltModifier}.get(mod, Qt.NoModifier)
                if name == "ESC" and not self.dialog.is_open():
                    self.close_portal()
                    return
                if len(name) == 1 and mods & Qt.ControlModifier:
                    # Ctrl+A / C / V / X / Z: shortcuts, not text.
                    self.key("Key_" + name.upper(), "", mods)
                    return
                qt_name, text = _MPV_KEYS.get(name, (None, ""))
                if qt_name == "Key_Tab" and mods & Qt.ShiftModifier:
                    qt_name, text = "Key_Backtab", ""
                if qt_name:
                    self.key(qt_name, text, mods)
                return
            pos = QPoint(int(raw.get("x", self._last_pos.x())), int(raw.get("y", self._last_pos.y())))
            self._last_pos = pos
            if kind in ("down", "up"):
                button = {"left": Qt.LeftButton, "right": Qt.RightButton,
                          "middle": Qt.MiddleButton}.get(raw.get("b"), Qt.LeftButton)
                self.mouse(kind, pos, button)
            elif kind == "move":
                self.mouse("move", pos, Qt.NoButton)
            elif kind == "wheel":
                self.wheel(pos, float(raw.get("dx", 0)), float(raw.get("dy", 0)))

        def _target(self, pos):
            """(widget, local position) that should receive a mouse event."""
            popup = self._popup_at(pos)
            if popup is not None:
                local = pos - popup.geometry().topLeft()
                return popup.childAt(local) or popup, local
            child = self.childAt(pos)
            if child is None:
                return self, pos
            if child is self.view or self.view.isAncestorOf(child):
                proxy = self.view.focusProxy() or self.view
                return proxy, proxy.mapFrom(self, pos)
            return child, child.mapFrom(self, pos)

        def _popups(self):
            return [w for w in QApplication.topLevelWidgets()
                    if w is not self and w.isVisible() and w.windowType() in (Qt.Popup, Qt.ToolTip)]

        def _popup_at(self, pos):
            for popup in reversed(self._popups()):
                if popup.geometry().contains(pos):
                    return popup
            return None

        def mouse(self, kind, pos, button):
            if kind == "down":
                popups = self._popups()
                if popups and self._popup_at(pos) is None:
                    # A click outside a dropdown closes it, as it would on screen.
                    for popup in popups:
                        popup.close()
                target, local = self._target(pos)
                self._grab = target
                self._buttons |= button
                if target is (self.view.focusProxy() or self.view):
                    self.view.setFocus()
                event_type = QEvent.MouseButtonPress
            elif kind == "up":
                target, local = self._target(pos)
                if self._grab is not None:
                    target = self._grab
                    local = self._local_for(target, pos)
                self._buttons &= ~button
                if not self._buttons:
                    self._grab = None
                event_type = QEvent.MouseButtonRelease
            else:
                if self._grab is not None:
                    target, local = self._grab, self._local_for(self._grab, pos)
                else:
                    target, local = self._target(pos)
                event_type = QEvent.MouseMove
            global_pos = QPointF(pos)
            event = QMouseEvent(event_type, QPointF(local), global_pos, button, self._buttons, Qt.NoModifier)
            QApplication.sendEvent(target, event)

        def _local_for(self, widget, pos):
            if widget.isWindow():
                return pos - widget.geometry().topLeft()
            return widget.mapFrom(self, pos)

        def wheel(self, pos, dx, dy):
            target, local = self._target(pos)
            from PySide6.QtCore import QPoint as _P

            # mpv reports one notch per event; Qt counts 120 per notch, and
            # "wheel up" is a positive angle.
            angle = _P(int(-dx * 120), int(-dy * 120))
            event = QWheelEvent(QPointF(local), QPointF(pos), _P(0, 0), angle, Qt.NoButton,
                                Qt.NoModifier, Qt.NoScrollPhase, False)
            QApplication.sendEvent(target, event)

        def _key_target(self):
            if self.dialog.is_open():
                return QApplication.focusWidget() or self.dialog
            return self.view.focusProxy() or self.view

        def key(self, qt_name, text="", mods=None):
            if mods is None:
                mods = Qt.NoModifier
            if self.dialog.is_open() and self.dialog.handle_key(qt_name):
                return
            code = getattr(Qt, qt_name)
            target = self._key_target()
            for event_type in (QEvent.KeyPress, QEvent.KeyRelease):
                QApplication.sendEvent(target, QKeyEvent(event_type, code, mods, text))

        def text(self, text):
            target = self._key_target()
            for ch in text:
                code = ord(ch.upper()) if ch.isascii() and ch.isalnum() else 0
                for event_type in (QEvent.KeyPress, QEvent.KeyRelease):
                    QApplication.sendEvent(target, QKeyEvent(event_type, code, Qt.NoModifier, ch))

        # ----------------------------------------------------- off screen

        def render_frame(self, image):
            """Paint the window and any open dropdown into ``image``."""
            from PySide6.QtGui import QRegion

            self.render(image, QPoint(0, 0), QRegion(), QWidget.RenderFlag.DrawChildren)
            popups = self._popups()
            if popups:
                painter = QPainter(image)
                for popup in popups:
                    popup.render(painter, popup.geometry().topLeft(), QRegion(), QWidget.RenderFlag.DrawChildren)
                painter.end()

        def paintEvent(self, event):
            painter = QPainter(self)
            painter.fillRect(self.rect(), QColor(13, 17, 23))
            painter.end()

    window = PortalWindow()
    publish_page(None)
    return window


def publish_page(title):
    """Mirror the portal onto the bus for the phone remote's menu view."""
    try:
        ipc.set_state(ipc.KEY_MENU_PAGE, {
            "page": "PortalPage",
            "title": "Web portal",
            "subtitle": title or "",
            "cursor": 0,
            "message": "Back returns to the TV. Up/Down scroll, Left/Right move between fields, Select clicks.",
            "rows": [],
        })
    except Exception:
        pass


# Scroll the page, or step a focused <select> without opening its dropdown.
_JS_STEP = """(function(d){
  var e = document.activeElement;
  if (e && e.tagName === 'SELECT' && Math.abs(d) === 1) {
    var i = e.selectedIndex + d;
    if (i >= 0 && i < e.options.length) {
      e.selectedIndex = i;
      e.dispatchEvent(new Event('input', {bubbles: true}));
      e.dispatchEvent(new Event('change', {bubbles: true}));
    }
    return;
  }
  window.scrollBy({top: d * 120, behavior: 'smooth'});
})(%d);"""

# Gamepad A / remote OK: click whatever has keyboard focus.
_JS_ACTIVATE = """(function(){
  var e = document.activeElement;
  if (!e || e === document.body) return;
  if (e.tagName === 'INPUT' && /^(text|number|search|email|url|password)$/.test(e.type)) {
    if (e.form && e.form.requestSubmit) { e.form.requestSubmit(); }
    return;
  }
  e.click();
})();"""


def _stylesheet(scale):
    px = lambda n: f"{max(1, int(round(n * scale)))}px"  # noqa: E731
    return f"""
        #portal {{ background: #0d1117; }}
        #portalBar {{ background: #161b22; border-bottom: 1px solid #30363d; }}
        #portalBar QPushButton {{
            background: #21262d; color: #c9d1d9; border: 1px solid #30363d;
            border-radius: {px(6)}; padding: {px(4)} {px(12)}; font-size: {px(15)};
            min-height: {px(28)};
        }}
        #portalBar QPushButton:pressed {{ background: #30363d; }}
        #portal_close {{ color: #ffffff; background: #1f6feb; border-color: #1f6feb; }}
        #portalTitle {{ color: #8b949e; font-size: {px(14)}; }}
        #portalDialog {{ background: rgba(0, 0, 0, 150); }}
        #portalDialogBox {{
            background: #161b22; border: 1px solid #30363d; border-radius: {px(8)};
        }}
        #portalDialogBox QLabel {{ color: #e6edf3; font-size: {px(16)}; }}
        #portalDialogBox QLineEdit {{
            background: #0d1117; color: #e6edf3; border: 1px solid #30363d;
            padding: {px(6)}; font-size: {px(15)};
        }}
        #portalDialogBox QPushButton {{
            background: #21262d; color: #c9d1d9; border: 1px solid #30363d;
            border-radius: {px(6)}; padding: {px(6)} {px(18)}; font-size: {px(15)};
        }}
        #portalDialogBox QPushButton:focus {{ border-color: #58a6ff; color: #ffffff; }}
    """
