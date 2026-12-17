"""The tune-in static, scrambles and fade: shaders on the GPU where mpv has a
GPU renderer, upstream's ffmpeg filters where it does not (1.2)."""

import json
import logging
import os
import tempfile
from pathlib import Path

import pytest

from fs42 import mpv_setup, paths, video_effects
from fs42.player import shaders, signal_shaders
from fs42.player.effects_host import EffectsHostMixin
from fs42.reception import HLScrambledVideoFilter, ReceptionStatus
from fs42.station_player import StationPlayer

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def home(monkeypatch):
    with tempfile.TemporaryDirectory() as scratch:
        monkeypatch.setenv("FS42_HOME", scratch)
        paths.reset_cached_roots()
        yield Path(scratch)
        paths.reset_cached_roots()


class FakeMpv:
    """Records what the player asks of mpv."""

    def __init__(self, vo="gpu-next", hwdec=("vaapi", "nvdec", "vaapi-copy", "nvdec-copy")):
        object.__setattr__(self, "props", {"current-vo": vo, "hwdec": list(hwdec), "vf": "", "brightness": 0,
                                           "glsl-shaders": []})
        object.__setattr__(self, "calls", [])
        object.__setattr__(self, "fail_shaders", False)

    def command(self, name, *args):
        self.calls.append((name,) + args)
        if name == "get_property":
            return self.props.get(args[0])
        if name == "set_property":
            if args[0] == "glsl-shaders" and self.fail_shaders:
                raise RuntimeError("no shaders here")
            self.props[args[0]] = args[1]

    def __setattr__(self, name, value):
        if name == "fail_shaders":
            object.__setattr__(self, name, value)
        else:
            self.command("set_property", name.replace("_", "-"), value)

    def sets(self, prop):
        return [c[2] for c in self.calls if c[0] == "set_property" and c[1] == prop]


class Player(EffectsHostMixin):
    headless = False
    scramble_effects = dict(StationPlayer.scramble_effects, station_fx="lavfi=[hue=s=0]")
    scrambler = None
    _guide_showing = False
    conf = {}

    def __init__(self, mpv, **conf):
        self.mpv = mpv
        self.conf = conf
        self.reception = ReceptionStatus()
        self.reception.chaos = 0.0
        self._l = logging.getLogger("test")

    def _server_conf(self):
        return self.conf


def shader_names(mpv):
    return [open(path).read().split("//!DESC ")[1].splitlines()[0] for path in mpv.props["glsl-shaders"]]


# ------------------------------------------------------------ the shaders

def test_every_upstream_scramble_has_a_shader():
    assert signal_shaders.PORTED == set(StationPlayer.scramble_effects)
    for name in signal_shaders.PORTED:
        source = signal_shaders.scramble(name)
        assert source.startswith("//!HOOK MAIN\n//!BIND HOOKED\n")
        assert "vec4 hook()" in source and source.count("{") == source.count("}")
    assert signal_shaders.scramble("station_fx") is None


def test_reception_is_quantised_to_ten_levels():
    assert signal_shaders.reception(0.0) is None and signal_shaders.reception(0.005) is None
    sources = {signal_shaders.reception(step / 100) for step in range(2, 101)}
    assert len(sources) == signal_shaders.RECEPTION_STEPS
    assert signal_shaders.reception_level(0.02) == 1 and signal_shaders.reception_level(7) == 10
    assert signal_shaders.reception_level("bad") == 0


# -------------------------------------------------------------- the stack

def test_stack_keeps_signal_before_crt_and_only_talks_when_something_changed(home):
    mpv = FakeMpv()
    stack = shaders.ShaderStack(mpv)
    assert stack.set("crt", "// crt")
    assert stack.set("signal", "// static")
    listed = mpv.props["glsl-shaders"]
    assert [open(p).read() for p in listed] == ["// static", "// crt"]
    before = len(mpv.calls)
    assert stack.set("signal", "// static")              # same list: mpv is not bothered
    assert len(mpv.calls) == before
    assert stack.set("signal", None)
    assert [open(p).read() for p in mpv.props["glsl-shaders"]] == ["// crt"]
    assert stack.set("signal", "// static")
    assert mpv.props["glsl-shaders"] == listed            # same content, same file: mpv's cache hits
    with pytest.raises(KeyError):
        stack.set("nonsense", "x")
    stack.cleanup()
    assert not list(paths.cache().glob("fs42_fx_*.glsl"))


def test_stack_reports_a_refusal(home):
    mpv = FakeMpv()
    mpv.fail_shaders = True
    stack = shaders.ShaderStack(mpv)
    assert stack.set("signal", "// x") is False
    mpv.fail_shaders = False
    assert stack.set("signal", "// x") is True            # and tries again next time


def test_stale_shader_files_of_dead_players_are_removed(home):
    folder = paths.cache()
    folder.mkdir(parents=True, exist_ok=True)
    dead = folder / "fs42_fx_999999999_abc.glsl"
    old = folder / "fs42_crt_999999999_3.glsl"
    mine = folder / f"fs42_fx_{os.getpid()}_abc.glsl"
    other = folder / "notes.glsl"
    for path in (dead, old, mine, other):
        path.write_text("x")
    shaders.cleanup_stale_files()
    assert not dead.exists() and not old.exists()
    assert mine.exists() and other.exists()


# ---------------------------------------------------- which path is taken

@pytest.mark.parametrize("vo, conf, gpu", [
    ("gpu-next", {}, True),
    ("gpu", {}, True),
    ("x11", {}, False),
    ("gpu-next", {"signal_effects": "cpu"}, False),
    ("x11", {"signal_effects": "gpu"}, True),
])
def test_effects_follow_the_renderer_unless_told_otherwise(home, vo, conf, gpu):
    assert Player(FakeMpv(vo=vo), **conf)._effects_on_gpu() is gpu


def test_no_window_yet_means_cpu_for_now_and_is_asked_again(home, monkeypatch):
    monkeypatch.setattr("fs42.player.effects_host.time.sleep", lambda s: None)
    clock = iter(range(0, 1000, 1))
    monkeypatch.setattr("fs42.player.effects_host.time.monotonic", lambda: next(clock))
    mpv = FakeMpv(vo=None)
    player = Player(mpv)
    assert player._effects_on_gpu() is False and player._fx_gpu is None
    mpv.props["current-vo"] = "gpu-next"
    assert player._effects_on_gpu() is True


def test_headless_never_uses_shaders(home):
    player = Player(FakeMpv())
    player.headless = True
    assert player._effects_on_gpu() is False


# ------------------------------------------------------------ on the GPU

def test_tune_in_static_is_a_shader_and_leaves_decoding_alone(home):
    mpv = FakeMpv()
    player = Player(mpv)
    player.apply_video_effects({"scanline_opacity": 0.3})
    player.reception.chaos = 1.0
    swaps = 0
    while not player.reception.is_perfect():
        before = list(mpv.props["glsl-shaders"])
        player.show_reception()
        swaps += before != mpv.props["glsl-shaders"]
        names = shader_names(mpv)
        assert "reception" in names[0] and "CRT" in names[1]
        player.reception.improve()
    player.show_reception()
    assert swaps == signal_shaders.RECEPTION_STEPS        # ten shaders for twenty steps
    assert len(mpv.props["glsl-shaders"]) == 1 and "CRT" in shader_names(mpv)[0]
    assert not any(mpv.sets("vf"))                        # never a CPU filter
    assert mpv.sets("hwdec") == []                        # frames stay on the card


def test_scramble_is_a_shader_that_needs_no_updates(home):
    mpv = FakeMpv()
    player = Player(mpv)
    player.scrambler = HLScrambledVideoFilter()
    player.show_scramble("horizontal_line")
    assert "horizontal_line" in shader_names(mpv)[0]
    before = len(mpv.calls)
    for _ in range(10):
        player.update_scramble()
    assert len(mpv.calls) == before
    player.clear_picture_effects()
    assert mpv.props["glsl-shaders"] == [] and not any(mpv.sets("vf"))


def test_station_fx_runs_on_the_cpu_and_moves_decoding_to_copy(home):
    mpv = FakeMpv()
    player = Player(mpv)
    player.show_scramble("horizontal_line")
    player.show_scramble("station_fx")
    assert mpv.props["glsl-shaders"] == []
    assert mpv.props["vf"] == "lavfi=[hue=s=0]"
    assert mpv.sets("hwdec") == ["vaapi-copy,nvdec-copy"]
    player.show_scramble("wavy")                          # back to a shader: the filter goes
    assert mpv.props["vf"] == "" and "wavy" in shader_names(mpv)[0]
    player.show_scramble("station_fx")
    assert mpv.sets("hwdec") == ["vaapi-copy,nvdec-copy"]  # switched once


def test_a_refused_shader_falls_back_to_the_filter(home):
    mpv = FakeMpv()
    mpv.fail_shaders = True
    player = Player(mpv)
    player.reception.chaos = 0.5
    player.show_reception()
    assert mpv.props["vf"] == player.reception.filter()
    player.show_scramble("wavy")
    assert mpv.props["vf"] == StationPlayer.scramble_effects["wavy"]


def test_fade_ramps_brightness_and_is_undone(home, monkeypatch):
    now = [100.0]
    monkeypatch.setattr("fs42.player.effects_host.time.monotonic", lambda: now[0])
    mpv = FakeMpv()
    player = Player(mpv)
    player.show_fade_out(0.5)
    for _ in range(6):
        now[0] += 0.1
        player._tick_fade()
    levels = mpv.sets("brightness")
    assert levels[0] == 0 and levels[-1] == -100.0 and levels == sorted(levels, reverse=True)
    before = len(mpv.calls)
    player._tick_fade()                                   # finished: nothing more to send
    assert len(mpv.calls) == before
    player.clear_picture_effects()
    assert mpv.props["brightness"] == 0
    player.show_fade_out(0.5)
    player.show_scramble("wavy")                          # a scrambled programme starts lit
    assert mpv.props["brightness"] == 0 and player._fx_fade is None


def test_clearing_keeps_static_that_is_still_fading(home):
    mpv = FakeMpv()
    player = Player(mpv)
    player.reception.chaos = 0.6
    player.show_scramble("wavy")
    player.clear_picture_effects(keep_reception=True)
    assert "reception 6/10" in shader_names(mpv)[0]
    player.clear_picture_effects()
    assert mpv.props["glsl-shaders"] == []


# ------------------------------------------------------------ on the CPU

def test_cpu_path_is_upstreams_filters(home):
    mpv = FakeMpv(vo="gpu", hwdec=("vaapi-copy", "nvdec-copy"))
    player = Player(mpv, signal_effects="cpu")
    player.reception.chaos = 0.5
    player.show_reception()
    assert mpv.props["vf"] == "lavfi=[noise=alls=50.0:allf=t+u, scroll=h=0:v=0.25]"
    player.scrambler = HLScrambledVideoFilter()
    player.show_scramble("horizontal_line")
    assert mpv.props["vf"] == StationPlayer.scramble_effects["horizontal_line"]
    player.update_scramble()
    assert mpv.props["vf"].startswith("lavfi=[geq='if(mod(floor(Y/4),2),p(X,Y+20*sin(2*PI*X/")
    player.show_fade_out(0.4)
    assert mpv.props["vf"] == "fade=t=out:st=0:d=0.4"
    player.reception.chaos = 0.0
    player.clear_picture_effects(keep_reception=True)
    assert mpv.props["vf"] == ""
    assert mpv.props["glsl-shaders"] == [] and mpv.sets("hwdec") == [] and mpv.sets("brightness") == []


def test_crt_look_goes_through_the_stack_and_can_be_turned_off(home):
    mpv = FakeMpv()
    player = Player(mpv)
    player.apply_video_effects({"scanline_opacity": 0.3})
    first = mpv.props["glsl-shaders"]
    assert len(first) == 1 and "0.300" in open(first[0]).read()
    player.apply_video_effects({"scanline_opacity": 0.5})
    assert mpv.props["glsl-shaders"] != first
    player.apply_video_effects({})
    assert mpv.props["glsl-shaders"] == []
    assert not hasattr(video_effects, "apply_to_mpv")     # one owner for the list


# --------------------------------------------------------- start-up options

def test_decoding_is_zero_copy_only_where_effects_are_shaders(monkeypatch):
    monkeypatch.setattr(mpv_setup.sys, "platform", "linux")
    zero, copy = "vaapi,nvdec,vaapi-copy,nvdec-copy", "vaapi-copy,nvdec-copy"
    assert mpv_setup.machine_options({})["hwdec"] == zero
    assert mpv_setup.machine_options({}, vo="gpu")["hwdec"] == zero               # Game Mode
    assert mpv_setup.machine_options({}, vo="x11")["hwdec"] == copy
    assert mpv_setup.machine_options({"signal_effects": "cpu"})["hwdec"] == copy
    assert mpv_setup.machine_options({"hwdec": "copy"})["hwdec"] == copy
    assert mpv_setup.machine_options({"mpv_options": {"vo": "x11"}}, vo="gpu")["hwdec"] == copy
    assert mpv_setup.machine_options({"mpv_options": {"vo": "gpu-next,gpu"}}, vo="x11")["hwdec"] == zero
    assert "hwdec" not in mpv_setup.machine_options({}, headless=True)


def test_copy_form_of_a_decoder_list():
    assert mpv_setup.copy_form("vaapi,nvdec,vaapi-copy,nvdec-copy") == "vaapi-copy,nvdec-copy"
    assert mpv_setup.copy_form(["d3d11va", "d3d11va-copy"]) == "d3d11va-copy"
    assert mpv_setup.copy_form("auto-safe") == "auto-copy-safe"
    assert mpv_setup.copy_form("no") == "no" and mpv_setup.copy_form(None) == "no" and mpv_setup.copy_form("") == "no"


def test_signal_setting_spellings():
    assert mpv_setup.signal_setting({}) == "auto"
    assert mpv_setup.signal_setting({"signal_effects": "CPU"}) == "cpu"
    assert mpv_setup.signal_setting({"signal_effects": False}) == "cpu"
    assert mpv_setup.signal_setting({"signal_effects": "shaders"}) == "gpu"
    assert mpv_setup.signal_setting({"signal_effects": "whatever"}) == "auto"


def test_schema_knows_the_setting():
    schema = json.loads((ROOT / "fs42" / "main_config_schema.json").read_text())
    assert schema["properties"]["signal_effects"]["enum"] == ["auto", "gpu", "cpu"]


def test_the_player_leaves_filters_to_the_effects_host():
    source = (ROOT / "fs42" / "station_player.py").read_text()
    live = [line for line in source.splitlines() if "self.mpv.vf" in line and not line.strip().startswith("#")]
    assert live == []


def test_machine_settings_in_main_config_reach_the_player(home):
    """1.1.1 documented "hwdec" and "mpv_options" but never loaded them."""
    from fs42 import ipc
    from fs42.station_manager import StationManager

    ipc.set_db_path(os.path.join(home, "state.db"))
    paths.first_run_seed()
    wanted = {"hwdec": "no", "mpv_options": {"profile": "fast"}, "signal_effects": "cpu", "menu_warm": False}
    Path(paths.confs("main_config.json")).write_text(json.dumps(wanted))
    StationManager._StationManager__we_are_all_one.clear()
    try:
        conf = StationManager().server_conf
        for key, value in wanted.items():
            assert conf.get(key) == value, key
        assert mpv_setup.machine_options(conf) == {"hwdec": "no", "profile": "fast"}
    finally:
        StationManager._StationManager__we_are_all_one.clear()
        ipc.close()
