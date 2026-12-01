"""Density ratio, latitude-band baseline, and rolling z-score (Part 2 · Detect).

A region is flagged only when today's ratio is low **and** the drop is unusual
for that region. The rules live here so the Detector Lambda, the API, and the
tests share one definition.

## The baseline

"Expected" profiles are how many level-2 profiles a provider should deliver
inside one box on one day. The baseline has two parts, and only the second
one is fitted to the day being scored:

1. **Shape** — :data:`RAW_BAND_SHAPE` is the relative density of profiles per
   unit area in each latitude band. It follows from the constellations'
   orbits: PlanetIQ and Spire fly near-polar, sun-synchronous planes, so
   occultations pile up per unit area toward the poles, while COSMIC-2 flies
   at 24° inclination and delivers nothing beyond roughly 45° of latitude.
   The weights are an orbital-geometry approximation, not a measured
   climatology; replace them with per-band medians once a year of DailyCounts
   exists. :func:`band_density_weights` normalises them so that the
   area-weighted mean weight is exactly 1, which keeps the absolute level in
   :data:`NOMINAL_DAILY_PROFILES` meaningful.
2. **Daily scale** — :func:`daily_scale` fits one multiplier per provider per
   day from the *control* regions' observed counts. This is what makes a
   control region score about 1.0 whatever the constellation's real yield was
   that day, and it is why a provider-wide outage scales every region down
   together instead of flagging the hotspots. :data:`NOMINAL_DAILY_PROFILES`
   is only the fallback for a day with no usable control counts.

A ratio of 1.0 is a normal day. Thresholds below are placeholders to tune on
real October 2026 counts.
"""

import math
from collections.abc import Sequence

# Matches ``gnssiw.regions.EARTH_RADIUS_KM``; the two are checked in the tests.
EARTH_RADIUS_KM = 6371.0
EARTH_AREA_KM2 = 4.0 * math.pi * EARTH_RADIUS_KM**2

# Latitude-band edges in degrees of |latitude|. A region is placed in the band
# that holds the centre of its box.
BAND_EDGES: tuple[float, ...] = (0.0, 15.0, 30.0, 45.0, 60.0, 75.0, 90.0)

# Relative profiles-per-unit-area in each band of ``BAND_EDGES``, before
# normalisation. A 0 means the constellation does not reach that band.
RAW_BAND_SHAPE: dict[str, tuple[float, ...]] = {
    # Near-polar, sun-synchronous: mild increase toward the poles.
    "planetiq": (0.85, 0.90, 1.00, 1.10, 1.25, 1.30),
    "spire": (0.85, 0.90, 1.00, 1.10, 1.25, 1.30),
    # 24° inclination: tropics and low mid-latitudes only.
    "cosmic2": (1.00, 0.95, 0.80, 0.00, 0.00, 0.00),
}

# Nominal global level-2 yield per day, used only when a day has no control
# counts to fit ``daily_scale`` with. Order-of-magnitude figures for the 2026
# NRT streams; the fitted scale absorbs the error on any normal day.
NOMINAL_DAILY_PROFILES: dict[str, int] = {
    "planetiq": 20_000,
    "spire": 20_000,
    "cosmic2": 4_000,
}

# Trailing window passed to ``rolling_zscore``, excluding today.
SUGGESTED_WINDOW_DAYS = 30
# Fewer history points than this and the z-score is undefined.
MIN_HISTORY_DAYS = 7

# Flag when the ratio is strictly below this AND the z-score is at or below
# ``Z_FLAG``. A ratio of 1.0 is a normal day.
RATIO_FLAG = 0.5
Z_FLAG = -2.0


def density_ratio(count: int, expected: float) -> float:
    """Profiles received divided by profiles expected. 1.0 is a normal day."""
    if isinstance(count, bool) or not isinstance(count, int):
        raise ValueError("count must be an integer")
    if count < 0:
        raise ValueError("count must be >= 0")
    if expected <= 0:
        raise ValueError("expected must be > 0")
    return count / expected


def band_index(lat: float) -> int:
    """Index into :data:`BAND_EDGES` of the band holding ``lat``."""
    if not -90.0 <= lat <= 90.0:
        raise ValueError("latitude must be between -90 and 90")
    magnitude = abs(lat)
    for index in range(len(BAND_EDGES) - 1):
        if magnitude < BAND_EDGES[index + 1]:
            return index
    return len(BAND_EDGES) - 2


def band_area_fraction(index: int) -> float:
    """Share of the Earth's surface in band ``index`` (both hemispheres)."""
    if not 0 <= index < len(BAND_EDGES) - 1:
        raise ValueError(f"band index out of range: {index}")
    lower = math.sin(math.radians(BAND_EDGES[index]))
    upper = math.sin(math.radians(BAND_EDGES[index + 1]))
    return upper - lower


def band_density_weights(provider: str) -> tuple[float, ...]:
    """Band weights normalised so the area-weighted mean weight is 1.0.

    Normalising keeps ``NOMINAL_DAILY_PROFILES`` honest: a provider's weights
    redistribute its daily total across the bands without inventing or losing
    profiles.
    """
    try:
        shape = RAW_BAND_SHAPE[provider]
    except KeyError as exc:
        raise ValueError(f"unknown provider: {provider!r}") from exc
    mean = sum(weight * band_area_fraction(index) for index, weight in enumerate(shape))
    if mean <= 0:
        raise ValueError(f"band shape for {provider!r} is empty")
    return tuple(weight / mean for weight in shape)


def global_mean_rate(provider: str, daily_profiles: float | None = None) -> float:
    """Profiles per 10,000 km² per day, averaged over the whole Earth."""
    if daily_profiles is None:
        try:
            daily_profiles = NOMINAL_DAILY_PROFILES[provider]
        except KeyError as exc:
            raise ValueError(f"unknown provider: {provider!r}") from exc
    if daily_profiles <= 0:
        raise ValueError("daily_profiles must be > 0")
    return daily_profiles / EARTH_AREA_KM2 * 10_000.0


def baseline_rate(
    provider: str,
    center_lat: float | None = None,
    *,
    daily_profiles: float | None = None,
) -> float:
    """Latitude-band rate in profiles per 10,000 km² per day.

    ``center_lat`` is the centre latitude of the region's box. Returns the
    provider's global mean rate when it is omitted, and ``0.0`` when the
    provider's orbit does not reach that band (COSMIC-2 above 45°).
    """
    rate = global_mean_rate(provider, daily_profiles)
    if center_lat is None:
        return rate
    return rate * band_density_weights(provider)[band_index(center_lat)]


def expected_profiles(
    provider: str,
    area_km2: float,
    rate_per_10k_km2: float | None = None,
    *,
    center_lat: float | None = None,
    scale: float = 1.0,
    daily_profiles: float | None = None,
) -> float:
    """Expected profile count for one region, provider, and day.

    ``scale`` is the fitted multiplier from :func:`daily_scale`. The result is
    ``0.0`` when the provider does not cover the region's latitude band, and
    callers must skip those rows instead of dividing by them.
    """
    if area_km2 <= 0:
        raise ValueError("area_km2 must be > 0")
    if scale <= 0:
        raise ValueError("scale must be > 0")
    if rate_per_10k_km2 is None:
        rate_per_10k_km2 = baseline_rate(provider, center_lat, daily_profiles=daily_profiles)
    elif rate_per_10k_km2 <= 0:
        raise ValueError("rate must be > 0")
    return rate_per_10k_km2 * scale * (area_km2 / 10_000.0)


def daily_scale(reference: Sequence[tuple[float, float]]) -> float | None:
    """Fit one multiplier for a provider and day from reference regions.

    ``reference`` is ``(nominal_expected, observed_count)`` for each control
    region that reported that day. The result rescales the whole baseline so
    the controls sit near 1.0, which is what keeps a quiet day quiet and a
    provider-wide outage from looking like interference in one box.

    Returns ``None`` when the fit is not usable — no reference rows, no
    nominal expectation, or the controls themselves reported nothing. Callers
    fall back to the nominal level (scale 1.0) and should treat that day's
    ratios as weaker evidence.
    """
    total_expected = sum(expected for expected, _ in reference)
    total_count = sum(count for _, count in reference)
    if not reference or total_expected <= 0 or total_count <= 0:
        return None
    return total_count / total_expected


def quiet_history(ratios: Sequence[float], *, ratio_max: float = RATIO_FLAG) -> list[float]:
    """The trailing days that look like normal days, oldest first.

    A multi-week jamming event otherwise poisons its own baseline: after three
    weeks the trailing window is mostly low ratios, the mean falls toward the
    event, and the z-score decays to about zero while the interference is
    still going on. Scoring against the quiet days only keeps the drop
    significant for as long as the window still holds
    :data:`MIN_HISTORY_DAYS` normal days.

    The limit is real and worth saying out loud: once an event is longer than
    the window minus seven days, no normal day is left to compare with and
    ``rolling_zscore`` returns ``None``, which does not flag. Widening
    ``Z_WINDOW_DAYS`` (the window reaching back before the event) is the lever
    for that; ``drop_streak`` and the ratio still carry the evidence.
    """
    return [ratio for ratio in ratios if ratio >= ratio_max]


def rolling_zscore(today_ratio: float, history: list[float]) -> float | None:
    """Sample z-score of ``today_ratio`` against a trailing window.

    ``history`` is prior days only (do not include today). Returns ``None``
    when the window is shorter than :data:`MIN_HISTORY_DAYS`, and when the
    window has zero variance but today differs from it — a z-score is
    undefined if every recent day was identical and today is not. Returns
    ``0.0`` when today equals a zero-variance window.
    """
    if len(history) < MIN_HISTORY_DAYS:
        return None
    count = len(history)
    mean = sum(history) / count
    variance = sum((value - mean) ** 2 for value in history) / (count - 1)
    if variance == 0:
        return 0.0 if today_ratio == mean else None
    return (today_ratio - mean) / variance**0.5


def is_flagged(
    ratio: float,
    z_score: float | None,
    *,
    ratio_max: float = RATIO_FLAG,
    z_max: float = Z_FLAG,
) -> bool:
    """True when the drop is both large and unusual.

    A missing z-score does not flag. Backfilling October therefore needs a
    prior window (start the job in September, or accept that the first
    ``MIN_HISTORY_DAYS`` cannot flag).
    """
    if z_score is None:
        return False
    return ratio < ratio_max and z_score <= z_max


def drop_streak(ratios: Sequence[float], *, ratio_max: float = RATIO_FLAG) -> int:
    """Consecutive days, ending with the newest value, whose ratio is low.

    ``ratios`` is oldest first and includes today. This is the ``streakDays``
    the Cross-checker needs for its two-day rule, and it uses the ratio alone
    so the first week of a backfill still has a usable streak even though its
    z-score is undefined.
    """
    streak = 0
    for ratio in reversed(ratios):
        if ratio >= ratio_max:
            break
        streak += 1
    return streak
