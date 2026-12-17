"""Regressions for the stability and efficiency review (1.1.1)."""

import json
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from fs42 import ipc, mpv_setup, paths, platform_compat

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


# ------------------------------------------------------------ channel stepping

def _stations(*hidden):
    return [{"network_name": f"s{i}", "hidden": h} for i, h in enumerate(hidden)]


def test_channel_up_and_down_skip_hidden_stations():
    import field_player

    stations = _stations(False, True, False, True)
    assert field_player.next_visible_channel(stations, 0, +1) == 2
    assert field_player.next_visible_channel(stations, 2, +1) == 0
    assert field_player.next_visible_channel(stations, 0, -1) == 2
    assert field_player.next_visible_channel(stations, 2, -1) == 0


def test_channel_change_ends_when_every_station_is_hidden():
    # Upstream looped forever here; hiding a channel is one menu click.
    import field_player

    stations = _stations(True, True, True)
    assert field_player.next_visible_channel(stations, 1, +1) == 1
    assert field_player.next_visible_channel(stations, 1, -1) == 1
    assert field_player.next_visible_channel([], 3, +1) == 0
    assert field_player.next_visible_channel(_stations(False), 0, +1) == 0


# ---------------------------------------------------------------- mpv options

def test_hwdec_defaults_to_safe_copy_decoding_per_platform():
    assert mpv_setup.hwdec_value({}, "linux") == "vaapi-copy,nvdec-copy"
    assert mpv_setup.hwdec_value({"hwdec": "auto"}, "win32") == "d3d11va-copy,nvdec-copy"
    assert mpv_setup.hwdec_value({"hwdec": True}, "freebsd14") == "auto-copy-safe"
    # Zero-copy only when asked for, and never for the "copy" keyword.
    assert mpv_setup.hwdec_value({}, "linux", zero_copy=True) == "vaapi,nvdec,vaapi-copy,nvdec-copy"
    assert mpv_setup.hwdec_value({"hwdec": "copy"}, "win32", zero_copy=True) == "d3d11va-copy,nvdec-copy"


def test_hwdec_can_be_switched_off_or_set_by_hand():
    for off in (False, "no", "off", "software", ""):
        assert mpv_setup.hwdec_value({"hwdec": off}, "linux") == "no"
    assert mpv_setup.hwdec_value({"hwdec": "auto-safe"}, "linux") == "auto-safe"


def test_mpv_options_pass_through_but_cannot_break_the_player():
    conf = {"mpv_options": {"profile": "fast", "--video-sync": "display-resample", "ipc_socket": "x", "hwdec": "no"}}
    options = mpv_setup.machine_options(conf)
    assert options["profile"] == "fast"
    assert options["video_sync"] == "display-resample"
    assert "ipc_socket" not in options
    assert options["hwdec"] == "no"                    # the user's choice wins
    assert "hwdec" not in mpv_setup.machine_options({}, headless=True)
    assert mpv_setup.user_options({"mpv_options": "nonsense"}) == {}


def test_va_driver_path_only_when_libva_would_miss_the_drivers(tmp_path, monkeypatch):
    monkeypatch.delenv("LIBVA_DRIVERS_PATH", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    default, debian = tmp_path / "usr-lib-dri", tmp_path / "multiarch-dri"
    default.mkdir()
    debian.mkdir()
    candidates = (str(default), str(debian))
    assert mpv_setup.va_driver_path(candidates) is None             # no drivers anywhere
    (debian / "radeonsi_drv_video.so").write_bytes(b"")
    assert mpv_setup.va_driver_path(candidates) == str(debian)
    (default / "iHD_drv_video.so").write_bytes(b"")
    assert mpv_setup.va_driver_path(candidates) is None             # libva's default works
    monkeypatch.setenv("LIBVA_DRIVERS_PATH", "/somewhere")
    assert mpv_setup.va_driver_path(candidates) is None             # the user's setting stands


# ------------------------------------------------------------ mpv crash / quit

def _player(code, closed=False):
    from fs42.station_player import StationPlayer

    calls = []
    process = SimpleNamespace(wait=lambda timeout=None: code, poll=lambda: code)
    fake = SimpleNamespace(
        _l=logging.getLogger("test"),
        _mpv_closed=closed,
        mpv=SimpleNamespace(mpv_process=SimpleNamespace(process=process)),
        on_mpv_crash=lambda: calls.append("restart"),
    )
    fake._mpv_exit_code = lambda: StationPlayer._mpv_exit_code(fake)
    return StationPlayer, fake, calls


def test_mpv_crash_restarts_the_player_instead_of_quitting_the_app(home):
    StationPlayer, fake, calls = _player(code=-11)
    StationPlayer._on_mpv_quit(fake)
    assert calls == ["restart"]
    assert not ipc.shutdown_requested()
    StationPlayer._on_mpv_quit(fake)          # a second notification is ignored
    assert calls == ["restart"] and not ipc.shutdown_requested()


def test_closing_the_mpv_window_still_shuts_the_app_down(home):
    StationPlayer, fake, calls = _player(code=0)
    StationPlayer._on_mpv_quit(fake)
    assert calls == [] and ipc.shutdown_requested()


def test_our_own_mpv_shutdown_is_not_mistaken_for_a_crash(home):
    StationPlayer, fake, calls = _player(code=-15, closed=True)
    StationPlayer._on_mpv_quit(fake)
    assert calls == [] and ipc.shutdown_requested()


# ----------------------------------------------------------- stray processes

def test_kill_stray_only_kills_what_it_was_asked_for():
    pytest.importorskip("psutil")
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert not platform_compat.kill_stray(sleeper.pid, "mpv")       # wrong program
        assert sleeper.poll() is None
        name = Path(sys.executable).name[:4]
        assert platform_compat.kill_stray(sleeper.pid, name)
        sleeper.wait(timeout=5)
        assert not platform_compat.kill_stray(sleeper.pid, name)        # already gone
        assert not platform_compat.kill_stray(None, "mpv")
        assert not platform_compat.kill_stray(os.getpid(), name)        # never ourselves
    finally:
        if sleeper.poll() is None:
            sleeper.kill()


def test_supervisor_cleans_up_the_mpv_a_dead_player_left(home, monkeypatch):
    from fs42.app import supervisor

    killed = []
    monkeypatch.setattr(platform_compat, "kill_stray", lambda pid, name: killed.append((pid, name)) or True)
    ipc.set_state(ipc.KEY_VIDEO_PID, 4321)
    supervisor.Child("api", ["x"]).reap_video()
    assert killed == []                                 # only the player owns an mpv
    supervisor.Child("player", ["x"]).reap_video()
    assert killed == [(4321, "mpv")]


# ------------------------------------------------------------------ state bus

def test_pop_is_still_claimed_exactly_once_and_in_order(home):
    ipc.init_db()
    assert ipc.pop(ipc.TOPIC_PLAYER_CMD, "a") is None
    for n in range(3):
        ipc.push(ipc.TOPIC_PLAYER_CMD, {"n": n})
    ipc.push(ipc.TOPIC_MENU_INPUT, {"action": "up"})
    assert [ipc.pop(ipc.TOPIC_PLAYER_CMD, "a")["n"] for _ in range(3)] == [0, 1, 2]
    assert ipc.pop(ipc.TOPIC_PLAYER_CMD, "a") is None
    assert ipc.pop(ipc.TOPIC_MENU_INPUT, "b") == {"action": "up"}


# ---------------------------------------------------------------- menu frames

def test_frames_go_to_memory_where_there_is_some_and_are_cleaned_up(home):
    folder = paths.frame_dir()
    if os.name != "nt" and os.access("/dev/shm", os.W_OK):
        assert str(folder).startswith("/dev/shm/")
        assert (folder.stat().st_mode & 0o077) == 0      # private to this user
    stale = folder / "menu-frame-99999-0.bgra"
    stale.write_bytes(b"\0" * 16)
    keep = folder / "not-ours.txt"
    keep.write_text("x")
    try:
        paths.clear_frames()
        assert not stale.exists() and keep.exists()
    finally:
        keep.unlink()


def test_menu_tiles_are_built_without_numpy():
    pytest.importorskip("PySide6.QtWidgets")
    code = (
        "import sys, os; os.environ['QT_QPA_PLATFORM']='offscreen'; sys.path.insert(0, %r)\n"
        "from PySide6.QtWidgets import QApplication, QWidget\n"
        "app = QApplication([])\n"
        "from fs42.menu.effects import EffectsOverlay, NOISE_TILE\n"
        "host = QWidget()\n"
        "o = EffectsOverlay(host)\n"
        "for pattern, size in (('horizontal', (8, 6)), ('vertical', (6, 8)), ('grid', (6, 6))):\n"
        "    o.apply({'scanline_opacity': 0.5, 'scanline_pattern': pattern, 'scanline_size': 6,\n"
        "             'scanline_thickness': 2, 'noise_opacity': 0.2, 'noise_grain': 2})\n"
        "    t = o._line_tile()\n"
        "    assert (t.width(), t.height()) == size, (pattern, t.size())\n"
        "    img = t.toImage()\n"
        "    alphas = {img.pixelColor(x, y).alpha() for x in range(t.width()) for y in range(t.height())}\n"
        "    assert 0 in alphas and max(alphas) > 60, alphas\n"
        "tiles = o._noise_tile()\n"
        "assert len(tiles) == 4 and tiles[0].width() == NOISE_TILE\n"
        "assert 'numpy' not in sys.modules\n"
        "print('ok')\n"
    ) % str(ROOT)
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert done.stdout.strip().endswith("ok"), done.stdout + done.stderr


# ------------------------------------------------------------------ packaging

def test_nothing_ships_that_nothing_uses():
    spec = (ROOT / "packaging" / "fieldstation42.spec").read_text()
    assert 'entry.stem == "ffmpeg"' in spec              # only ffprobe is bundled
    assert '"numpy"' in spec.split("excludes = [")[1].split("]")[0]
    lock = (ROOT / "install" / "requirements.txt").read_text().lower()
    for gone in ("moviepy", "numpy", "imageio"):
        assert f"\n{gone}" not in lock
    for path in ("fs42/pi", "fs42/remote", "fs42/pico", "fs42/diagchannel", "fs42/command_input.py",
                 "fs42/osd/logo_display.py", "fs42/osd/rating_display.py"):
        assert not (ROOT / path).exists(), path


def test_new_settings_are_in_the_config_schema():
    schema = json.loads((ROOT / "fs42" / "main_config_schema.json").read_text())
    assert schema["properties"]["hwdec"]["default"] == "auto"
    assert schema["properties"]["mpv_options"]["type"] == "object"
