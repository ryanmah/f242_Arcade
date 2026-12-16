"""The web portal shown inside the TV window (fs42.menu.portal)."""

import json
import logging
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from fs42 import ipc, paths

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def home(monkeypatch):
    from fs42.station_manager import StationManager

    with tempfile.TemporaryDirectory() as scratch:
        monkeypatch.setenv("FS42_HOME", scratch)
        paths.reset_cached_roots()
        StationManager._StationManager__we_are_all_one.clear()
        ipc.set_db_path(os.path.join(scratch, "state.db"))
        paths.first_run_seed()
        yield Path(scratch)
        ipc.close()
        ipc.set_db_path(None)
        paths.reset_cached_roots()
        StationManager._StationManager__we_are_all_one.clear()


def _player():
    from fs42.station_player import StationPlayer

    commands = []
    fake = SimpleNamespace(_l=logging.getLogger("test"), _portal_input=False,
                           mpv=SimpleNamespace(command=lambda *a: commands.append(a)))
    return StationPlayer, fake, commands


def test_mode_defaults_to_the_tv_window_and_honours_browser(home):
    from fs42.menu import portal

    assert portal.mode() == "app"
    config = home / "confs" / "main_config.json"
    config.write_text(json.dumps({"web_portal": "browser"}))
    assert portal.mode() == "browser"


def test_only_our_own_server_is_local():
    pytest.importorskip("PySide6.QtCore")
    from PySide6.QtCore import QUrl

    from fs42.menu import portal

    assert portal.is_local(QUrl("http://127.0.0.1:4242/static/stations.html"))
    assert portal.is_local(QUrl("http://localhost:4242/"))
    assert portal.is_local(QUrl("about:blank"))
    assert not portal.is_local(QUrl("https://github.com/shane-mason/FieldStation42"))


def test_mpv_input_is_forwarded_to_the_menu_bus(home):
    StationPlayer, fake, _ = _player()
    event = {"t": "down", "b": "left", "x": 10, "y": 20}
    StationPlayer._on_client_message(fake, {"args": ["fs42-portal-input", json.dumps(event)]})
    StationPlayer._on_client_message(fake, {"args": ["something-else", "{}"]})
    StationPlayer._on_client_message(fake, {"args": ["fs42-portal-input", "not json"]})
    assert ipc.pop(ipc.TOPIC_MENU_INPUT, "menu") == {"raw": event}
    assert ipc.pop(ipc.TOPIC_MENU_INPUT, "menu") is None


def test_portal_input_script_is_switched_once_per_change():
    StationPlayer, fake, commands = _player()
    StationPlayer._set_portal_input(fake, True)
    StationPlayer._set_portal_input(fake, True)
    StationPlayer._set_portal_input(fake, False)
    assert commands == [("script-message", "fs42-portal", "on"), ("script-message", "fs42-portal", "off")]


def test_lua_script_ships_and_handles_every_named_key():
    from fs42.menu import portal

    script = (ROOT / "fs42" / "menu" / "portal_input.lua").read_text()
    for name in portal._MPV_KEYS:
        assert f'"{name}"' in script
    spec = (ROOT / "packaging" / "fieldstation42.spec").read_text()
    assert "portal_input.lua" in spec


_DRIVER = textwrap.dedent(r"""
    import http.server, os, sys, threading, json
    sys.path.insert(0, sys.argv[1])
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from fs42.menu import portal
    portal.prepare_environment(offscreen=True)
    from PySide6.QtCore import QRect, QTimer
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QApplication

    PAGE = b'''<!doctype html><html><body style="margin:0">
      <input id="name" style="position:absolute;left:20px;top:20px;width:200px;height:30px">
      <select id="pick" style="position:absolute;left:20px;top:80px;width:200px;height:30px">
        <option value="a">a</option><option value="b">b</option><option value="c">c</option></select>
      <button id="ask" style="position:absolute;left:20px;top:140px;width:100px;height:30px"
        onclick="document.title = confirm('Sure?') ? 'yes' : 'no'">Ask</button>
      <a id="out" href="https://example.com/" style="position:absolute;left:20px;top:200px">out</a>
    </body></html>'''

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers()
            self.wfile.write(PAGE)
        def log_message(self, *a): pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d/" % server.server_address[1]

    app = QApplication([])
    results = {}
    closed = []
    w = portal.build(QRect(0, 0, 800, 600), url, True, lambda: (closed.append(1), app.quit()))
    w.show()
    bar = w.view.y()

    def click(x, y):
        for kind in ("down", "up"):
            w.inject({"t": kind, "b": "left", "x": x, "y": y + bar})

    def js(name, code):
        w.page.runJavaScript(code, 0, lambda r: results.__setitem__(name, r))

    steps = [
        lambda: click(100, 35),
        lambda: (w.inject({"t": "key", "k": "TEXT", "text": "Deck"}), w.inject({"t": "key", "k": "BS"}),
                 w.inject({"t": "key", "k": "TEXT", "text": "!"})),
        lambda: js("name", "document.getElementById('name').value"),
        lambda: click(100, 95),
        lambda: results.__setitem__("popup", bool(w._popups())),
        lambda: click(100, 95 + 28 + 2 * 18),
        lambda: js("pick", "document.getElementById('pick').value"),
        lambda: click(60, 155),
        lambda: results.__setitem__("dialog", w.dialog.is_open()),
        lambda: w.handle_action("select"),
        lambda: js("title", "document.title"),
        lambda: click(30, 205),
        lambda: js("url", "location.href"),
        lambda: results.__setitem__("frame", _frame()),
        lambda: w.handle_action("back"),
    ]

    def _frame():
        image = QImage(800, 600, QImage.Format_ARGB32_Premultiplied)
        image.fill(0)
        w.render_frame(image)
        return image.pixelColor(5, 5).name()

    started = []

    def start(ok):
        if ok and not started:
            started.append(1)
            for i, step in enumerate(steps):
                QTimer.singleShot(600 * (i + 1), step)

    w.view.loadFinished.connect(start)
    QTimer.singleShot(60000, app.quit)
    app.exec()
    results["closed"] = bool(closed)
    print("RESULT " + json.dumps(results), flush=True)
""")


def test_portal_off_screen_takes_clicks_typing_dropdowns_and_dialogs(home):
    pytest.importorskip("PySide6.QtWebEngineWidgets")
    with tempfile.TemporaryDirectory() as scratch:
        driver = Path(scratch) / "driver.py"
        driver.write_text(_DRIVER)
        env = dict(os.environ, FS42_HOME=str(home))
        done = subprocess.run([sys.executable, str(driver), str(ROOT)], env=env,
                              capture_output=True, text=True, timeout=120)
    lines = [line for line in done.stdout.splitlines() if line.startswith("RESULT ")]
    assert lines, done.stdout[-2000:] + done.stderr[-2000:]
    result = json.loads(lines[-1][len("RESULT "):])
    assert result["name"] == "Dec!"
    assert result["popup"] is True
    assert result["pick"] == "c"
    assert result["dialog"] is True
    assert result["title"] == "yes"
    assert result["url"].startswith("http://127.0.0.1:")      # external link refused
    assert result["frame"] != "#000000"                      # something was drawn
    assert result["closed"] is True
