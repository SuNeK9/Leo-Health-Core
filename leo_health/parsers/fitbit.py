"""
Leo Core — Fitbit Parser
Parses Fitbit CSV files, folders and ZIP exports into normalized dicts.
ZERO network imports. Stdlib only.

Fitbit exports via:
  fitbit.com → Settings → Data Export → Request Data
You'll receive a ZIP. AirDrop or copy it to ~/Downloads and Leo auto-ingests it.

CSV files support heart rate, resting heart rate, HRV, sleep and exercise.
Supported JSON files in ZIP exports:
  - Resting heart rate (activities-heart-*.json)
  - HRV / RMSSD (hrv-*.json)
  - Sleep sessions with stages (sleep-*.json)
  - Exercise / workouts (exercise-*.json)

Note: Fitbit HRV uses RMSSD, stored as metric='hrv_rmssd'.
      Apple Health uses SDNN, stored as metric='hrv_sdnn'.
      Both share the hrv table but are distinct metrics.
"""

import csv
import io
import json
import math
import re
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import IO, Optional

# ── Helpers ───────────────────────────────────────────────────────────────────

def _iso(date_str: str) -> str:
    """Normalize Fitbit date strings to ISO8601."""
    if not date_str:
        return ""
    # Fitbit uses: "2024-01-15T07:11:00.000", "2024-01-15T23:30:30.000", "2024-01-15"
    for fmt in (
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d",
    ):
        try:
            return datetime.strptime(date_str.strip(), fmt).isoformat()
        except ValueError:
            continue
    return date_str.strip()


# ── File classification ────────────────────────────────────────────────────────

def _classify_file(name: str) -> str:
    """
    Classify a JSON file inside the Fitbit ZIP by its purpose.
    Fitbit names files like: activities-heart-2024-01-15.json,
    sleep-2024-01-15.json, hrv-2024-01-15.json, exercise-2024-01-15.json
    """
    basename = name.lower().split("/")[-1]
    if not basename.endswith(".json"):
        return "unknown"

    if re.search(r"activities-heart\b", basename) and "intraday" not in basename:
        return "heart"
    if re.match(r"sleep-\d{4}", basename) or re.match(r"sleep_\d{4}", basename):
        return "sleep"
    if re.match(r"hrv[-_]\d{4}", basename):
        return "hrv"
    if re.match(r"exercise[-_]\d{4}", basename):
        return "exercise"
    return "unknown"


# ── Row parsers ───────────────────────────────────────────────────────────────

def _parse_heart_file(data: list) -> list[dict]:
    """
    Parse activities-heart-YYYY-MM-DD.json for resting heart rate.

    Format: [{"dateTime": "YYYY-MM-DD", "value": {"restingHeartRate": 62, ...}}]
    """
    records = []
    for entry in data:
        date = entry.get("dateTime", "")
        value_obj = entry.get("value", {})
        if not isinstance(value_obj, dict):
            continue
        rhr = value_obj.get("restingHeartRate")
        if rhr and date:
            records.append({
                "source": "fitbit",
                "metric": "resting_heart_rate",
                "value": float(rhr),
                "unit": "count/min",
                "recorded_at": _iso(date),
                "device": "fitbit",
            })
    return records


def _parse_hrv_file(data: list) -> list[dict]:
    """
    Parse hrv-YYYY-MM-DD.json for daily HRV (RMSSD).

    Format: [{"hrv": [{"value": {"dailyRmssd": 42.8}, "dateTime": "YYYY-MM-DD"}]}]
    Note: Stored as metric='hrv_rmssd' to distinguish from Apple's 'hrv_sdnn'.
    """
    records = []
    for entry in data:
        hrv_list = entry.get("hrv", [])
        if not isinstance(hrv_list, list):
            continue
        for hrv_entry in hrv_list:
            date = hrv_entry.get("dateTime", "")
            value_obj = hrv_entry.get("value", {})
            if not isinstance(value_obj, dict):
                continue
            rmssd = value_obj.get("dailyRmssd")
            if rmssd and date:
                records.append({
                    "source": "fitbit",
                    "metric": "hrv_rmssd",
                    "value": round(float(rmssd), 2),
                    "unit": "ms",
                    "recorded_at": _iso(date),
                    "device": "fitbit",
                })
    return records


def _parse_sleep_file(data: list) -> list[dict]:
    """
    Parse sleep-YYYY-MM-DD.json for sleep sessions.

    Extracts aggregate stage times (light, deep, rem, wake) from the summary.
    Maps Fitbit sleep efficiency % → sleep_performance_pct.
    """
    records = []
    for session in data:
        date = session.get("dateOfSleep", "")
        if not date:
            continue

        start = _iso(session.get("startTime", ""))
        end = _iso(session.get("endTime", ""))
        time_in_bed = session.get("timeInBed")     # minutes
        efficiency = session.get("efficiency")       # 0-100 %
        minutes_awake = session.get("minutesAwake")

        # Stage breakdown from levels.summary (only present in "stages" type sleep)
        levels = session.get("levels", {})
        summary = levels.get("summary", {}) if isinstance(levels, dict) else {}

        def _mins(key: str) -> Optional[float]:
            stage = summary.get(key, {})
            m = stage.get("minutes") if isinstance(stage, dict) else None
            return round(float(m) / 60, 3) if m is not None else None

        # Fitbit stage keys: deep, light, rem, wake
        records.append({
            "source": "fitbit",
            "stage": "asleep",
            "start": start,
            "end": end,
            "recorded_at": _iso(date),
            "device": "fitbit",
            "sleep_performance_pct": float(efficiency) if efficiency is not None else None,
            "time_in_bed_hours": round(float(time_in_bed) / 60, 3) if time_in_bed else None,
            "light_sleep_hours": _mins("light"),
            "rem_sleep_hours": _mins("rem"),
            "deep_sleep_hours": _mins("deep"),
            "awake_hours": _mins("wake") or (
                round(float(minutes_awake) / 60, 3) if minutes_awake else None
            ),
            "disturbances": None,   # not in Fitbit export
        })
    return records


# ── Workout normalization ─────────────────────────────────────────────────────

_WORKOUT_MAP = {
    "run": "running",
    "walk": "walking",
    "hike": "walking",
    "bike": "cycling",
    "cycling": "cycling",
    "swim": "swimming",
    "yoga": "yoga",
    "pilates": "yoga",
    "weight": "strength_training",
    "strength": "strength_training",
    "circuit": "hiit",
    "interval": "hiit",
    "hiit": "hiit",
    "sport": "hiit",
}


def _normalize_activity(name: str) -> str:
    """Map a Fitbit activityName to Leo's normalized workout type."""
    lower = name.lower().strip()
    for key, val in _WORKOUT_MAP.items():
        if key in lower:
            return val
    return lower.replace(" ", "_")


def _distance_km(distance: float, unit: str) -> Optional[float]:
    if unit == "mi" or "mile" in unit:
        return round(distance * 1.60934, 3)
    if unit in ("m", "meter", "meters", "metre", "metres"):
        return round(distance / 1000, 3)
    if unit == "km" or "kilometer" in unit or "kilometre" in unit:
        return round(distance, 3)
    return None


def _parse_exercise_file(data: list) -> list[dict]:
    """
    Parse exercise-YYYY-MM-DD.json for workout sessions.

    Duration is in milliseconds; distance unit is in distanceUnit field.
    Converts distance to km regardless of source unit.
    """
    records = []
    for session in data:
        start = session.get("startTime", "")
        if not start:
            continue

        duration_ms = session.get("activeDuration") or session.get("duration")
        distance = session.get("distance")
        distance_unit = (session.get("distanceUnit") or "").lower()
        calories = session.get("calories")
        activity_name = session.get("activityName") or "unknown"

        duration_min = round(float(duration_ms) / 60000, 2) if duration_ms else None

        # Normalize distance to km
        distance_km = _distance_km(float(distance), distance_unit) if distance else None

        records.append({
            "source": "fitbit",
            "activity": _normalize_activity(activity_name),
            "duration_minutes": duration_min,
            "distance_km": distance_km,
            "calories": round(float(calories), 1) if calories else None,
            "recorded_at": _iso(start),
            "end": _iso(session.get("endTime", "")),
            "device": "fitbit",
        })
    return records


# ── CSV exports ───────────────────────────────────────────────────────────────

# Match headers once per file, ignoring case, spaces, punctuation and underscores.
_CSV_ALIASES = {
    "date": ("day", "logdate"),
    "timestamp": ("datetime", "recordedat", "measurementtime"),
    "start": ("starttime", "startdatetime", "sleepstart", "sleepstarttime",
              "bedtime", "starttimelocal"),
    "end": ("endtime", "enddatetime", "sleepend", "sleependtime",
            "wakeuptime", "endtimelocal"),
    "bpm": ("heartrate", "heartratebpm", "beatsperminute", "hr", "hrbpm"),
    "rhr": ("restingheartrate", "restingheartratebpm", "restinghr", "restingbpm"),
    "rmssd": ("hrv", "hrvms", "rmssdms", "dailyrmssd", "dailyrmssdms", "hrvrmssd", "hrvrmssdms",
              "heartratevariability", "heartratevariabilityms"),
    "bed": ("timeinbed", "timeinbedminutes", "timeinbedmin", "minutesinbed"),
    "asleep": ("minutesasleep", "asleepminutes", "sleepminutes", "totalsleepminutes"),
    "awake": ("minutesawake", "awakeminutes", "wakeminutes", "minuteswake"),
    "efficiency": ("sleepefficiency", "sleepefficiencypct", "efficiencypct"),
    "activity": ("activityname", "activitytype", "workout", "workoutname", "workouttype",
                 "exercise", "exercisename", "exercisetype", "sport"),
    "duration": ("durationmin", "durationmins", "durationminutes", "minutes", "activeminutes",
                 "durationhhmmss", "activedurationminutes"),
    "durationms": ("durationmilliseconds", "activedurationms", "activeduration"),
    "durationseconds": ("durationsec", "durations"),
    "distancekm": ("distancekilometers", "distancekilometres"),
    "distancemi": ("distancemiles", "distancemile"),
    "distancem": ("distancemeters", "distancemetres"),
    "calories": ("caloriesburned", "caloriesburnt", "calorieskcal", "kcal"),
}
for _stage in ("rem", "light", "deep"):
    _CSV_ALIASES[_stage] = (
        f"minutes{_stage}sleep", f"minutes{_stage}", f"{_stage}minutes", f"{_stage}min",
        f"{_stage}sleepminutes", f"{_stage}sleep", f"{_stage}sleepinminutes",
    )
_CSV_COLUMNS = {alias: key for key, aliases in _CSV_ALIASES.items() for alias in aliases}
_CSV_METRICS = {
    "bpm": ("heart_rate", "heart_rate", "count/min"),
    "rhr": ("heart_rate", "resting_heart_rate", "count/min"),
    "rmssd": ("hrv", "hrv_rmssd", "ms"),
}


def _csv_columns(name: str, headers: list[str]) -> list[str]:
    keys = [re.sub("[^a-z0-9]", "", header.lower()) for header in headers]
    columns = [_CSV_COLUMNS.get(key, key) for key in keys]
    # Generic Value and Name columns need context to avoid importing unrelated CSVs.
    stem = re.sub("[^a-z0-9]", "", Path(name).stem.lower())
    if "value" in columns and _CSV_METRICS.keys().isdisjoint(columns):
        if "hrv" in stem or "heartratevariability" in stem:
            columns[columns.index("value")] = "rmssd"
        elif "restingheart" in stem or "activitiesheart" in stem or stem.startswith("rhr"):
            columns[columns.index("value")] = "rhr"
        elif "heartrate" in stem or stem == "heart":
            columns[columns.index("value")] = "bpm"
    if "sleep" in stem and "duration" in columns and "bed" not in columns:
        columns[columns.index("duration")] = "bed"
    if "activity" not in columns and any(
        word in stem for word in ("workout", "exercise", "activity", "activities")
    ):
        columns = ["activity" if key in ("name", "type") else key for key in columns]
    return columns


def _csv_datetime(value: str) -> datetime:
    """Accept ISO dates/timestamps and Fitbit's US date and clock formats."""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        pass
    date, _, clock = value.partition(" ")
    fmt = "%Y-%m-%d"
    if "/" in date:
        fmt = "%m/%d/%y" if len(date.split("/")[-1]) == 2 else "%m/%d/%Y"
    if clock:
        am_pm = clock.upper().endswith(("AM", "PM"))
        fmt += " %I:%M" if am_pm else " %H:%M"
        if clock.count(":") == 2:
            fmt += ":%S"
        if am_pm:
            fmt += " %p"
    return datetime.strptime(value, fmt)


def _csv_times(row: dict) -> tuple[datetime, Optional[datetime]]:
    date = row.get("startdate") or row.get("date") or row.get("dateofsleep", "")
    start = row.get("start") or row.get("timestamp") or row.get("time") or date
    if date and re.match(r"^\d{1,2}:", start):
        start = f"{date} {start}"
    begin = _csv_datetime(start)
    end = row.get("end") or row.get("enddate")
    if not end:
        return begin, None
    if re.match(r"^\d{1,2}:", end):
        end_date = row.get("enddate") or begin.date()
        finish = _csv_datetime(f"{end_date} {end}").replace(tzinfo=begin.tzinfo)
        if not row.get("enddate") and finish < begin:
            finish += timedelta(days=1)
    else:
        finish = _csv_datetime(end)
    if (begin.tzinfo is None) != (finish.tzinfo is None):
        raise ValueError("Inconsistent session time zones")
    if finish < begin:
        raise ValueError("Session ends before it starts")
    return begin, finish


def _number(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError("Invalid Fitbit measurement")
    return number


def _csv_sleep(row: dict, elapsed: Optional[float]) -> dict:
    bed = _number(row["bed"]) if row.get("bed") else elapsed
    asleep = _number(row["asleep"]) if row.get("asleep") else None
    awake = _number(row["awake"]) if row.get("awake") else None
    if asleep is not None:
        if bed is None:
            bed = asleep + (awake or 0)
        elif awake is None:
            awake = bed - asleep
    if bed is not None and (not math.isfinite(bed) or max(asleep or 0, awake or 0) > bed):
        raise ValueError("Invalid time in bed")
    efficiency = None
    if row.get("efficiency"):
        efficiency = _number(row["efficiency"].rstrip("%"))
        if efficiency > 100:
            raise ValueError("Invalid sleep efficiency")
    elif asleep is not None and awake is not None and bed:
        efficiency = round(asleep / bed * 100, 2)

    def stage_hours(key: str) -> Optional[float]:
        return round(_number(row[key]) / 60, 3) if row.get(key) else None

    if bed is None and not any(row.get(k) for k in ("rem", "light", "deep")):
        raise ValueError("Missing sleep duration")
    return {
        "stage": "asleep",
        "time_in_bed_hours": round(bed / 60, 3) if bed is not None else None,
        "awake_hours": round(awake / 60, 3) if awake is not None else None,
        "rem_sleep_hours": stage_hours("rem"),
        "light_sleep_hours": stage_hours("light"),
        "deep_sleep_hours": stage_hours("deep"),
        "sleep_performance_pct": efficiency,
        "disturbances": None,
    }


def _csv_workout(row: dict, elapsed: Optional[float]) -> dict:
    duration = elapsed
    if row.get("duration"):
        value = row["duration"]
        if ":" in value:
            hours, minutes, seconds = map(_number, value.split(":"))
            if minutes >= 60 or seconds >= 60:
                raise ValueError("Invalid workout duration")
            duration = hours * 60 + minutes + seconds / 60
        else:
            duration = _number(value)
    elif row.get("durationms"):
        duration = _number(row["durationms"]) / 60000
    elif row.get("durationseconds"):
        duration = _number(row["durationseconds"]) / 60
    if not row.get("activity") or not duration or not math.isfinite(duration):
        raise ValueError("Missing activity or duration")

    distance = None
    for unit in ("km", "mi", "m", ""):
        value = row.get("distance" + unit)
        if value:
            distance_unit = unit or row.get("distanceunit", "").lower() or "km"
            distance = _distance_km(_number(value), distance_unit)
            break
    return {
        "activity": _normalize_activity(row["activity"]),
        "duration_minutes": round(duration, 2),
        "distance_km": distance,
        "calories": round(_number(row["calories"]), 1) if row.get("calories") else None,
    }


def _add_csv_row(row: dict, sleep: bool, result: dict) -> None:
    start, end = _csv_times(row)
    recorded = _csv_datetime(row["dateofsleep"]) if sleep and row.get("dateofsleep") else start
    common = {"source": "fitbit", "device": "fitbit", "recorded_at": recorded.isoformat()}
    # Validate all measurements before adding any part of a multi-metric row.
    values = {key: _number(row[key]) for key in _CSV_METRICS if row.get(key)}
    if sleep or "activity" in row:
        elapsed = (end - start).total_seconds() / 60 if end else None
        session = {**common, "end": end.isoformat() if end else ""}
        if sleep:
            session["start"] = start.isoformat()
            result["sleep"].append({**session, **_csv_sleep(row, elapsed)})
        else:
            result["workouts"].append({**session, **_csv_workout(row, elapsed)})

    for key, value in values.items():
        if value:
            table, metric, unit = _CSV_METRICS[key]
            result[table].append({
                **common,
                "metric": metric,
                "value": round(value, 2) if key == "rmssd" else value,
                "unit": unit,
            })


def _parse_csv(stream: IO[bytes], name: str, result: dict) -> None:
    """Stream a local file or ZIP member through the same CSV parser."""
    with io.TextIOWrapper(stream, encoding="utf-8-sig", newline="", errors="replace") as text:
        reader = csv.reader(text, strict=True)
        try:
            # Some exports have a single title line before the column names.
            headers = next((fields for fields in reader if len(fields) > 1), [])
        except csv.Error:
            return
        columns = _csv_columns(name, headers)
        keys = set(columns)
        sleep = bool({"bed", "asleep", "awake", "rem", "light", "deep"} & keys)
        if "sleep" in Path(name).stem.lower() and "end" in keys:
            sleep = True
        if not sleep and "activity" not in keys and not keys.intersection(_CSV_METRICS):
            return

        while True:
            try:
                fields = next(reader)
                if len(fields) != len(columns) or any("\ufffd" in field for field in fields):
                    continue
                row = {key: value.strip() for key, value in zip(columns, fields)}
                _add_csv_row(row, sleep, result)
            except StopIteration:
                break
            except (csv.Error, ValueError, OverflowError):
                continue


# ── Public API ────────────────────────────────────────────────────────────────

def _empty_result() -> dict[str, list]:
    return {"heart_rate": [], "hrv": [], "sleep": [], "workouts": []}


def parse_folder(folder_path: str) -> dict:
    """Combine the CSV files directly in a Fitbit export folder in filename order."""
    result = _empty_result()
    for path in sorted(Path(folder_path).iterdir()):
        if path.is_file() and path.suffix.lower() == ".csv":
            with path.open("rb") as stream:
                _parse_csv(stream, path.name, result)
    return result


def parse(zip_path: str) -> dict:
    """
    Parse a Fitbit CSV or ZIP containing JSON and/or CSV files.

    Args:
        zip_path: Path to a Fitbit export ZIP or a standalone CSV.

    Returns:
        Dict with keys: heart_rate, hrv, sleep, workouts
        Each is a list of normalized dicts ready for DB ingest.

    Example:
        >>> data = parse("~/Downloads/fitbit_export_20240115.zip")
        >>> print(f"Parsed {len(data['heart_rate'])} heart rate records")
    """
    result = _empty_result()
    path = Path(zip_path)
    if path.suffix.lower() == ".csv":
        with path.open("rb") as stream:
            _parse_csv(stream, path.name, result)
        return result

    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            name = info.filename
            if name.lower().endswith(".csv"):
                with zf.open(info) as member:
                    _parse_csv(member, name, result)
                continue
            file_type = _classify_file(name)
            if file_type == "unknown":
                continue

            try:
                with zf.open(info) as f:
                    data = json.load(f)
            except (json.JSONDecodeError, KeyError, UnicodeDecodeError):
                continue  # Skip malformed files

            if not isinstance(data, list) or not data:
                continue

            if file_type == "heart":
                result["heart_rate"].extend(_parse_heart_file(data))
            elif file_type == "hrv":
                result["hrv"].extend(_parse_hrv_file(data))
            elif file_type == "sleep":
                result["sleep"].extend(_parse_sleep_file(data))
            elif file_type == "exercise":
                result["workouts"].extend(_parse_exercise_file(data))

    return result
