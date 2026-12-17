"""Upstream's content-rating badge and stream artwork, on this fork's
mpv-drawn on-screen display (1.2)."""

import json
import os
import tempfile
from pathlib import Path

import pytest

from fs42 import ipc, paths, stream_agent
from fs42.osd import config as osd_config
from fs42.osd.backends import mpv_osd
from fs42.osd.config import HAlignment, VAlignment

Image = pytest.importorskip("PIL.Image")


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
        StationManager._StationManager__we_are_all_one.clear()


class FakeMpv:
    osd_width = 1280
    osd_height = 800
    width = 640           # the video's own size must not matter
    height = 480

    def __init__(self):
        self.calls = []

    def command(self, *args):
        self.calls.append(args)

    def last(self, name):
        return next((c for c in reversed(self.calls) if c[0] == name), None)

    def count(self, name):
        return sum(1 for c in self.calls if c[0] == name)


def picture(path, size=(40, 20), colour=(255, 0, 0, 255)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGBA", size, colour).save(path)
    return path


FEATURE = {"status": "playing", "network_name": "Retro", "channel_number": 9, "title": "Ep 1",
           "content_type": "feature", "content_rating": "TV-PG"}


# ------------------------------------------------------------------ config

def test_osd_json_accepts_upstreams_two_new_entries(home):
    conf = home / "osd.json"
    conf.write_text(json.dumps([
        {"type": "StatusDisplay"},
        {"type": "RatingDisplay", "display_time": 5, "halign": "LEFT"},
        {"type": "StreamArtworkDisplay", "width": 0.3},
        {"type": "RatingDisplay", "width": "wide"},          # invalid: skipped, not fatal
    ]))
    entries = osd_config.load_configs(conf)
    kinds = [kind for kind, _ in entries]
    assert kinds == ["status", "rating", "streamart", "volume"]
    rating = entries[1][1]
    assert rating.display_time == 5 and rating.halign == HAlignment.LEFT and rating.directory == "runtime/ratings"
    assert entries[2][1].width == 0.3 and entries[2][1].valign == VAlignment.CENTER


# ------------------------------------------------------------------ pixels

def test_bitmaps_are_premultiplied_bgra():
    image = Image.new("RGBA", (2, 1))
    image.putpixel((0, 0), (200, 100, 50, 128))
    image.putpixel((1, 0), (10, 20, 30, 255))
    assert list(mpv_osd._bgra(image)) == [25, 50, 100, 128, 30, 20, 10, 255]
    half = list(mpv_osd._bgra(image, alpha=0.5))
    assert half[3] == 64 and half[7] == 127 and half[4] <= 15       # colour scaled with it


def test_placement_matches_upstreams_layout():
    args = (1280, 800, 100, 80)
    assert mpv_osd._place(*args, HAlignment.RIGHT, VAlignment.TOP, 0.02, 0.22) == (1167, 88)    # 12.8px margin
    assert mpv_osd._place(*args, HAlignment.LEFT, VAlignment.BOTTOM, 0.1, 0.1) == (64, 800 - 80 - 40)
    assert mpv_osd._place(*args, HAlignment.CENTER, VAlignment.CENTER, 0.5, 0.5) == (590, 360)


def test_image_overlay_only_redraws_on_change(home):
    mpv = FakeMpv()
    overlay = mpv_osd._ImageOverlay(mpv, 30)
    art = picture(home / "a.png", size=(200, 100))
    assert overlay.show(art, 10, 20, 100, 100, fit=True)
    add = mpv.last("overlay-add")
    # Fitted: 200x100 into 100x100 is 100x50, centred in the box.
    assert add[1:4] == (30, 10, 45) and add[6:] == ("bgra", 100, 50, 400)
    assert os.path.getsize(add[4]) == 100 * 50 * 4
    assert overlay.show(art, 10, 20, 100, 100, fit=True) and mpv.count("overlay-add") == 1
    assert overlay.show(art, 10, 20, 100, 100) and mpv.count("overlay-add") == 2      # stretched now
    assert mpv.last("overlay-add")[7:9] == (100, 100)
    assert mpv.last("overlay-add")[4] != add[4]                                     # the other file
    overlay.hide()
    overlay.hide()
    assert mpv.count("overlay-remove") == 1
    assert overlay.show(home / "missing.png", 0, 0, 10, 10) is False
    (home / "bad.png").write_text("not a picture")
    assert overlay.show(home / "bad.png", 0, 0, 10, 10) is False


# ------------------------------------------------------------------ rating

def rating_element(home, **overrides):
    picture(paths.resolve_user_path("runtime/ratings") / "tv-pg.PNG")
    picture(paths.resolve_user_path("runtime/ratings") / "R.jpg".replace(".jpg", ".png"))
    mpv = FakeMpv()
    return mpv, mpv_osd._RatingElement(mpv, osd_config.RatingDisplayConfig(**overrides), 30)


def test_rating_shows_for_a_while_at_the_start_of_a_feature(home):
    mpv, element = rating_element(home)
    element.update(0.03, FEATURE)
    element.draw(1280, 800)
    add = mpv.last("overlay-add")
    assert add is not None
    width, height = int(0.08 * 1280), int(0.10 * 800)
    assert add[2:4] == (int(1280 - width - 12.8), 88) and add[7:9] == (width, height)   # window pixels
    element.update(11.0, FEATURE)
    element.draw(1280, 800)
    assert mpv.count("overlay-remove") == 0
    element.update(1.5, FEATURE)                       # past display_time
    element.draw(1280, 800)
    assert mpv.count("overlay-remove") == 1

    element.update(0.03, dict(FEATURE, title="Ep 2"))  # next programme: again
    element.draw(1280, 800)
    assert mpv.count("overlay-add") == 2


def test_rating_never_shows_over_breaks_or_without_a_picture(home):
    mpv, element = rating_element(home)
    element.update(0.03, dict(FEATURE, content_type="commercial"))
    element.draw(1280, 800)
    element.update(0.03, dict(FEATURE, content_rating="NC-17", title="No picture for this one"))
    element.draw(1280, 800)
    element.update(0.03, dict(FEATURE, content_rating=None, title="Unrated"))
    element.draw(1280, 800)
    element.update(0.03, None)
    element.draw(1280, 800)
    assert mpv.count("overlay-add") == 0


def test_rating_can_stay_up(home):
    mpv, element = rating_element(home, always_show=True, alpha=0.5)
    element.update(0.03, dict(FEATURE, content_rating="r"))
    element.update(500.0, dict(FEATURE, content_rating="r"))
    element.draw(1280, 800)
    assert mpv.count("overlay-add") == 1 and mpv.count("overlay-remove") == 0
    element.close()
    assert mpv.count("overlay-remove") == 1


# ----------------------------------------------------------------- artwork

STREAM = {"status": "playing", "network_name": "Radio", "content_type": "stream", "file_path": "https://radio.example/live"}


def test_artwork_follows_the_stream_agent_and_station_overrides(home):
    art = picture(home / "cover.png", size=(300, 300))
    metadata = {"artwork": str(art)}
    station = {"streamart_width": 0.25, "streamart_halign": "left", "streamart_x_margin": 0.1}
    mpv = FakeMpv()
    element = mpv_osd._StreamArtElement(mpv, osd_config.StreamArtworkDisplayConfig(), 20,
                                        lambda: metadata, station_for=lambda name: station)
    element.update(0.03, STREAM)
    element.draw(1280, 800)
    add = mpv.last("overlay-add")
    # Box 320x400 at the left margin, vertically centred; a square picture fitted inside it.
    assert add[7:9] == (320, 320) and add[2:4] == (64, 200 + 40)

    station["show_streamart"] = False
    element.draw(1280, 800)
    assert mpv.count("overlay-remove") == 1
    station["show_streamart"] = True
    station["streamart_halign"] = "sideways"            # nonsense falls back to the default
    element.draw(1280, 800)
    assert mpv.last("overlay-add")[2] == (1280 - 320) // 2

    metadata["artwork"] = " "                           # the agent's "nothing"
    element.update(0.03, STREAM)
    element.draw(1280, 800)
    assert mpv.count("overlay-remove") == 2
    metadata["artwork"] = str(art)
    element.update(0.03, dict(STREAM, content_type="feature"))   # not a stream: no art
    element.draw(1280, 800)
    assert mpv.count("overlay-add") == 2


def test_osd_draws_logos_and_images_in_window_pixels_and_starts_the_agent_on_demand(home, monkeypatch):
    started = []

    class FakeAgent:
        metadata = {}

        def start(self):
            started.append("start")

        def stop(self):
            started.append("stop")

    monkeypatch.setattr(stream_agent, "StreamAgent", FakeAgent)
    picture(paths.resolve_user_path("runtime/ratings") / "TV-PG.png")
    mpv = FakeMpv()
    plain = mpv_osd.MpvOSD(mpv, [("status", osd_config.StatusDisplayConfig()),
                                 ("rating", osd_config.RatingDisplayConfig())])
    assert plain.stream_agent is None and started == []       # no artwork entry, no agent

    osd = mpv_osd.MpvOSD(mpv, [("rating", osd_config.RatingDisplayConfig()),
                               ("streamart", osd_config.StreamArtworkDisplayConfig())])
    assert started == ["start"]
    ipc.set_status(FEATURE)
    osd._last_tick -= 1
    osd.tick()
    add = mpv.last("overlay-add")
    assert add[1] == mpv_osd.RATING_OVERLAY_ID and add[7] == int(0.08 * 1280)   # 1280, not the video's 640
    osd.close()
    assert started == ["start", "stop"] and mpv.last("overlay-remove")[1] == mpv_osd.RATING_OVERLAY_ID


# ------------------------------------------------------------- stream agent

class Stations:
    stations = [{
        "network_name": "Radio", "channel_number": 7,
        "streams": [{"url": "https://radio.example/live", "duration": 60, "title": "Live",
                     "metadata_url": "https://radio.example/now.json",
                     "metadata_config": {"fields": {"artist": "now.artist", "song": ["now.title", "now.name"],
                                                    "artwork": "now.art"}}}],
    }]


def test_stream_agent_publishes_metadata_and_artwork_for_the_playing_stream(home, monkeypatch):
    payload = {"now": {"artist": "The Band", "name": "A Song", "art": "https://radio.example/a.jpg"}}
    monkeypatch.setattr(stream_agent, "fetch_json", lambda url, **kw: payload)
    downloads = []

    def fake_download(url, folder):
        downloads.append(url)
        return str(picture(Path(folder) / f"radio_art_{len(downloads)}.png"))

    monkeypatch.setattr(stream_agent, "download_artwork", fake_download)
    status = dict(STREAM)
    stale = picture(paths.cache() / "radio_art_old.png")
    agent = stream_agent.StreamAgent(station_manager=Stations(), read_status=lambda: status)
    assert not stale.exists()                                   # last run's leftovers go

    agent._update()
    meta = agent.metadata
    assert (meta["artist"], meta["song"], meta["network_name"], meta["channel_number"]) == ("The Band", "A Song", "Radio", 7)
    assert os.path.exists(meta["artwork"]) and downloads == ["https://radio.example/a.jpg"]
    assert ipc.get_state(ipc.KEY_STREAM_METADATA)["artist"] == "The Band"

    agent._update()                                             # inside the poll interval: no refetch
    assert len(downloads) == 1

    status["content_type"] = "feature"                          # tuned away: cleared, file removed
    first_art = meta["artwork"]
    agent._update()
    assert not agent.metadata.get("artwork", "").strip() and not os.path.exists(first_art)
    assert agent.metadata["artist"].strip() == ""


def test_stream_agent_survives_a_failed_fetch_and_reads_the_bus_by_default(home, monkeypatch):
    def boom(url, **kw):
        raise OSError("offline")

    monkeypatch.setattr(stream_agent, "fetch_json", boom)
    ipc.set_status(STREAM)
    agent = stream_agent.StreamAgent(station_manager=Stations())
    agent._update()                                             # logged, not raised
    assert agent._active_key == ("Radio", "https://radio.example/live")
    assert stream_agent.find_active_stream({"status": "stopped"}, Stations.stations) is None


def test_artwork_download_rejects_anything_but_https(home):
    assert stream_agent.download_artwork("http://radio.example/a.jpg", home) is None
    assert stream_agent.download_artwork("file:///etc/passwd", home) is None
    assert stream_agent.download_artwork("", home) is None
