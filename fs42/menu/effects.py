"""The menu's copy of the CRT effect: scanlines and noise on a layer above
the pages.  Same numbers as the player's shader (``fs42.video_effects``)."""

import os
import random

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QImage, QPainter, QPixmap
from PySide6.QtWidgets import QWidget

from fs42 import video_effects

NOISE_TILE = 256
NOISE_FPS = 12


class EffectsOverlay(QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.NoFocus)
        self.values = video_effects.load()
        self._lines = None
        self._noise = []
        self._noise_index = 0
        self._offset = (0, 0)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.apply(self.values)

    def apply(self, values):
        """Show these settings now (they need not be saved)."""
        self.values = video_effects.clean(values)
        self._lines = None
        self._noise = []
        if self.values["noise_opacity"] > 0:
            self.timer.start(int(1000 / NOISE_FPS))
        else:
            self.timer.stop()
        self.update()

    # ------------------------------------------------------------ tiles

    def _line_tile(self):
        """One period of the line pattern, from the same profile as the shader."""
        if self._lines is None:
            opacity = self.values["scanline_opacity"]
            profile = [int(max(0.0, min(1.0, d)) * opacity * 255) for d in video_effects.line_profile(self.values)]
            n = len(profile)
            pattern = self.values["scanline_pattern"]
            if pattern == "horizontal":
                w, h = 8, n
                alpha = bytes(profile[y] for y in range(h) for _ in range(w))
            elif pattern == "vertical":
                w, h = n, 8
                alpha = bytes(profile) * h
            else:
                w = h = n
                alpha = bytes(max(profile[y], profile[x]) for y in range(h) for x in range(w))
            self._lines = _pixmap(bytes(len(alpha)), alpha, w, h)
        return self._lines

    def _noise_tile(self):
        if not self._noise:
            grain = max(1, self.values["noise_grain"])
            cells = NOISE_TILE // grain
            strength = self.values["noise_opacity"]
            # Light and dark speckle, like the shader's (n - 0.5): white
            # where the sample is above the middle, black below, with the
            # alpha growing with the distance from the middle.  One random
            # byte per cell, mapped through two 256-entry tables.
            light_of = bytes(255 if v > 127 else 0 for v in range(256))
            alpha_of = bytes(int(abs(v / 255.0 - 0.5) * 2 * strength * 255) for v in range(256))
            for _ in range(4):
                samples = os.urandom(cells * cells)
                pixmap = _pixmap(samples.translate(light_of), samples.translate(alpha_of), cells, cells)
                if grain > 1:
                    pixmap = pixmap.scaled(NOISE_TILE, NOISE_TILE, Qt.IgnoreAspectRatio, Qt.FastTransformation)
                self._noise.append(pixmap)
        return self._noise

    def _tick(self):
        self._noise_index = (self._noise_index + 1) % 4
        self._offset = (random.randrange(NOISE_TILE), random.randrange(NOISE_TILE))
        self.update()

    # ------------------------------------------------------------ paint

    def paintEvent(self, event):
        v = self.values
        if v["scanline_opacity"] <= 0 and v["noise_opacity"] <= 0:
            return
        painter = QPainter(self)
        if v["scanline_opacity"] > 0:
            painter.drawTiledPixmap(self.rect(), self._line_tile())
        if v["noise_opacity"] > 0:
            tiles = self._noise_tile()
            painter.drawTiledPixmap(self.rect(), tiles[self._noise_index], QPoint(*self._offset))
        painter.end()


def _pixmap(grey: bytes, alpha: bytes, width: int, height: int) -> QPixmap:
    """A pixmap from one grey byte and one alpha byte per pixel.

    Plain bytes and slice assignment: this used to be the only thing in the
    whole app that needed numpy, at 40MB of download and a tenth of a second
    every time the menu opened.
    """
    bgra = bytearray(width * height * 4)
    bgra[0::4] = grey
    bgra[1::4] = grey
    bgra[2::4] = grey
    bgra[3::4] = alpha
    # QImage borrows the buffer rather than copying it, so ``pixels`` has to
    # stay alive until the copy below has been taken.
    pixels = bytes(bgra)
    image = QImage(pixels, width, height, width * 4, QImage.Format_ARGB32)
    pixmap = QPixmap.fromImage(image.copy())
    del image
    return pixmap
