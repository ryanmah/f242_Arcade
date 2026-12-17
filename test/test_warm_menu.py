"""The menu process kept running hidden so the menu opens at once (1.2)."""

import logging
import os
import tempfile

import pytest

from fs42 import ipc, paths
from fs42.player import menu_host
from fs42.player.menu_host import MenuHostMixin


@pytest.fixture
def home(monkeypatch):
    from fs42.station_manager import StationManager

    with tempfile.TemporaryDirectory() as scratch:
        monkeypatch.setenv("FS42_HOME", scratch)
        paths.reset_cached_roots()
        StationManager._StationManager__we_are_all_one.clear()
        ipc.set_db_path(os.path.join(scratch, "state.db"))
        paths.first_run_seed()
        yield scratch
        ipc.close()
        StationManager._StationManager__we_are_all_one.clear()


class FakeProcess:
    serial = 1000

    def __init__(self, standby=None):
        FakeProcess.serial += 1
        self.pid = FakeProcess.serial
        self.standby = standby
        self.alive = True
        self.terminated = False

    def is_alive(self):
        return self.alive

    def terminate(self):
        self.terminated = True
        self.alive = False

    def join(self, timeout=None):
        pass


class FakePipe:
    def __init__(self):
        self.sent = []
        self.closed = False
        self.broken = False

    def send(self, message):
        if self.broken or self.closed:
            raise BrokenPipeError()
        self.sent.append(message)

    def close(self):
        self.closed = True


class FakeMpv:
    fs = True
    ontop = False
    osd_width = 1280
    osd_height = 800

    def __init__(self):
        self.commands = []

    def command(self, *args):
        self.commands.append(args)


class Player(MenuHostMixin):
    headless = False
    _menu_fullscreen_dropped = False
    _fullscreen = True
    _gamepad = None

    def __init__(self):
        self.mpv = FakeMpv()
        self.menu_process = None
        self._l = logging.getLogger("test")
        self.in_mpv = False

    def _mpv_pid(self):
        return 4242

    def _menu_in_mpv(self):
        return self.in_mpv

    def _focus_video_window(self):
        pass


@pytest.fixture
def rig(home, monkeypatch):
    """A player whose menu processes and pipes are fakes, and a clock."""
    clock = [1000.0]
    started = []
    pipes = []

    def fake_run_menu(standby=None):
        process = FakeProcess(standby)
        started.append(process)
        return process

    def fake_pipe():
        ours, theirs = FakePipe(), FakePipe()
        pipes.append(ours)
        return ours, theirs

    monkeypatch.setattr("fs42.menu.app.run_menu", fake_run_menu)
    monkeypatch.setattr("multiprocessing.Pipe", fake_pipe)
    monkeypatch.setattr(menu_host.time, "monotonic", lambda: clock[0])
    player = Player()

    def tick(seconds=menu_host.MENU_WARM_CHECK + 0.01):
        clock[0] += seconds
        player.poll_menu()

    def warm():
        tick()                                        # schedules the first start
        tick(menu_host.MENU_WARM_FIRST_DELAY + 0.1)   # starts it
        process = started[-1]
        ipc.set_state(ipc.KEY_MENU_WARM, process.pid)   # the menu says it is waiting
        return process

    def answer():
        """What the warm menu does when asked: appear."""
        ipc.set_state(ipc.KEY_MENU_SHOWN, pipes[-1].sent[-1]["serial"])
        tick(0.05)

    return type("Rig", (), dict(player=player, started=started, pipes=pipes, tick=staticmethod(tick),
                                warm=staticmethod(warm), answer=staticmethod(answer), clock=clock))


def test_a_hidden_menu_is_started_a_few_seconds_in(rig):
    rig.player.poll_menu()
    assert rig.started == []                          # not during start-up
    rig.tick(1.5)
    assert rig.started == []
    rig.tick(menu_host.MENU_WARM_FIRST_DELAY)
    assert len(rig.started) == 1
    standby = rig.started[0].standby
    assert standby["offscreen"] is False and standby["player"] == os.getpid()
    assert rig.player._menu_standby is rig.started[0] and not rig.player.menu_is_open()
    rig.tick()
    assert len(rig.started) == 1                      # one is enough


def test_opening_asks_the_hidden_menu_instead_of_starting_one(rig):
    process = rig.warm()
    rig.player.open_menu()
    assert len(rig.started) == 1                      # nothing new was started
    assert rig.player.menu_process is process and rig.player.menu_is_open()
    assert ipc.get_state(ipc.KEY_MENU_OPEN) is True
    assert [set(m) for m in rig.pipes[0].sent] == [{"serial"}]
    rig.answer()
    assert rig.player._menu_show_deadline is None

    # The menu hides itself: the player notices on the bus and keeps the process.
    ipc.set_state(ipc.KEY_MENU_OPEN, False)
    assert not rig.player.menu_is_open()
    rig.tick(0.05)
    assert rig.player.menu_process is None and rig.player._menu_standby is process
    assert not process.terminated

    rig.player.open_menu()                            # and it is asked again next time
    assert len(rig.pipes[0].sent) == 2
    assert rig.pipes[0].sent[1]["serial"] > rig.pipes[0].sent[0]["serial"]


def test_reopening_before_the_loop_has_tidied_up_still_opens(rig):
    rig.warm()
    rig.player.open_menu()
    rig.answer()
    ipc.set_state(ipc.KEY_MENU_OPEN, False)           # hid; no poll in between
    rig.player.open_menu()
    assert rig.player.menu_is_open() and len(rig.pipes[0].sent) == 2


def test_open_close_open_faster_than_the_loop_is_not_dropped(rig):
    """The menu can come up and be closed again before the player's loop has
    even seen its answer; the next open must still go through."""
    rig.warm()
    rig.player.open_menu()
    ipc.set_state(ipc.KEY_MENU_SHOWN, rig.pipes[0].sent[-1]["serial"])    # up...
    ipc.set_state(ipc.KEY_MENU_OPEN, False)                               # ...and closed, unpolled
    rig.player.open_menu()
    assert len(rig.pipes[0].sent) == 2 and rig.player.menu_is_open()
    # While it is still coming up, a second request is not sent.
    rig.player.open_menu()
    assert len(rig.pipes[0].sent) == 2


def test_no_answer_falls_back_to_a_fresh_menu(rig):
    process = rig.warm()
    rig.player.open_menu()
    rig.tick(1.0)
    assert rig.player.menu_process is process         # still waiting for it
    rig.tick(menu_host.MENU_SHOW_TIMEOUT)
    assert process.terminated
    assert len(rig.started) == 2 and rig.started[1].standby is None
    assert rig.player.menu_process is rig.started[1] and rig.player.menu_is_open()


def test_a_dead_or_mismatched_hidden_menu_is_not_asked(rig):
    process = rig.warm()
    process.alive = False
    rig.player.open_menu()
    assert rig.started[-1].standby is None            # started on demand
    rig.started[-1].alive = False                     # that menu closes
    rig.tick(0.05)
    assert rig.player.menu_process is None

    rig.tick(1.1)
    rig.tick()                                        # a new hidden one after it
    hidden = rig.started[-1]
    assert hidden.standby is not None
    rig.player.in_mpv = True                          # it was started for a window
    rig.player.open_menu()
    assert hidden.terminated and rig.started[-1].standby is None
    assert ipc.get_state(ipc.KEY_MENU_SURFACE) == {"width": 1280, "height": 800}


def test_a_menu_that_leaves_after_the_portal_is_not_kept(rig):
    process = rig.warm()
    rig.player.open_menu()
    rig.answer()
    ipc.set_state(ipc.KEY_MENU_WARM, None)            # "I am exiting"
    ipc.set_state(ipc.KEY_MENU_OPEN, False)
    rig.tick(0.05)
    assert rig.player._menu_standby is None and rig.pipes[0].closed
    rig.player.open_menu()                            # straight away: a fresh one, no waiting
    assert rig.started[-1].standby is None and not process.terminated


def test_a_hidden_menu_that_keeps_dying_is_given_up_on(rig):
    rig.tick()
    for _ in range(menu_host.MENU_WARM_GIVE_UP):
        rig.tick(menu_host.MENU_WARM_RETRY + 0.1)
        rig.started[-1].alive = False
        rig.tick()
    count = len(rig.started)
    assert count == menu_host.MENU_WARM_GIVE_UP
    rig.tick(60)
    rig.tick(60)
    assert len(rig.started) == count
    rig.player.open_menu()                            # the menu itself still works
    assert rig.started[-1].standby is None


def test_it_can_be_switched_off(rig, monkeypatch):
    from fs42.station_manager import StationManager

    StationManager().server_conf["menu_warm"] = False
    rig.tick()
    rig.tick(60)
    assert rig.started == []
    rig.player.headless = True
    StationManager().server_conf["menu_warm"] = True
    rig.tick(60)
    assert rig.started == []


def test_shutdown_ends_both_kinds(rig):
    hidden = rig.warm()
    rig.player.stop_menu()
    assert hidden.terminated and rig.player._menu_standby is None and rig.pipes[0].closed
    rig.player.open_menu()
    shown = rig.player.menu_process
    rig.player.stop_menu()
    assert shown.terminated and rig.player.menu_process is None


# ----------------------------------------------------------- the menu's side

@pytest.fixture
def qt_app():
    pytest.importorskip("PySide6")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


class QuitRecorder:
    def __init__(self):
        self.quits = 0

    def quit(self):
        self.quits += 1


def test_warm_host_shows_hides_and_shows_again(home, qt_app, monkeypatch):
    import multiprocessing

    from fs42.menu import app as menu_app

    ours, theirs = multiprocessing.Pipe()
    recorder = QuitRecorder()
    host = menu_app._Host(recorder, {"offscreen": True, "player": os.getpid(), "requests": theirs})
    try:
        assert host.window is None
        assert ipc.get_state(ipc.KEY_MENU_WARM) == os.getpid()

        ipc.set_state(ipc.KEY_MENU_OPEN, True)
        host._on_request({"serial": 7})
        first = host.window
        assert first is not None and first.isVisible()
        assert ipc.get_state(ipc.KEY_MENU_SHOWN) == 7
        assert ipc.get_state(ipc.KEY_MENU_PAGE)["page"] == "HomePage"
        host._on_request({"serial": 8})               # already up: ignored
        assert host.window is first and ipc.get_state(ipc.KEY_MENU_SHOWN) == 7

        first.close_menu()                            # what Exit menu / Escape do
        assert host.window is None and recorder.quits == 0
        assert not first.isVisible() and not first.bus_timer.isActive()
        assert ipc.get_state(ipc.KEY_MENU_OPEN) is False
        assert ipc.get_state(ipc.KEY_MENU_PAGE) is None
        assert ipc.get_state(ipc.KEY_MENU_WARM) == os.getpid()

        ipc.set_state(ipc.KEY_MENU_OPEN, True)
        host._on_request({"serial": 9})
        assert host.window is not None and host.window is not first
        assert ipc.get_state(ipc.KEY_MENU_SHOWN) == 9

        # A delayed close left over from the first visit does nothing now.
        current = host.window
        first.close_menu()
        assert host.window is current and current.isVisible()

        # After the web portal the process leaves rather than hides.
        host.window.portal = object()
        host.window.close_menu()
        assert recorder.quits == 1 and ipc.get_state(ipc.KEY_MENU_WARM) is None
        host.window.portal = None
        host.close()
        assert ipc.get_state(ipc.KEY_MENU_OPEN) is False
    finally:
        if host.timer is not None:
            host.timer.stop()
        ours.close()


def test_warm_host_wakes_on_the_pipe_and_leaves_with_the_player(home, qt_app, monkeypatch):
    import multiprocessing
    import time

    from fs42 import platform_compat
    from fs42.menu import app as menu_app

    ours, theirs = multiprocessing.Pipe()
    recorder = QuitRecorder()
    host = menu_app._Host(recorder, {"offscreen": True, "player": os.getpid(), "requests": theirs})
    try:
        ours.send({"serial": 3})
        deadline = time.time() + 5
        while host.window is None and time.time() < deadline:
            qt_app.processEvents()
            time.sleep(0.01)
        assert host.window is not None and ipc.get_state(ipc.KEY_MENU_SHOWN) == 3
        host.window.close_menu()

        host._watch_player()
        assert recorder.quits == 0
        monkeypatch.setattr(platform_compat, "pid_alive", lambda pid: False)
        host._watch_player()
        assert recorder.quits == 1 and ipc.get_state(ipc.KEY_MENU_WARM) is None
    finally:
        host.timer.stop()
        ours.close()


def test_a_menu_started_for_one_visit_still_quits_on_close(home, qt_app, monkeypatch):
    from PySide6.QtWidgets import QApplication

    from fs42.menu import app as menu_app

    quits = []
    monkeypatch.setattr(QApplication, "quit", staticmethod(lambda: quits.append(1)))
    host = menu_app._Host(qt_app)
    window = host.show()
    assert window.on_close is None and host.timer is None
    window.close_menu()
    assert quits == [1]
    host.close()
    assert ipc.get_state(ipc.KEY_MENU_OPEN) is False
    window.close()
