"""State and uniforms for the assistant-ui voice orb (MIT, see THIRD_PARTY_NOTICES.md)."""
from __future__ import annotations

import math
from dataclasses import astuple, dataclass
from enum import Enum
from functools import lru_cache

import numpy as np

from desktop_app.themes import ORB_VARIANTS as PALETTES


class OrbState(Enum):
    OFFLINE = "offline"
    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    SPEAKING = "speaking"
    DICTATING = "dictating"
    MUTED = "muted"
    ERROR = "error"
    STARTING = "starting up"


RESTING_STATES = frozenset({OrbState.OFFLINE, OrbState.IDLE, OrbState.MUTED, OrbState.ERROR})
WAKE_STATES = frozenset({OrbState.LISTENING, OrbState.THINKING})   # an instant command skips listening
CALM_STATES = RESTING_STATES - {OrbState.ERROR}      # settled into gently; an error shows promptly


@dataclass(frozen=True)
class Look:
    speed: float
    amplitude: float
    glow: float
    brightness: float
    pulse: float
    saturation: float


CONNECTING = Look(0.5, 0.1, 0.45, 0.75, 1, 0.9)
MUTED = Look(0.06, 0.015, 0.08, 0.35, 0, 0.2)
LOOKS = {
    OrbState.OFFLINE: MUTED,
    OrbState.IDLE: Look(0.15, 0.04, 0.15, 0.55, 0, 0.7),
    OrbState.LISTENING: Look(0.4, 0.14, 0.5, 0.85, 0, 1),
    OrbState.THINKING: Look(0.5, 0.1, 0.35, 0.62, 0.6, 0.95),
    OrbState.SPEAKING: Look(1.4, 0.35, 0.9, 1, 0, 1),
    OrbState.DICTATING: Look(0.4, 0.14, 0.5, 0.85, 0.3, 1),
    OrbState.MUTED: MUTED,
    OrbState.ERROR: CONNECTING,
    OrbState.STARTING: CONNECTING,
}


def palette_for(state: OrbState, colour: str) -> str:
    return "error" if state == OrbState.ERROR else colour


def synthetic_speech_level(t: float) -> float:
    """A speech-like envelope when no fresh output level is available."""
    syllables = 0.5 + 0.5 * math.sin(t * 9.0) * math.sin(t * 2.3 + 1.0)
    return 0.25 + 0.55 * syllables


# How fast the light closes on a new state, as the rate of an exponential approach per second.
WAKE_RATE = 30.0     # the first moments after leaving rest: all but there in 100 ms
ACTIVE_RATE = 12.0   # between the states of a conversation
CALM_RATE = 2.2      # settling back to rest
WAKE_S = 0.4         # how long WAKE_RATE applies

# Presentation of the floating desktop orb, on top of the shared parameters.
HELD_SCALE = 1.07    # the light's size while it listens
SWELL = 0.05         # how far the wake swell goes past that
SWELL_S = 0.5
HALOS = {OrbState.LISTENING: 0.6, OrbState.DICTATING: 0.6, OrbState.SPEAKING: 0.5, OrbState.THINKING: 0.42}
BLOOM = 0.45         # how far the wake lifts the halo
BLOOM_S = 0.65
MAX_SCALE = HELD_SCALE + SWELL
_HELD_STATES = frozenset({OrbState.LISTENING, OrbState.DICTATING})
_DONE = 1e9          # the age of a wake that is long over


def _approach(value: float, target: float, rate: float, dt: float) -> float:
    return value + (target - value) * (1.0 - math.exp(-rate * dt))


def _clamp01(value: float) -> float:
    return min(1.0, max(0.0, value))


@dataclass(frozen=True)
class Frame:
    time: float
    phase: float
    amplitude: float
    glow: float
    brightness: float
    pulse: float
    saturation: float


class OrbModel:
    """Ease over elapsed time and integrate speed so state changes never jump phase."""

    def __init__(self):
        self.time = self.phase = self.flash = self.voice = 0.0
        self._ready_age = 1.0
        self.rest()
        self.state = None             # nothing seen yet, so a first listening is not a wake

    def rest(self) -> None:
        """Be at rest, so that a request next is seen as a wake."""
        self.state = OrbState.IDLE
        self._look = LOOKS[OrbState.IDLE]
        self._held = 1.0
        self._halo = 0.0
        self._wake_age = _DONE
        self.end_pop()

    def end_pop(self) -> None:
        self._pop_age = _DONE

    @property
    def blooming(self) -> bool:
        return self._ready_age < 1.0

    @property
    def popping(self) -> bool:
        """Whether the wake's swell or bloom is still running."""
        return self._pop_age < max(SWELL_S, BLOOM_S)

    @property
    def settling(self) -> bool:
        """Whether a resting light is still on its way down from a conversation."""
        return self.scale != 1.0 or self._halo > 0.0 or (
            self.state is not None and self._look.brightness - LOOKS[self.state].brightness > 0.02)

    @property
    def scale(self) -> float:
        """The light's size against its resting size."""
        if self._pop_age >= SWELL_S:
            return self._held
        return self._held + SWELL * math.sin(math.pi * (self._pop_age / SWELL_S) ** 0.8)

    @property
    def halo(self) -> float:
        """Strength of the soft light round the orb, 0 at rest and about 1 at the height of a wake."""
        halo = self._halo * (1 + self._look.pulse * math.sin(self.time * 3.5) * 0.35)
        if self._halo:
            halo += self.voice * 0.15
        if self._pop_age < BLOOM_S:
            halo += BLOOM * math.sin(math.pi * (self._pop_age / BLOOM_S) ** 0.6)
        return halo

    def listener_ready(self, *, still: bool = False) -> None:
        """Replace the connecting pulse with one second of light over idle."""
        self.step(0, OrbState.IDLE, None, still=True)
        if not still:
            self._ready_age = 0.0

    def step(self, dt: float, state: OrbState, level: float | None, *, still: bool = False) -> None:
        target = LOOKS[state]
        self._ready_age = min(1.0, self._ready_age + dt) if state == OrbState.IDLE and not still else 1.0
        woke = self.state in RESTING_STATES and state not in RESTING_STATES and state != OrbState.STARTING
        self.state = state
        held = HELD_SCALE if state in _HELD_STATES else 1.0
        if still or target is MUTED:
            self._look, self._held = target, held
            self._halo = HALOS.get(state, 0.0)
            self._wake_age = _DONE
            self.end_pop()
            self.flash = self.voice = 0.0
            return

        if woke:
            self._wake_age = 0.0
            if state in WAKE_STATES:
                self._pop_age = 0.0
        elif state in RESTING_STATES:
            self.end_pop()
        # The time before the frame a wake is seen on passed at rest, so it moves nothing towards the wake.
        eased = 0.0 if woke else dt
        if state in CALM_STATES:
            rate = CALM_RATE
        else:
            rate = WAKE_RATE if self._wake_age < WAKE_S else ACTIVE_RATE
        self._look = Look(*(_approach(a, b, rate, eased) for a, b in zip(astuple(self._look), astuple(target))))
        self._held = _approach(self._held, held, CALM_RATE if state in CALM_STATES else ACTIVE_RATE, eased)
        if abs(self._held - held) < 0.002:
            self._held = held
        halo = HALOS.get(state, 0.0)
        self._halo = _approach(self._halo, halo, rate, eased)
        if abs(self._halo - halo) < 0.005:
            self._halo = halo
        self.time += dt
        self._wake_age += eased
        self._pop_age += eased
        self.flash = (1 - math.exp(-32 * self._wake_age)) * max(0.0, 1 - self._wake_age / 0.65) ** 2
        if level is None:
            level = synthetic_speech_level(self.time) if state == OrbState.SPEAKING else 0.0
        if state not in (OrbState.LISTENING, OrbState.DICTATING, OrbState.SPEAKING) or not math.isfinite(level):
            level = 0.0
        self.voice = _clamp01(level)
        self.phase += dt * (self._look.speed + self.voice * 0.4)

    def frame(self) -> Frame:
        p = self._look
        # A quick rise and a long, smooth fall, independent of the start-up pulse phase.
        t = self._ready_age
        bloom = (0.35 + 7 * t) * (1 - t) ** 3
        return Frame(self.time, self.phase, p.amplitude + self.voice * 0.12,
                     p.glow + self.voice * 0.2 + self.flash * 0.13 + bloom,
                     p.brightness + self.flash * 0.14 + bloom * 0.74, p.pulse, p.saturation)


def viewport_margin(size: int) -> int:
    """Crop empty canvas around the 0.44-radius orb to fill 80% of the window."""
    return round(size * (0.8 / 0.44 - 1) / 2)


# Software equivalent of orb_shader.FRAG_SRC. The permutation and normalised
# gradients only depend on the lattice point, so cache them outside the hot loop.
def _noise_tables():
    indices = np.arange(578, dtype=np.int32)
    perm = ((indices * 34 + 1) * indices) % 289
    j = indices[:289] % 49
    x = (2 * (j // 7) + 0.5) / 7 - 1
    y = (2 * (j % 7) + 0.5) / 7 - 1
    h = 1 - abs(x) - abs(y)
    x -= (np.floor(x) * 2 + 1) * (h <= 0)
    y -= (np.floor(y) * 2 + 1) * (h <= 0)
    norm = 1.79284291400159 - 0.85373472095314 * (x*x + y*y + h*h)
    return perm, (np.array([x, y, h]) * norm).astype(np.float32)


_PERM, _GRAD = _noise_tables()


def _noise(x, y, z):
    skew = (x + y + z) / 3
    i, j, k = (np.floor(a + skew).astype(np.int32) for a in (x, y, z))
    unskew = ((i + j + k) / 6).astype(np.float32)
    a, b, c = (v - index.astype(np.float32) + unskew for v, index in ((x, i), (y, j), (z, k)))
    gx, gy, gz = a >= b, b >= c, c >= a
    result = np.zeros_like(x)
    for corner, offsets in enumerate((
        (0, 0, 0),
        (gx & ~gz, gy & ~gx, gz & ~gy),
        (gx | ~gz, gy | ~gx, gz | ~gy),
        (1, 1, 1),
    )):
        dx, dy, dz = offsets
        p = _PERM[_PERM[_PERM[k % 289 + dz] + j % 289 + dy] + i % 289 + dx]
        u, v, w = a - dx + corner / 6, b - dy + corner / 6, c - dz + corner / 6
        m = np.maximum(0.6 - (u*u + v*v + w*w), 0)
        m *= m
        result += m*m * (_GRAD[0, p] * u + _GRAD[1, p] * v + _GRAD[2, p] * w)
    return result * 42


def _falloff(start, end, dist):
    t = np.clip((dist - start) / (end - start), 0, 1)
    return 1 - t*t*(3 - 2*t)


@lru_cache(maxsize=4)
def _grid(size):
    axis = (np.arange(size, dtype=np.float32) + 0.5 - size / 2) * (2 / (size + 2 * viewport_margin(size)))
    x, y = np.meshgrid(axis, -axis)
    dist = np.hypot(x, y)
    circle = _falloff(0.432, 0.448, dist)
    inside = circle >= 0.001
    glow = np.exp((0.44 - dist) * 12) * 0.4 * _falloff(0.48, 0.54, dist)
    return x[inside], y[inside], dist[inside] / 0.44, circle, inside, glow


def render(frame: Frame, size: int, colour: str) -> np.ndarray:
    """Straight RGBA after the same source-alpha blend onto transparent black."""
    x, y, r, circle, inside, glow = _grid(size)
    c0, c1, c2 = np.array(PALETTES[colour], dtype=np.float32)[:, :, None]
    t = frame.phase
    n1 = _noise(x * 2, y * 2, t * 0.6) * 0.5 + 0.5
    n2 = _noise(x * 3.5 + 7, y * 3.5 + 7, t * 0.9) * 0.5 + 0.5
    n3 = _noise(x * 1.5 - 3, y * 1.5 - 3, t * 0.4 + 10) * 0.5 + 0.5
    dx = _noise(x * 2 + 5, y * 2 + 5, t * 0.7) * frame.amplitude * 2
    dy = _noise(x * 2 + 15, y * 2 + 15, t * 0.7) * frame.amplitude * 2
    n4 = _noise((x + dx) * 3, (y + dy) * 3, t * 0.5) * 0.5 + 0.5
    col = c0 + (c1 - c0) * n1
    col += (c2 - col) * n2 * 0.5
    col += (c1 * 1.3 - col) * n4 * 0.4
    col += n3**3 * frame.amplitude * 6 * (c1 * 0.7 + 0.3)
    col *= 1 - r*r * 0.4
    col += r**4 * 0.6 * (c0 * 0.5 + 0.5)
    col += np.exp(-((x + 0.15)**2 + (y + 0.18)**2) * 30) * 0.7
    col += np.exp(-np.hypot(x - 0.2, y - 0.25) * 8) * 0.15 * c1
    lum = 0.299 * col[0] + 0.587 * col[1] + 0.114 * col[2]
    col = (lum + (col - lum) * frame.saturation) * frame.brightness
    col *= 1 + frame.pulse * math.sin(frame.time * 3.5) * 0.35
    white = np.maximum(0.84, col.min(axis=0))
    col *= (0.84 + 0.09 * (1 - np.exp(-(white - 0.84) / 0.09))) / white
    alpha = np.where(inside, circle, glow * frame.glow)
    pixels = np.empty((size, size, 4), dtype=np.float32)
    pixels[:, :, 3] = alpha * alpha
    pixels[:, :, :3] = (c0 + c1).T * 0.5 * pixels[:, :, 3:4]
    pixels[inside, :3] = np.clip(col, 0, 1).T * alpha[inside, None]
    return np.rint(pixels * 255).astype(np.uint8)
