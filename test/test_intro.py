import logging
from types import SimpleNamespace

from fs42 import paths
from fs42.station_player import StationPlayer


def _player(setting, monkeypatch):
    from fs42.station_manager import StationManager

    conf = dict(StationManager().server_conf)
    if setting is None:
        conf.pop("intro_video", None)
    else:
        conf["intro_video"] = setting
    monkeypatch.setattr(StationManager(), "server_conf", conf)
    return SimpleNamespace(_l=logging.getLogger("t"))


def test_bundled_intro_plays_by_default(monkeypatch):
    fake = _player(None, monkeypatch)
    assert StationPlayer.intro_path(fake) == str(paths.resources("docs", "intro.mp4"))
    assert paths.resources("docs", "intro.mp4").exists()


def test_intro_can_be_turned_off(monkeypatch):
    fake = _player(False, monkeypatch)
    assert StationPlayer.intro_path(fake) is None


def test_intro_can_be_replaced(monkeypatch, tmp_path):
    mine = tmp_path / "mine.mp4"
    mine.write_bytes(b"x")
    fake = _player(str(mine), monkeypatch)
    assert StationPlayer.intro_path(fake) == str(mine)
    fake = _player(str(tmp_path / "missing.mp4"), monkeypatch)
    assert StationPlayer.intro_path(fake).endswith("intro.mp4")
