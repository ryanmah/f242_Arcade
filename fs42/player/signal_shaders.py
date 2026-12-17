"""The "bad signal" looks as GPU shaders.

Upstream draws the tune-in static and the scrambled-channel effects with
ffmpeg filters (``noise``, ``scroll``, ``geq``) inside mpv.  Those run on the
CPU, one pixel expression at a time - ``geq`` on an HD frame can take a whole
core and still drop frames - and because they need the picture in system
memory they rule out zero-copy hardware decoding.

These are the same looks written as mpv user shaders.  They cost the GPU next
to nothing, animate by themselves (mpv supplies a frame counter), and leave
decoded frames on the graphics card.

Every shader works in "tape pixels": a 640x480 raster laid over the picture
whatever its real resolution, which is what the ffmpeg versions assumed, so
the effects look the same on a DVD rip and a 4K file.

``reception(chaos)`` is the tune-in static; ``scramble(name)`` returns the
shader for one of upstream's ``video_scramble_fx`` names, or None for a name
with no port (a station's own ``station_fx`` filter, say), which the player
then runs on the CPU as before.
"""

HEADER = """//!HOOK MAIN
//!BIND HOOKED
//!DESC FieldStation42 signal: {desc}

// Integer hash (lowbias32): fract(sin()) noise breaks down on real GPUs.
float fs42_rnd(vec2 cell, int salt) {{
    uvec2 c = uvec2(ivec2(floor(cell)) + ivec2(32768));
    uint h = c.x * 1664525u + c.y * 1013904223u + uint(frame) * 2654435761u + uint(salt) * 374761393u;
    h ^= h >> 16u; h *= 0x7feb352du; h ^= h >> 15u; h *= 0x846ca68bu; h ^= h >> 16u;
    return float(h & 0xffffffu) / 16777216.0;
}}

// One value per frame (or per `hold` frames), the same for every pixel.
float fs42_tick(int hold, int salt) {{
    uint h = uint(frame / hold) * 2654435761u + uint(salt) * 374761393u;
    h ^= h >> 16u; h *= 0x7feb352du; h ^= h >> 15u; h *= 0x846ca68bu; h ^= h >> 16u;
    return float(h & 0xffffffu) / 16777216.0;
}}

const vec2 TAPE = vec2({w:.1f}, {h:.1f});
const float TAU = 6.28318530718;

// The picture at tape pixel t (edges repeat, like ffmpeg's p(X,Y)).
vec4 fs42_p(vec2 t) {{
    return HOOKED_tex(clamp(t / TAPE, vec2(0.0), vec2(1.0)));
}}

vec3 fs42_eq(vec3 c, float contrast, float brightness, float saturation) {{
    c = (c - 0.5) * contrast + 0.5 + brightness;
    float y = dot(c, vec3(0.299, 0.587, 0.114));
    return clamp(mix(vec3(y), c, saturation), 0.0, 1.0);
}}

vec4 hook() {{
    vec2 t = HOOKED_pos * TAPE;         // this pixel, in tape pixels
    float N = float(frame);
{body}
}}
"""


def _shader(desc, body, raster=(640, 480)):
    return HEADER.format(desc=desc, body=body.rstrip("\n"), w=raster[0], h=raster[1])


# ------------------------------------------------------------------ reception

RECEPTION_STEPS = 10


def reception_level(chaos) -> int:
    """Quantise 0..1 to a step, so a tune-in needs ten shaders, not hundreds."""
    try:
        chaos = float(chaos)
    except (TypeError, ValueError):
        return 0
    if chaos <= 0.01:
        return 0
    return max(1, min(RECEPTION_STEPS, int(round(chaos * RECEPTION_STEPS))))


def reception(chaos):
    """Static and a rolling picture, as strong as ``chaos`` (0..1).

    Upstream: ``noise=alls=<100*chaos>:allf=t+u, scroll=v=<0.5*chaos>``.
    """
    level = reception_level(chaos)
    if not level:
        return None
    k = level / RECEPTION_STEPS
    return _shader(f"reception {level}/{RECEPTION_STEPS}", f"""
    // Vertical hold slipping: the picture rolls, faster the worse it is.
    vec2 pos = HOOKED_pos;
    pos.y = fract(pos.y + N * {0.012 + 0.06 * k:.4f} + {0.25 * k:.3f} * fs42_tick(3, 7));
    vec4 c = HOOKED_tex(pos);
    // Snow: fresh every frame, some of it coloured (noise on all planes).
    float luma = fs42_rnd(t, 1) - 0.5;
    vec3 chroma = vec3(fs42_rnd(t, 2), fs42_rnd(t, 3), fs42_rnd(t, 4)) - 0.5;
    c.rgb = clamp(c.rgb + luma * {0.55 * k:.3f} + chroma * {0.30 * k:.3f}, 0.0, 1.0);
    return c;
""")


# ------------------------------------------------------------------ scrambles

def _horizontal_line():
    # geq: if(mod(floor(Y/4),2), p(X, Y+20*sin(2*PI*X/W)), p(X,Y)); the
    # scrambler class re-rolls the wavelength W now and then.
    return _shader("horizontal_line", """
    float pick = fs42_tick(10, 1);
    float wave = pick < 0.6 ? 10.0 + 20.0 * fs42_tick(10, 2) : 40.0 + 30.0 * fs42_tick(10, 2);
    if (mod(floor(t.y / 4.0), 2.0) > 0.5)
        t.y += 20.0 * sin(TAU * t.x / wave);
    return fs42_p(t);
""")


def _diagonal_lines():
    # geq: p(X + A*sin(2*PI*Y/20), Y), A re-rolled between 5..15 and 20..40.
    return _shader("diagonal_lines", """
    float pick = fs42_tick(10, 1);
    float amp = pick < 0.6 ? 20.0 + 20.0 * fs42_tick(10, 2) : 5.0 + 10.0 * fs42_tick(10, 2);
    t.x += amp * sin(TAU * t.y / 20.0);
    return fs42_p(t);
""")


def _static_overlay():
    return _shader("static_overlay", """
    if (fs42_rnd(t, 1) > 0.85) {
        float g = 0.5 + 0.5 * fs42_rnd(t, 2);
        return vec4(g, g, g, 1.0);
    }
    if (mod(floor(t.y / 4.0), 2.0) > 0.5)
        t.x += 20.0;
    return fs42_p(t);
""")


def _pixel_block():
    # scale=160:120 then nearest back up, with 30% of pixels knocked to grey.
    return _shader("pixel_block", """
    vec2 block = (floor(t / 4.0) + 0.5) * 4.0;
    if (fs42_rnd(t, 1) > 0.7)
        return vec4(0.5, 0.5, 0.5, 1.0);
    return fs42_p(block);
""")


def _color_inversion():
    # geq: if(mod(floor(Y/B),2), 255-p, p); the class re-rolls B to 8..12.
    return _shader("color_inversion", """
    float band = 8.0 + floor(5.0 * fs42_tick(14, 1));
    vec4 c = fs42_p(t);
    if (mod(floor(t.y / band), 2.0) > 0.5)
        c.rgb = 1.0 - c.rgb;
    return c;
""")


def _severe_noise():
    return _shader("severe_noise", """
    if (fs42_rnd(t, 1) > 0.7)
        return vec4(vec3(fs42_rnd(t, 2) * 0.02), 1.0);
    return fs42_p(t);
""")


def _wavy():
    return _shader("wavy", """
    return fs42_p(vec2(t.x + 15.0 * sin(TAU * t.y / 40.0), t.y + 10.0 * cos(TAU * t.x / 60.0)));
""")


def _random_block():
    # 40% of pixels are taken from somewhere nearby instead.
    return _shader("random_block", """
    if (fs42_rnd(t, 1) > 0.6)
        t += vec2(fs42_rnd(t, 2) * 100.0 - 20.0, fs42_rnd(t, 3) * 70.0 - 20.0);
    return fs42_p(t);
""")


def _chunky_scramble():
    # At 320x240: each colour channel read from its own random spot along the
    # row, up to a fifth of the width away.
    return _shader("chunky_scramble", """
    vec2 q = floor(t) + 0.5;
    float reach = TAPE.x * 0.4;
    float r = fs42_p(vec2(q.x + (fs42_rnd(q, 1) - 0.5) * reach, q.y)).r;
    float g = fs42_p(vec2(q.x + (fs42_rnd(q, 2) - 0.5) * reach, q.y)).g;
    float b = fs42_p(vec2(q.x + (fs42_rnd(q, 3) - 0.5) * reach, q.y)).b;
    return vec4(r, g, b, 1.0);
""", raster=(320, 240))


def _spicy():
    return _shader("spicy", """
    vec2 q = floor(t) + 0.5;
    float r = fs42_p(vec2(q.x + 40.0 * sin(TAU * q.y / 60.0) + 12.0 * sin(TAU * N / 10.0), q.y)).r;
    float g = fs42_p(vec2(q.x + 32.0 * sin(TAU * q.y / 64.0) + 10.0 * sin(TAU * N / 11.0), q.y)).g;
    float b = fs42_p(vec2(q.x + 24.0 * sin(TAU * q.y / 68.0) +  8.0 * sin(TAU * N / 12.0), q.y)).b;
    vec3 c = vec3(r, g, b) + (fs42_rnd(q, 1) - 0.5) * 0.047;
    return vec4(fs42_eq(c, 1.10, -0.04, 2.4), 1.0);
""", raster=(720, 480))


_SAUCE_WARP = """
    float r = fs42_p(vec2(mod(q.x + 80.0 * sin(TAU * q.y / 45.0 + N * 0.40) + 20.0 * sin(TAU * q.y / 13.0 + N * 0.70), TAPE.x), q.y)).r;
    float g = fs42_p(vec2(mod(q.x + 70.0 * sin(TAU * q.y / 48.0 + N * 0.43) + 17.0 * sin(TAU * q.y / 14.0 + N * 0.73), TAPE.x), q.y)).g;
    float b = fs42_p(vec2(mod(q.x + 60.0 * sin(TAU * q.y / 50.0 + N * 0.46) + 13.0 * sin(TAU * q.y / 15.0 + N * 0.76), TAPE.x), q.y)).b;
"""


def _special_sauce():
    return _shader("special_sauce", f"""
    vec2 q = floor(t) + 0.5;
{_SAUCE_WARP}
    vec3 c = vec3(r, g, b) + (fs42_rnd(q, 1) - 0.5) * 0.059;
    return vec4(fs42_eq(c, 1.2, -0.05, 1.2), 1.0);
""", raster=(360, 240))


def _glitchtastic():
    return _shader("glitchtastic", f"""
    vec2 q = floor(t) + 0.5;
    vec3 c;
    if (pow(abs(sin(N * 0.08) * sin(N * 0.11)), 0.15) > 0.7) {{
{_SAUCE_WARP}
        c = vec3(r, g, b);
    }} else if (mod(q.y + N * 4.0, TAPE.y) > TAPE.y - 30.0) {{
        c = 1.0 - fs42_p(q).rgb;
    }} else {{
        c.r = fs42_p(vec2(q.x + 15.0 * sin(TAU * q.y / 45.0 + N * 0.40), q.y)).r;
        c.g = fs42_p(vec2(q.x + 12.0 * sin(TAU * q.y / 48.0 + N * 0.43), q.y)).g;
        c.b = fs42_p(vec2(q.x + 10.0 * sin(TAU * q.y / 50.0 + N * 0.46), q.y)).b;
    }}
    c += (fs42_rnd(q, 1) - 0.5) * 0.059;
    return vec4(fs42_eq(c, 1.2, -0.05, 1.2), 1.0);
""", raster=(360, 240))


_SCRAMBLES = {
    "horizontal_line": _horizontal_line,
    "diagonal_lines": _diagonal_lines,
    "static_overlay": _static_overlay,
    "pixel_block": _pixel_block,
    "color_inversion": _color_inversion,
    "severe_noise": _severe_noise,
    "wavy": _wavy,
    "random_block": _random_block,
    "chunky_scramble": _chunky_scramble,
    "spicy": _spicy,
    "special_sauce": _special_sauce,
    "glitchtastic": _glitchtastic,
}

PORTED = frozenset(_SCRAMBLES)


def scramble(name):
    """The shader for a ``video_scramble_fx`` name, or None if it has no port."""
    builder = _SCRAMBLES.get(name)
    return builder() if builder else None
