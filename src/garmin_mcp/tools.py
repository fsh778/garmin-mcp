"""The tools Claude can call. To add one, copy a function below and change the path.

Endpoint paths follow Garmin's official client:
https://github.com/garmin/connect-personal-api-python (src/garmin_personal_api/client.py)
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from . import series
from .garmin import GarminError
from .registry import Param, ToolInputError, tool

MAX_RANGE_DAYS = 31
MAX_CHART_SIZE = 20_000  # samples Garmin may return per activity (5.5 h at 1 per second)


# -- shared parameters and helpers --------------------------------------------

def _check_range(args: dict) -> None:
    """Fill in default dates (last 7 days) and keep ranges small."""
    end = args.get("end_date") or dt.date.today()
    start = args.get("start_date") or end - dt.timedelta(days=6)
    if start > end:
        raise ToolInputError("start_date must be on or before end_date.")
    if (end - start).days + 1 > MAX_RANGE_DAYS:
        raise ToolInputError(f"Ask for at most {MAX_RANGE_DAYS} days at a time.")
    args["start_date"], args["end_date"] = start.isoformat(), end.isoformat()


DATE_RANGE = {
    "start_date": Param("date", "First day. Default: 6 days before end_date"),
    "end_date": Param("date", "Last day, inclusive. Default: today"),
}


def compact(value: Any) -> Any:
    """Drop null/empty fields recursively so responses use less of Claude's context."""
    if isinstance(value, dict):
        out = {k: compact(v) for k, v in value.items()}
        return {k: v for k, v in out.items() if v not in (None, "", [], {})}
    if isinstance(value, list):
        return [compact(v) for v in value]
    return value


# -- activities ---------------------------------------------------------------

_ACTIVITY_FIELDS = {
    "activityId": "id",
    "activityName": "name",
    "startTimeLocal": "start",
    "averageHR": "avg_hr",
    "maxHR": "max_hr",
    "aerobicTrainingEffect": "aerobic_te",
    "anaerobicTrainingEffect": "anaerobic_te",
    "activityTrainingLoad": "training_load",
    "avgPower": "avg_power_w",
    "normPower": "norm_power_w",
    "elevationGain": "elevation_gain_m",
    "calories": "calories",
}


def _summarise_activity(activity: dict) -> dict:
    out = {short: activity[key] for key, short in _ACTIVITY_FIELDS.items() if activity.get(key) is not None}
    activity_type = activity.get("activityType")
    if isinstance(activity_type, dict) and activity_type.get("typeKey"):
        out["type"] = activity_type["typeKey"]
    if isinstance(activity.get("duration"), (int, float)):
        out["duration_min"] = round(activity["duration"] / 60, 1)
    if isinstance(activity.get("distance"), (int, float)) and activity["distance"] > 0:
        out["distance_km"] = round(activity["distance"] / 1000, 2)
    # If Garmin's field names ever change, fall back to the full record.
    return out if "id" in out else compact(activity)


def _check_activity_range(args: dict) -> None:
    if args.get("start_date") or args.get("end_date"):
        end = args.get("end_date") or dt.date.today()
        start = args.get("start_date") or end - dt.timedelta(days=27)
        if start > end:
            raise ToolInputError("start_date must be on or before end_date.")
        args["start_date"], args["end_date"] = start.isoformat(), end.isoformat()


@tool(
    "List recent activities (runs, rides, swims, strength, ...), newest first, as short "
    "summaries: type, start time, duration, distance, heart rate, training effect and load.",
    params={
        "start_date": Param("date", "Only activities on or after this day"),
        "end_date": Param("date", "Only activities on or before this day"),
        "limit": Param("integer", "How many activities to return", default=20, minimum=1, maximum=100),
        "activity_type": Param("string", "Filter by type key, e.g. running, cycling, lap_swimming",
                               pattern=r"[a-z_]{1,40}"),
    },
    validate=_check_activity_range,
)
def list_activities(garmin, start_date, end_date, limit, activity_type):
    params = {"start": 0, "limit": limit}
    if start_date:
        params["startDate"] = start_date
    if end_date:
        params["endDate"] = end_date
    if activity_type:
        params["activityType"] = activity_type
    result = garmin.get("/activitylist-service/activities/search/activities", params)
    if isinstance(result, dict):  # tolerate a wrapped list
        result = next((v for v in result.values() if isinstance(v, list)), [])
    return [_summarise_activity(a) for a in result or [] if isinstance(a, dict)]


@tool(
    "Full details of one activity (totals, averages, heart rate zones, power, ...). "
    "Get the id from list_activities. For heart rate, power, pace etc. over time use "
    "get_activity_timeseries.",
    params={"activity_id": Param("string", "Activity id", required=True, pattern=r"[0-9]{1,20}")},
)
def get_activity(garmin, activity_id):
    return compact(garmin.get(f"/activity-service/activity/{activity_id}"))


_METRIC_NAMES = "|".join(series.METRICS)


def _check_window(args: dict) -> None:
    start, end = args.get("start_s"), args.get("end_s")
    if start is not None and end is not None and start >= end:
        raise ToolInputError("start_s must be less than end_s.")


@tool(
    "Heart rate, power, pace, speed, cadence, elevation and distance over time for one "
    "activity, averaged into equal time steps (columns + rows, t_s = seconds of timer time "
    "since the start). Also returns a summary computed from the full-resolution data: "
    "averages, peak power and best pace over 5s/1m/5m/20m, normalized power, aerobic "
    "decoupling and HR drift. Use start_s/end_s to zoom into an interval at finer resolution.",
    params={
        "activity_id": Param("string", "Activity id from list_activities", required=True,
                             pattern=r"[0-9]{1,20}"),
        "metrics": Param("string", f"Comma-separated, any of: {', '.join(series.METRICS)}",
                         default="hr,power,pace",
                         pattern=rf"(?:{_METRIC_NAMES})(?:,(?:{_METRIC_NAMES}))*"),
        "max_points": Param("integer", "Most rows to return; the time step is chosen to fit",
                            default=300, minimum=20, maximum=2000),
        "start_s": Param("integer", "Only from this many seconds after the start", minimum=0),
        "end_s": Param("integer", "Only up to this many seconds after the start", minimum=1),
    },
    validate=_check_window,
)
def get_activity_timeseries(garmin, activity_id, metrics, max_points, start_s, end_s):
    raw = garmin.get(f"/activity-service/activity/{activity_id}/details",
                     {"maxChartSize": MAX_CHART_SIZE, "maxPolylineSize": 0})
    try:
        samples = series.parse_details(raw)
    except series.SeriesError as error:
        raise GarminError(f"Garmin has no time series for activity {activity_id} ({error}).") from None
    samples = series.window(samples, start_s, end_s)
    if not samples["t_s"]:
        raise ToolInputError("No samples in that time window.")
    missing = series.missing_share(samples)
    grid = series.derive(series.to_grid(samples))

    wanted = list(dict.fromkeys(metrics.split(",")))
    columns = [series.METRICS[m] for m in wanted if series.METRICS[m] in grid]
    unavailable = [m for m in wanted if series.METRICS[m] not in grid]
    step = series.nice_step(len(grid["t_s"]), max_points)
    out = {
        "activity_id": activity_id,
        "step_s": step,
        "columns": ["t_s"] + columns,
        "rows": series.resample(grid, columns, step),
        "summary": series.analyse(grid),
    }
    if unavailable:
        out["unavailable"] = unavailable
    gaps = {k: v for k, v in missing.items() if v > 0.02}
    if gaps:
        out["missing_share"] = gaps
    return out


# -- recovery -----------------------------------------------------------------

@tool("Nightly HRV (heart rate variability) summaries and status for a date range.",
      params=DATE_RANGE, validate=_check_range)
def get_hrv(garmin, start_date, end_date):
    return compact(garmin.get(f"/hrv-service/hrv/daily/{start_date}/{end_date}"))


@tool("Sleep summaries (duration, stages, sleep score) for a date range.",
      params=DATE_RANGE, validate=_check_range)
def get_sleep(garmin, start_date, end_date):
    return compact(garmin.get(
        "/sleep-service/sleep/dailySleepSummariesByDate",
        {"startDate": start_date, "endDate": end_date},
    ))


@tool("Daily Body Battery (charged, drained, highest, lowest) for a date range.",
      params=DATE_RANGE, validate=_check_range)
def get_body_battery(garmin, start_date, end_date):
    return compact(garmin.get(
        "/wellness-service/wellness/bodyBattery/reports/daily",
        {"startDate": start_date, "endDate": end_date},
    ))


@tool("Daily summaries (resting heart rate, stress, steps, intensity minutes) for a date range.",
      params=DATE_RANGE, validate=_check_range)
def get_daily_summaries(garmin, start_date, end_date):
    return compact(garmin.get(
        "/usersummary-service/v2/dailysummaries",
        {"startDate": start_date, "endDate": end_date},
    ))


# -- fitness profile ----------------------------------------------------------

@tool("Current heart rate zones (per sport, if configured).")
def get_heart_rate_zones(garmin):
    return compact(garmin.get("/biometric-service/heartRateZones/v2"))


@tool("Daily VO2 max estimates for a date range.", params=DATE_RANGE, validate=_check_range)
def get_vo2max(garmin, start_date, end_date):
    return compact(garmin.get(f"/metrics-service/metrics/maxmet/daily/{start_date}/{end_date}"))
