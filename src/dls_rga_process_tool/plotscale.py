"""Display-only scaling for the spectrum plot (never touches stored data)."""

from __future__ import annotations

import numpy as np

NOISE_PERCENTILE = 10  # this far down the readings are pure (negative) noise
NOISE_FACTOR = 2.0
MASS_STEPS = (1, 2, 5, 10, 20, 50, 100)
MIN_LABEL_PX = 34  # room for a three-digit mass label


def log_display_range(
    y: np.ndarray, fixed_min: float | None = None
) -> tuple[float, float, float]:
    """(bottom, top, cut) for a log plot, bottom/top as log10 decades.

    Readings at or below `cut` are drawn as nothing, which gives the gaps
    between peaks that EasyView shows. Auto: `cut` is NOISE_FACTOR x the size
    of the NOISE_PERCENTILE reading (zero-centred noise, so that is the
    noise spread) and the axis starts at the decade below it. Fixed: everything
    below 10**fixed_min is cut.
    """
    pos = y[y > 0]
    top = float(np.ceil(np.log10(pos.max()))) if pos.size else -6.0
    if fixed_min is not None:
        return fixed_min, top, 10.0**fixed_min
    if y.size == 0:
        return -12.0, top, 1e-12
    noise = abs(float(np.percentile(y, NOISE_PERCENTILE))) * NOISE_FACTOR
    if noise <= 0:
        noise = float(pos.min()) if pos.size else 1e-12
    bottom = float(np.floor(np.log10(noise)))
    return bottom, max(top, bottom + 1), noise


def mass_tick_spacing(span: float, pixels: float) -> tuple[float, float]:
    """(major, minor) AMU spacing so labels never overlap at this width."""
    major = next(
        (m for m in MASS_STEPS if pixels * m / max(span, 1e-9) >= MIN_LABEL_PX),
        MASS_STEPS[-1],
    )
    minor = 1.0 if major <= 10 else major / 5
    return float(major), minor
