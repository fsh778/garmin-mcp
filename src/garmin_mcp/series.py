"""Per-sample activity data: parse Garmin's /details response, resample it, analyse it.

Pure functions, no I/O. Garmin records at irregular intervals ("smart recording"), so
everything is first put on a 1-second grid: each sample's value is held until the next
sample (for at most MAX_HOLD_S seconds). Averages and rolling windows on that grid are
therefore weighted by time, not by sample count.
"""

from __future__ import annotations

import math
from typing import Dict, List, Optional, Sequence

Series = Dict[str, List[Optional[float]]]

MAX_HOLD_S = 10  # a gap longer than this between samples counts as missing data
NICE_STEPS = (1, 2, 5, 10, 15, 20, 30, 60, 120, 300, 600, 900, 1800, 3600)
PEAK_WINDOWS = (("5s", 5), ("1m", 60), ("5m", 300), ("20m", 1200))
WARMUP_S = 600  # HR drift ignores the first 10 minutes

# Garmin metric key -> our name, in order of preference per name.
_TIME_KEYS = ("sumDuration", "sumElapsedDuration")
_KEYS = {
    "hr": ("directHeartRate",),
    "power_w": ("directPower",),
    "speed_mps": ("directSpeed", "directEnhancedSpeed"),
    "elev_m": ("directElevation", "directEnhancedElevation"),
    "dist_m": ("sumDistance",),
}
# Steps per minute for running (directRunCadence is per leg), rpm for cycling.
_CADENCE_KEYS = (("directDoubleCadence", 1), ("directRunCadence", 2), ("directBikeCadence", 1))

# Requested metric -> output column (the 1-second grid holds the base series).
METRICS = {
    "hr": "hr",
    "power": "power_w",
    "pace": "pace_s_per_km",
    "speed": "speed_kmh",
    "cadence": "cadence",
    "elev": "elev_m",
    "dist": "dist_m",
}
_DECIMALS = {"hr": 0, "power_w": 0, "pace_s_per_km": 0, "speed_kmh": 1, "cadence": 0,
             "elev_m": 1, "dist_m": 0}


class SeriesError(ValueError):
    """The response did not have the expected shape."""


# -- parsing ------------------------------------------------------------------

def _num(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or math.isnan(value):
        return None
    return float(value)


def parse_details(raw) -> Series:
    """Turn a /details response into {"t_s": [...], "hr": [...], ...} (raw samples)."""
    if not isinstance(raw, dict):
        raise SeriesError("details response is not an object")
    descriptors = raw.get("metricDescriptors")
    rows = raw.get("activityDetailMetrics")
    if not isinstance(descriptors, list) or not isinstance(rows, list):
        raise SeriesError("details response has no metricDescriptors/activityDetailMetrics")
    index = {d.get("key"): d.get("metricsIndex") for d in descriptors if isinstance(d, dict)}

    def column(key, scale=1.0):
        i = index.get(key)
        if not isinstance(i, int):
            return None
        out = []
        for row in rows:
            metrics = row.get("metrics") if isinstance(row, dict) else None
            v = _num(metrics[i]) if isinstance(metrics, list) and i < len(metrics) else None
            out.append(None if v is None else v * scale)
        return out

    t = next((c for c in (column(k) for k in _TIME_KEYS) if c is not None), None)
    if t is None:
        stamps = column("directTimestamp")  # milliseconds since epoch
        first = next((s for s in stamps or [] if s is not None), None)
        if first is None:
            raise SeriesError("details response has no time axis")
        t = [None if s is None else (s - first) / 1000.0 for s in stamps]

    series: Series = {"t_s": t}
    for name, keys in _KEYS.items():
        col = next((c for c in (column(k) for k in keys) if c is not None), None)
        if col is not None:
            series[name] = col
    for key, scale in _CADENCE_KEYS:
        col = column(key, scale)
        if col is not None and any(v for v in col):
            series["cadence"] = col
            break
    if "hr" in series:  # 0 bpm means "no reading"
        series["hr"] = [v if v and v > 0 else None for v in series["hr"]]

    # Keep only samples with a time, in time order.
    keep = sorted((i for i, v in enumerate(t) if v is not None), key=lambda i: t[i])
    return {name: [col[i] for i in keep] for name, col in series.items()}


def missing_share(series: Series) -> Dict[str, float]:
    """Fraction of raw samples without a value, per metric."""
    n = len(series.get("t_s", []))
    if not n:
        return {}
    return {name: round(sum(v is None for v in col) / n, 3)
            for name, col in series.items() if name != "t_s"}


def window(series: Series, start_s: Optional[float], end_s: Optional[float]) -> Series:
    """Keep samples with start_s <= t < end_s; times are shifted to stay absolute."""
    t = series["t_s"]
    keep = [i for i, v in enumerate(t)
            if (start_s is None or v >= start_s) and (end_s is None or v < end_s)]
    return {name: [col[i] for i in keep] for name, col in series.items()}


# -- 1-second grid --------------------------------------------------------------

def to_grid(series: Series) -> Series:
    """Hold each sample's value for up to MAX_HOLD_S s, giving one value per second."""
    t = series["t_s"]
    if not t:
        return {name: [] for name in series}
    t0 = int(math.floor(t[0]))
    n = int(math.floor(t[-1])) - t0 + 1
    grid: Series = {"t_s": [float(t0 + s) for s in range(n)]}
    for name, col in series.items():
        if name == "t_s":
            continue
        out: List[Optional[float]] = [None] * n
        for i, v in enumerate(col):
            if v is None:
                continue
            start = int(math.floor(t[i])) - t0
            nxt = int(math.floor(t[i + 1])) - t0 if i + 1 < len(t) else start + 1
            stop = min(max(nxt, start + 1), start + MAX_HOLD_S, n)
            for s in range(start, stop):
                out[s] = v
        grid[name] = out
    return grid


def derive(grid: Series) -> Series:
    """Add pace and km/h from speed. Pace is None when standing still."""
    speed = grid.get("speed_mps")
    if speed is not None:
        grid["speed_kmh"] = [None if v is None else v * 3.6 for v in speed]
        grid["pace_s_per_km"] = [1000.0 / v if v and v > 0.5 else None for v in speed]
    return grid


def nice_step(span_s: float, max_points: int) -> int:
    need = max(1.0, span_s / max_points)
    return next((s for s in NICE_STEPS if s >= need), int(math.ceil(need)))


def resample(grid: Series, columns: Sequence[str], step_s: int) -> List[list]:
    """Mean per step_s bucket (None-aware) -> rows of [t_s, *columns]."""
    t = grid["t_s"]
    rows = []
    for start in range(0, len(t), step_s):
        row: list = [int(t[start])]
        for name in columns:
            vals = [v for v in grid[name][start:start + step_s] if v is not None]
            if not vals:
                row.append(None)
                continue
            if name == "pace_s_per_km":  # average speed, not pace
                speeds = [1000.0 / v for v in vals]
                mean = 1000.0 / (sum(speeds) / len(speeds))
            else:
                mean = sum(vals) / len(vals)
            row.append(_round(mean, _DECIMALS.get(name, 1)))
        rows.append(row)
    return rows


def _round(value: float, decimals: int):
    return int(round(value)) if decimals == 0 else round(value, decimals)


# -- analysis -------------------------------------------------------------------

def _mean(values) -> Optional[float]:
    vals = [v for v in values if v is not None]
    return sum(vals) / len(vals) if vals else None


def rolling_means(values: Sequence[Optional[float]], width: int) -> List[float]:
    """Means of every full window of `width` seconds that has no missing value."""
    out, total, missing = [], 0.0, 0
    for i, v in enumerate(values):
        if v is None:
            missing += 1
        else:
            total += v
        if i >= width:
            old = values[i - width]
            if old is None:
                missing -= 1
            else:
                total -= old
        if i >= width - 1 and missing == 0:
            out.append(total / width)
    return out


def peaks(values: Sequence[Optional[float]]) -> Dict[str, float]:
    out = {}
    for label, width in PEAK_WINDOWS:
        means = rolling_means(values, width)
        if means:
            out[label] = max(means)
    return out


def normalized_power(power: Sequence[Optional[float]]) -> Optional[float]:
    means = rolling_means(power, 30)
    if not means:
        return None
    return (sum(m ** 4 for m in means) / len(means)) ** 0.25


def decoupling(output: Sequence[Optional[float]], hr: Sequence[Optional[float]]) -> Optional[float]:
    """Output:HR ratio, first half vs second half, in % (positive = HR rose relative to output)."""
    pairs = [(o, h) for o, h in zip(output, hr) if o is not None and h is not None and o > 0]
    if len(pairs) < 600:  # need at least 10 minutes
        return None
    half = len(pairs) // 2

    def ratio(part):
        return sum(o for o, _ in part) / sum(h for _, h in part)

    first, second = ratio(pairs[:half]), ratio(pairs[half:])
    return (first - second) / first * 100


def hr_drift(t: Sequence[float], hr: Sequence[Optional[float]]) -> Optional[float]:
    """Slope of a straight-line fit of HR over time, in bpm per hour, after the warm-up."""
    pts = [(x, y) for x, y in zip(t, hr) if y is not None and x - t[0] >= WARMUP_S]
    if len(pts) < 600:
        return None
    n = len(pts)
    mx = sum(x for x, _ in pts) / n
    my = sum(y for _, y in pts) / n
    sxx = sum((x - mx) ** 2 for x, _ in pts)
    if not sxx:
        return None
    slope = sum((x - mx) * (y - my) for x, y in pts) / sxx
    return slope * 3600


def analyse(grid: Series) -> dict:
    """Summary metrics computed on the full 1-second grid."""
    t = grid["t_s"]
    out: dict = {"duration_s": len(t)}
    averages = {}
    for name in ("hr", "power_w", "cadence"):
        if name in grid:
            m = _mean(grid[name])
            if m is not None:
                averages[name] = _round(m, 0)
    if "speed_mps" in grid:
        m = _mean(grid["speed_mps"])
        if m:
            averages["speed_kmh"] = round(m * 3.6, 1)
            averages["pace_s_per_km"] = _round(1000 / m, 0)
    if "hr" in grid:
        hr_max = max((v for v in grid["hr"] if v is not None), default=None)
        if hr_max is not None:
            out["max_hr"] = _round(hr_max, 0)
    out["avg"] = averages

    if "power_w" in grid:
        p = peaks(grid["power_w"])
        if p:
            out["peak_power_w"] = {k: _round(v, 0) for k, v in p.items()}
        np_ = normalized_power(grid["power_w"])
        if np_ is not None:
            out["normalized_power_w"] = _round(np_, 0)
    if "speed_mps" in grid:
        p = peaks(grid["speed_mps"])
        if p:
            out["best_pace_s_per_km"] = {k: _round(1000 / v, 0) for k, v in p.items() if v > 0}

    if "hr" in grid:
        basis = "power_w" if "power_w" in grid and _mean(grid["power_w"]) else "speed_mps"
        if basis in grid:
            d = decoupling(grid[basis], grid["hr"])
            if d is not None:
                out["decoupling_pct"] = round(d, 1)
                out["decoupling_basis"] = "power:hr" if basis == "power_w" else "speed:hr"
        drift = hr_drift(t, grid["hr"])
        if drift is not None:
            out["hr_drift_bpm_per_h_after_10min"] = round(drift, 1)
    return out
