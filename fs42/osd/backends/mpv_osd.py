"""On-screen display drawn by mpv itself.

Upstream floated a transparent GLFW/OpenGL window over the video.  That relies
on the window manager compositing one application's output over another's, and
it is created as an *exclusive fullscreen* GL window - a combination Windows
will not composite at all, so the OSD and mpv end up fighting for the display
mode.

mpv can draw this itself on every platform it runs on:

* ``osd-overlay`` takes ASS events, giving positioned and styled text;
* ``overlay-add`` takes a raw BGRA bitmap from a file, giving station logos.

Both are composited into mpv's own video output, so there is no second window,
no z-order problem, and no compositor requirement.
"""

import logging
import os
import time

from fs42 import paths
from fs42.osd.config import (
    HAlignment,
    LogoDisplayConfig,
    RatingDisplayConfig,
    StatusDisplayConfig,
    StreamArtworkDisplayConfig,
    VAlignment,
    VolumeDisplayConfig,
    load_configs,
)
from fs42.osd.backends.base import OSDBackend
from fs42.osd.content_classifier import ContentType
from fs42.osd.logo_selector import LogoState

_l = logging.getLogger("OSD.MPV")

# ASS is authored against a fixed virtual canvas and mpv scales it to the real
# video size, so layout maths stay resolution independent.
CANVAS_W = 1920
CANVAS_H = 1080

# Overlay ids. osd-overlay and overlay-add have separate id spaces.  Bitmap
# overlays (0-63) are drawn in id order, so the menu (42, see
# fs42.player.menu_host) covers all of these.
ASS_OVERLAY_ID = 42
LOGO_OVERLAY_ID = 1
ARTWORK_OVERLAY_ID = 20
RATING_OVERLAY_ID = 30

MIN_REDRAW_INTERVAL = 1.0 / 30.0


def _ass_color(rgba):
    """ASS wants &HBBGGRR& for colour and 0-255 alpha where 0 is opaque."""
    r, g, b, a = rgba
    return f"&H{b:02X}{g:02X}{r:02X}&", 255 - int(a)


def _escape(text: str) -> str:
    return str(text).replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}").replace("\n", "\\N")


def _alignment_tag(halign: HAlignment, valign: VAlignment) -> int:
    """ASS \\an numeric alignment (numpad layout)."""
    column = {HAlignment.LEFT: 1, HAlignment.CENTER: 2, HAlignment.RIGHT: 3}[halign]
    row = {VAlignment.BOTTOM: 0, VAlignment.CENTER: 3, VAlignment.TOP: 6}[valign]
    return row + column


def _anchor(halign: HAlignment, valign: VAlignment, x_margin: float, y_margin: float):
    if halign == HAlignment.LEFT:
        x = x_margin / 2.0 * CANVAS_W
    elif halign == HAlignment.RIGHT:
        x = CANVAS_W - (x_margin / 2.0 * CANVAS_W)
    else:
        x = CANVAS_W / 2.0

    if valign == VAlignment.TOP:
        y = y_margin / 2.0 * CANVAS_H
    elif valign == VAlignment.BOTTOM:
        y = CANVAS_H - (y_margin / 2.0 * CANVAS_H)
    else:
        y = CANVAS_H / 2.0
    return x, y


def _picture_left(window_aspect) -> float:
    """Canvas x of the left edge of a 4:3 picture centred in the window.

    The ASS canvas (CANVAS_W x CANVAS_H) is stretched over the whole window,
    so the 4:3 area's share of the canvas width depends on the window's own
    aspect ratio: all of it on a 4:3 screen, three quarters on 16:9.
    """
    try:
        aspect = float(window_aspect)
    except (TypeError, ValueError):
        aspect = CANVAS_W / CANVAS_H
    if aspect <= 4.0 / 3.0:
        return 0.0
    share = (4.0 / 3.0) / aspect
    return CANVAS_W * (1.0 - share) / 2.0


def _px_to_canvas_x(pixels_1080, window_aspect) -> float:
    """A horizontal distance given in 1080p screen pixels, in canvas units."""
    try:
        aspect = float(window_aspect)
    except (TypeError, ValueError):
        aspect = CANVAS_W / CANVAS_H
    # One screen pixel at 1080p is 1/1080 of the height; the canvas width
    # spans aspect * 1080 of those.
    return pixels_1080 * CANVAS_W / (aspect * 1080.0)


def _status_x(config, window_aspect) -> float:
    if str(getattr(config, "anchor", "screen")).lower() != "4:3" or config.halign == HAlignment.CENTER:
        x, _ = _anchor(config.halign, config.valign, config.x_margin, config.y_margin)
        return x
    left = _picture_left(window_aspect) + _px_to_canvas_x(config.x_offset_px, window_aspect)
    return left if config.halign == HAlignment.LEFT else CANVAS_W - left


class _StatusElement:
    """A line of text driven by the player's status payload."""

    def __init__(self, config: StatusDisplayConfig):
        self.config = config
        self.text = ""
        self.time_since_change = float("inf")
        self.last_status = None
        # Seconds to stay up regardless of display_time (the start-up fade).
        self.hold_for = 0.0

    def update(self, dt, status):
        self.time_since_change += dt
        if status is None:
            return
        changed = self.last_status is None or status.get("status") != self.last_status.get("status")
        self.last_status = status

        from collections import defaultdict

        rendered = self.config.format_text.format_map(defaultdict(str, status))
        if rendered != self.text or changed:
            self.time_since_change = -self.config.delay
            self.hold_for = 0.0
            if rendered:
                self.text = rendered

    def render(self, window_aspect=None):
        if not self.text or self.time_since_change >= max(self.config.display_time, self.hold_for):
            return None
        if self.time_since_change < 0:
            return None

        config = self.config
        colour, alpha = _ass_color(config.text_color)
        _, y = _anchor(config.halign, config.valign, config.x_margin, config.y_margin)
        x = _status_x(config, window_aspect)
        # font_size was pixels against the real framebuffer; scale it onto the
        # virtual canvas so it looks the same at any output resolution.
        size = max(1, int(config.font_size * config.expansion_factor * (CANVAS_H / 1080.0)))

        tags = [
            f"\\an{_alignment_tag(config.halign, config.valign)}",
            f"\\pos({x:.1f},{y:.1f})",
            f"\\fs{size}",
            f"\\1c{colour}",
            f"\\1a&H{alpha:02X}&",
            "\\bord2",
            "\\shad1",
        ]
        if config.font:
            tags.append(f"\\fn{_font_family(config.font)}")
        return "{" + "".join(tags) + "}" + _escape(self.text)


def _font_family(font: str) -> str:
    """A family name as given, or derived from a font file's base name."""
    base = os.path.basename(font)
    if base.lower().endswith((".ttf", ".otf", ".ttc")):
        return os.path.splitext(base)[0]
    return font


class _VolumeElement:
    """A horizontal meter, drawn with ASS vector commands."""

    def __init__(self, config: VolumeDisplayConfig):
        self.config = config
        self.level = 0.0
        self.time_since_change = float("inf")

    def update(self, dt, volume):
        self.time_since_change += dt
        if not volume:
            return
        raw = volume.get("level")
        if raw is None:
            import re

            match = re.search(r"\d+(?:\.\d+)?", str(volume.get("volume", "")))
            if not match:
                return
            raw = float(match.group())
        self.level = max(0.0, min(1.0, float(raw) / 100.0))
        self.time_since_change = 0.0

    def render(self):
        if self.time_since_change >= self.config.display_time:
            return None

        config = self.config
        width = config.width * CANVAS_W
        height = config.height * CANVAS_H

        if config.halign == HAlignment.LEFT:
            x = config.x_margin / 2.0 * CANVAS_W
        elif config.halign == HAlignment.RIGHT:
            x = CANVAS_W - width - (config.x_margin / 2.0 * CANVAS_W)
        else:
            x = (CANVAS_W - width) / 2.0

        if config.valign == VAlignment.TOP:
            y = config.y_margin / 2.0 * CANVAS_H
        elif config.valign == VAlignment.BOTTOM:
            y = CANVAS_H - height - (config.y_margin / 2.0 * CANVAS_H)
        else:
            y = (CANVAS_H - height) / 2.0

        colour, alpha = _ass_color(config.color)
        border = max(1, int(config.border_thickness))
        padding = config.padding * CANVAS_W
        filled = max(0.0, (width - 2 * padding) * self.level)
        inner_h = max(0.0, height - 2 * padding)

        prefix = "{" + f"\\an7\\pos(0,0)\\1c{colour}\\1a&H{alpha:02X}&\\3c{colour}\\bord{border}\\shad0" + "}"

        # Outline as a stroked rectangle, then the filled portion.
        outline = (
            "{\\p1}"
            f"m {x:.0f} {y:.0f} l {x + width:.0f} {y:.0f} "
            f"l {x + width:.0f} {y + height:.0f} l {x:.0f} {y + height:.0f}"
            "{\\p0}"
        )
        parts = [prefix, "{\\1a&HFF&}", outline]
        if filled > 0 and inner_h > 0:
            fx, fy = x + padding, y + padding
            parts.append("{\\1a&H" + f"{alpha:02X}" + "&\\bord0}{\\p1}")
            parts.append(
                f"m {fx:.0f} {fy:.0f} l {fx + filled:.0f} {fy:.0f} "
                f"l {fx + filled:.0f} {fy + inner_h:.0f} l {fx:.0f} {fy + inner_h:.0f}"
            )
            parts.append("{\\p0}")
        return "".join(parts)


class _LogoElement:
    """Station logo, composited by mpv as a BGRA bitmap."""

    def __init__(self, mpv, config: LogoDisplayConfig, overlay_id):
        self.mpv = mpv
        self.state = LogoState(config)
        self.overlay_id = overlay_id
        self._shown_key = None
        self._visible = False
        self._frames = []
        self._durations = []
        self._frame_index = 0
        self._frame_timer = 0.0

    def update(self, dt, status):
        self.state.update(dt, status)
        if self._frames and len(self._frames) > 1:
            self._frame_timer += dt
            duration = self._durations[self._frame_index] or 0.1
            if self._frame_timer >= duration:
                self._frame_timer -= duration
                self._frame_index = (self._frame_index + 1) % len(self._frames)
                self._shown_key = None  # force a redraw of the new frame

    def draw(self, screen_w, screen_h):
        """``screen_w`` x ``screen_h``: mpv's window, which is what overlay
        positions are measured in.  (This used the video's own resolution,
        which put the logo in the wrong place on anything but a video the
        exact size of the screen.)"""
        if not self.state.visible:
            self._hide()
            return

        path = self.state.current_logo_path
        width, height, x_margin, y_margin, halign, valign = self.state.geometry()
        video_w, video_h = screen_w, screen_h

        target_w = max(1, int(width * video_w))
        target_h = max(1, int(height * video_h))

        if self._prepare(path, target_w, target_h) is False:
            self._hide()
            return

        frame = self._frames[self._frame_index] if self._frames else None
        if frame is None:
            self._hide()
            return

        if halign == HAlignment.LEFT:
            x = int(x_margin / 2.0 * video_w)
        elif halign == HAlignment.RIGHT:
            x = int(video_w - target_w - (x_margin / 2.0 * video_w))
        else:
            x = int((video_w - target_w) / 2)

        if valign == VAlignment.TOP:
            y = int(y_margin / 2.0 * video_h)
        elif valign == VAlignment.BOTTOM:
            y = int(video_h - target_h - (y_margin / 2.0 * video_h))
        else:
            y = int((video_h - target_h) / 2)

        key = (frame, x, y, target_w, target_h)
        if key == self._shown_key:
            return
        try:
            self.mpv.command(
                "overlay-add",
                self.overlay_id,
                x,
                y,
                str(frame),
                0,
                "bgra",
                target_w,
                target_h,
                target_w * 4,
            )
            self._shown_key = key
            self._visible = True
        except Exception as e:
            _l.debug("overlay-add failed: %s", e)

    def _prepare(self, path, target_w, target_h):
        """Render the logo to BGRA files mpv can map, resizing as needed."""
        cache_key = (path, target_w, target_h, self.state.alpha)
        if getattr(self, "_cache_key", None) == cache_key:
            return True

        try:
            from PIL import Image
        except ImportError:
            _l.warning("Pillow is required to draw station logos")
            return False

        try:
            frames = []
            durations = []
            with Image.open(path) as image:
                frame_count = getattr(image, "n_frames", 1)
                for index in range(frame_count):
                    image.seek(index)
                    frame = image.convert("RGBA").resize((target_w, target_h), Image.LANCZOS)
                    # mpv wants premultiplied BGRA; without the multiply,
                    # soft edges and see-through logos came out too bright.
                    target = paths.cache(f"osd_logo_{self.overlay_id}_{index}.bgra")
                    target.write_bytes(_bgra(frame, self.state.alpha))
                    frames.append(target)
                    durations.append(max(image.info.get("duration", 100) / 1000.0, 0.01))
        except Exception as e:
            _l.warning("Could not prepare logo %s: %s", path, e)
            return False

        self._frames = frames
        self._durations = durations
        self._frame_index = 0
        self._frame_timer = 0.0
        self._cache_key = cache_key
        self._shown_key = None
        return True

    def _hide(self):
        if not self._visible:
            return
        try:
            self.mpv.command("overlay-remove", self.overlay_id)
        except Exception:
            pass
        self._visible = False
        self._shown_key = None

    def close(self):
        self._hide()


def _bgra(image, alpha=1.0) -> bytes:
    """A PIL image as the premultiplied BGRA bytes mpv's overlay-add reads."""
    image = image.convert("RGBA")
    if alpha < 1.0:
        image.putalpha(image.getchannel("A").point(lambda v: int(v * max(0.0, alpha))))
    return image.convert("RGBa").tobytes("raw", "BGRa")


def _place(screen_w, screen_h, width, height, halign, valign, x_margin, y_margin):
    """Top-left corner of a width x height box (pixels), upstream's layout:
    margins are fractions of half the screen, measured from the aligned edge."""
    x_margin_px = x_margin * screen_w / 2.0
    y_margin_px = y_margin * screen_h / 2.0
    if halign == HAlignment.LEFT:
        x = x_margin_px
    elif halign == HAlignment.RIGHT:
        x = screen_w - width - x_margin_px
    else:
        x = (screen_w - width) / 2.0
    if valign == VAlignment.TOP:
        y = y_margin_px
    elif valign == VAlignment.BOTTOM:
        y = screen_h - height - y_margin_px
    else:
        y = (screen_h - height) / 2.0
    return int(x), int(y)


class _ImageOverlay:
    """One still picture on mpv's overlay plane, redrawn only when it changes."""

    def __init__(self, mpv, overlay_id):
        self.mpv = mpv
        self.overlay_id = overlay_id
        self._shown = None
        self._turn = 0

    def show(self, path, x, y, width, height, alpha=1.0, fit=False):
        """Draw ``path`` in the box; ``fit`` keeps its shape, centred.  False if it could not."""
        try:
            stamp = os.path.getmtime(path)
        except OSError:
            self.hide()
            return False
        key = (str(path), stamp, x, y, width, height, round(alpha, 3), fit)
        if key == self._shown:
            return True
        if width < 1 or height < 1:
            self.hide()
            return False
        try:
            from PIL import Image

            with Image.open(path) as source:
                image = source.convert("RGBA")
            if fit:
                scale = min(width / image.width, height / image.height)
                size = (max(1, int(image.width * scale)), max(1, int(image.height * scale)))
                x += (width - size[0]) // 2
                y += (height - size[1]) // 2
            else:
                size = (width, height)
            image = image.resize(size, Image.LANCZOS)
            # Two files in turn: mpv may still be reading the one on screen.
            target = paths.cache(f"osd_image_{self.overlay_id}_{self._turn}.bgra")
            target.write_bytes(_bgra(image, alpha))
            self._turn ^= 1
            self.mpv.command("overlay-add", self.overlay_id, x, y, str(target), 0, "bgra",
                             size[0], size[1], size[0] * 4)
        except Exception as e:
            _l.warning("Could not draw %s: %s", path, e)
            self.hide()
            return False
        self._shown = key
        return True

    def hide(self):
        if self._shown is None:
            return
        self._shown = None
        try:
            self.mpv.command("overlay-remove", self.overlay_id)
        except Exception:
            pass

    close = hide


class _RatingElement:
    """The programme's content rating (from its .nfo), as a badge.

    Upstream's RatingDisplay: up for ``display_time`` seconds whenever the
    programme, channel or rating changes, and only over features.
    """

    EXTENSIONS = (".png", ".jpg", ".jpeg")

    def __init__(self, mpv, config: RatingDisplayConfig, overlay_id):
        self.config = config
        self.overlay = _ImageOverlay(mpv, overlay_id)
        self.key = None
        self.image = None
        self.content_type = ContentType.UNKNOWN
        self.time_since_change = float("inf")

    @staticmethod
    def normalize(value):
        # The player already tidies the rating; upper-case to match file names.
        return (str(value).strip().upper() or None) if value else None

    def find_image(self, rating):
        if not rating:
            return None
        directory = paths.resolve_user_path(self.config.directory)
        try:
            for path in sorted(directory.iterdir()):
                if path.is_file() and path.suffix.lower() in self.EXTENSIONS and path.stem.upper() == rating:
                    return path
        except OSError:
            pass
        return None

    def update(self, dt, status):
        self.time_since_change += dt
        if not status:
            self.key, self.image, self.content_type = None, None, ContentType.UNKNOWN
            return
        rating = self.normalize(status.get("content_rating"))
        key = (rating, status.get("title"), status.get("network_name"))
        if key != self.key:
            self.key = key
            self.time_since_change = 0.0
            self.image = self.find_image(rating)
        self.content_type = status.get("content_type") or ContentType.UNKNOWN

    def draw(self, screen_w, screen_h):
        config = self.config
        visible = (
            self.image is not None
            # Never carry a rating into commercials and bumpers.
            and self.content_type == ContentType.FEATURE
            and (config.always_show or self.time_since_change < config.display_time)
        )
        if not visible:
            self.overlay.hide()
            return
        width, height = int(config.width * screen_w), int(config.height * screen_h)
        x, y = _place(screen_w, screen_h, width, height, config.halign, config.valign,
                      config.x_margin, config.y_margin)
        self.overlay.show(self.image, x, y, width, height, alpha=config.alpha)

    def close(self):
        self.overlay.close()


class _StreamArtElement:
    """Cover art for a streaming station (upstream's StreamArtworkDisplay).

    ``metadata`` is a callable returning the stream agent's latest findings.
    """

    def __init__(self, mpv, config: StreamArtworkDisplayConfig, overlay_id, metadata, station_for=None):
        self.config = config
        self.overlay = _ImageOverlay(mpv, overlay_id)
        self.metadata = metadata
        self.station_for = station_for or self._station_by_name
        self.artwork = None
        self.station = {}
        self._network = None

    @staticmethod
    def _station_by_name(name):
        from fs42.station_manager import StationManager

        return StationManager().station_by_name(name)

    def update(self, dt, status):
        status = status or {}
        streaming = status.get("status") == "playing" and status.get("content_type") == ContentType.STREAM
        artwork = (self.metadata() or {}).get("artwork") if streaming else None
        self.artwork = artwork if artwork and str(artwork).strip() else None
        network = status.get("network_name")
        if network != self._network:
            self._network = network
            station = self.station_for(network) if network else None
            self.station = station if isinstance(station, dict) else {}

    def _setting(self, name, cast=float):
        default = getattr(self.config, name)
        value = self.station.get(f"streamart_{name}", default)
        try:
            if cast is float:
                return float(value)
            return cast[str(value).upper()]
        except (KeyError, TypeError, ValueError):
            return default

    def draw(self, screen_w, screen_h):
        if not self.artwork or self.station.get("show_streamart", True) is False:
            self.overlay.hide()
            return
        width = int(self._setting("width") * screen_w)
        height = int(self._setting("height") * screen_h)
        x, y = _place(screen_w, screen_h, width, height,
                      self._setting("halign", HAlignment), self._setting("valign", VAlignment),
                      self._setting("x_margin"), self._setting("y_margin"))
        # Fitted inside the box, never stretched.
        self.overlay.show(self.artwork, x, y, width, height, alpha=self._setting("alpha"), fit=True)

    def close(self):
        self.overlay.close()


class MpvOSD(OSDBackend):
    def __init__(self, mpv, config_entries=None):
        self.mpv = mpv
        self.status_elements = []
        self.volume_elements = []
        self.logo_elements = []
        self.image_elements = []        # ratings and stream artwork
        self.stream_agent = None
        self._last_tick = time.monotonic()
        self._last_payload = None

        # Consume whatever volume the previous run left behind so the meter
        # does not flash on startup showing stale state.
        try:
            from fs42 import ipc

            ipc.pop_volume()
        except Exception:
            pass

        for index, (kind, config) in enumerate(config_entries or load_configs()):
            if kind == "status":
                self.status_elements.append(_StatusElement(config))
            elif kind == "volume":
                self.volume_elements.append(_VolumeElement(config))
            elif kind == "logo":
                self.logo_elements.append(
                    _LogoElement(mpv, config, LOGO_OVERLAY_ID + len(self.logo_elements))
                )
            elif kind == "rating":
                count = sum(isinstance(e, _RatingElement) for e in self.image_elements)
                self.image_elements.append(_RatingElement(mpv, config, RATING_OVERLAY_ID + count))
            elif kind == "streamart":
                count = sum(isinstance(e, _StreamArtElement) for e in self.image_elements)
                self.image_elements.append(
                    _StreamArtElement(mpv, config, ARTWORK_OVERLAY_ID + count, self._stream_metadata))

        if any(isinstance(e, _StreamArtElement) for e in self.image_elements):
            self._start_stream_agent()

    def _start_stream_agent(self):
        """Artwork needs someone fetching it; nothing else does, so the agent
        only runs when osd.json asks for a StreamArtworkDisplay."""
        try:
            from fs42.stream_agent import StreamAgent

            self.stream_agent = StreamAgent()
            self.stream_agent.start()
        except Exception as e:
            _l.warning("Stream artwork is unavailable: %s", e)
            self.stream_agent = None

    def _stream_metadata(self):
        return self.stream_agent.metadata if self.stream_agent is not None else {}

    def _screen_size(self):
        """mpv's window in pixels - what overlay-add positions are measured in."""
        now = time.monotonic()
        if getattr(self, "_screen_checked", 0.0) + 2.0 > now:
            return self._screen
        self._screen_checked = now
        self._screen = getattr(self, "_screen", (CANVAS_W, CANVAS_H))
        try:
            width, height = int(self.mpv.osd_width or 0), int(self.mpv.osd_height or 0)
            if width > 0 and height > 0:
                self._screen = (width, height)
        except Exception:
            pass
        return self._screen

    def tick(self):
        now = time.monotonic()
        dt = now - self._last_tick
        if dt < MIN_REDRAW_INTERVAL:
            return
        self._last_tick = now

        from fs42 import ipc

        status = ipc.get_status() or None
        volume = ipc.pop_volume()

        for element in self.status_elements:
            element.update(dt, status)
        for element in self.volume_elements:
            element.update(dt, volume)
        if self.logo_elements or self.image_elements:
            screen_w, screen_h = self._screen_size()
            for element in self.logo_elements + self.image_elements:
                element.update(dt, status)
                element.draw(screen_w, screen_h)

        self._draw_ass()

    # ------------------------------------------------------ fade from black

    def cover(self):
        """Paint the whole picture black until fade_in() is called."""
        self._fade_start = None
        self._fade_len = 0.0
        self._covered = True
        self._draw_ass()

    def fade_in(self, seconds):
        """Lift the black cover over ``seconds``; the channel banner shows throughout."""
        self._covered = True
        self._fade_start = time.monotonic()
        self._fade_len = max(0.01, float(seconds))
        for element in self.status_elements:
            # Restart the banner's clock so it stays up for the whole fade.
            element.time_since_change = 0.0
            element.hold_for = self._fade_len + 0.5
        self._draw_ass()

    def _fade_part(self):
        if not getattr(self, "_covered", False):
            return None
        if self._fade_start is None:
            opacity = 1.0
        else:
            t = (time.monotonic() - self._fade_start) / self._fade_len
            if t >= 1.0:
                self._covered = False
                return None
            opacity = 1.0 - t * t * (3.0 - 2.0 * t)      # ease in and out
        alpha = 255 - int(round(255 * opacity))
        return (
            "{\\an7\\pos(0,0)\\bord0\\shad0\\1c&H000000&\\1a&H%02X&\\p1}m 0 0 l %d 0 %d %d 0 %d{\\p0}"
            % (alpha, CANVAS_W, CANVAS_W, CANVAS_H, CANVAS_H)
        )

    def _draw_ass(self):
        parts = []
        cover = self._fade_part()
        if cover:
            parts.append(cover)
        for element in self.volume_elements:
            rendered = element.render()
            if rendered:
                parts.append(rendered)
        # Status text last so it sits above the meter, matching upstream's
        # explicit "StatusDisplay on top" draw order.
        aspect = self._window_aspect()
        for element in self.status_elements:
            rendered = element.render(aspect)
            if rendered:
                parts.append(rendered)

        payload = "\n".join(parts)
        if payload == self._last_payload:
            return
        self._last_payload = payload
        try:
            self.mpv.command(
                "osd-overlay",
                ASS_OVERLAY_ID,
                "ass-events",
                payload,
                CANVAS_W,
                CANVAS_H,
                0,
            )
        except Exception as e:
            _l.debug("osd-overlay failed: %s", e)

    def _window_aspect(self):
        """The mpv window's width/height, re-read every couple of seconds."""
        now = time.monotonic()
        if getattr(self, "_aspect_checked", 0.0) + 2.0 > now:
            return getattr(self, "_aspect", CANVAS_W / CANVAS_H)
        self._aspect_checked = now
        try:
            width = float(self.mpv.osd_width or 0)
            height = float(self.mpv.osd_height or 0)
            if width > 0 and height > 0:
                self._aspect = width / height
        except Exception:
            pass
        return getattr(self, "_aspect", CANVAS_W / CANVAS_H)

    def close(self):
        for element in self.logo_elements + self.image_elements:
            element.close()
        if self.stream_agent is not None:
            try:
                self.stream_agent.stop()
            except Exception:
                pass
            self.stream_agent = None
        try:
            self.mpv.command("osd-overlay", ASS_OVERLAY_ID, "none", "", 0, 0, 0)
        except Exception:
            pass
