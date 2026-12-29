"""Fitbit CSV import, including mixed exports and SQLite round trips."""

import sqlite3
import zipfile
from contextlib import closing

import pytest

from leo_health.db.ingest import ingest_fitbit
from leo_health.parsers import fitbit


def test_heart_rate_and_hrv_columns(tmp_path):
    path = tmp_path / "measurements.CSV"
    path.write_text(
        "\ufeffDate, Time ,Heart_Rate (BPM),Resting Heart Rate,Daily RMSSD (ms)\n"
        "01/15/2024,7:05 AM,74,60,42.816\n",
        encoding="utf-8",
    )
    data = fitbit.parse(str(path))
    common = {"source": "fitbit", "device": "fitbit", "recorded_at": "2024-01-15T07:05:00"}
    assert data["heart_rate"] == [
        {**common, "metric": "heart_rate", "value": 74, "unit": "count/min"},
        {**common, "metric": "resting_heart_rate", "value": 60, "unit": "count/min"},
    ]
    assert data["hrv"] == [{**common, "metric": "hrv_rmssd", "value": 42.82, "unit": "ms"}]
    assert not data["sleep"] and not data["workouts"]


def test_sleep_minutes_and_stages(tmp_path):
    path = tmp_path / "sessions.csv"
    path.write_text(
        "Start Time,End Time,Minutes Asleep,Minutes Awake,Time in Bed,"
        "Minutes REM Sleep,Minutes Light Sleep,Minutes Deep Sleep,Sleep Efficiency (%)\n"
        "01/14/2024 10:30 PM,01/15/2024 6:30 AM,450,30,480,90,300,60,94%\n",
        encoding="utf-8",
    )
    assert fitbit.parse(str(path))["sleep"] == [
        {
            "source": "fitbit",
            "device": "fitbit",
            "stage": "asleep",
            "recorded_at": "2024-01-14T22:30:00",
            "start": "2024-01-14T22:30:00",
            "end": "2024-01-15T06:30:00",
            "time_in_bed_hours": 8,
            "awake_hours": 0.5,
            "rem_sleep_hours": 1.5,
            "light_sleep_hours": 5,
            "deep_sleep_hours": 1,
            "sleep_performance_pct": 94,
            "disturbances": None,
        }
    ]


def test_sleep_date_and_hrv_share_a_summary_row(tmp_path):
    path = tmp_path / "sleep.csv"
    path.write_text(
        "Sleep\nDate of Sleep,Start,End,Minutes Asleep,HRV (ms)\n"
        "2024-01-15,2024-01-14 22:00,06:00,450,47.2\n"
    )
    data = fitbit.parse(str(path))
    (session,) = data["sleep"]
    assert session["recorded_at"] == "2024-01-15T00:00:00"
    assert session["start"] == "2024-01-14T22:00:00"
    assert session["awake_hours"] == 0.5
    assert data["hrv"][0]["recorded_at"] == session["recorded_at"]
    assert data["hrv"][0]["value"] == 47.2


def test_sleep_summary_without_bed_minutes(tmp_path):
    path = tmp_path / "sleep.csv"
    path.write_text(
        "Date of Sleep,Minutes_Asleep,Awake Minutes\n2024-01-15,420,0\n2024-01-16,450,30\n",
        encoding="utf-8",
    )
    first, second = fitbit.parse(str(path))["sleep"]
    assert first["awake_hours"] == 0
    assert first["time_in_bed_hours"] == 7
    assert second["time_in_bed_hours"] == 8
    assert second["sleep_performance_pct"] == 93.75
    assert second["deep_sleep_hours"] is None
    assert first["start"] != second["start"]  # SQLite deduplicates by session times.
    db = str(tmp_path / "health.db")
    ingest_fitbit(fitbit.parse(str(path)), db)
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM sleep").fetchone() == (2,)


def test_exercise_columns_and_units(tmp_path):
    path = tmp_path / "sessions.csv"
    path.write_text(
        "Activity_Name,StartTime,End Time,Duration (ms),Distance,Distance Unit,Calories Burned\n"
        "Morning Run,2024-01-15T08:00:00Z,2024-01-15T08:35:00Z,1800000,3.1,miles,320\n",
        encoding="utf-8",
    )
    assert fitbit.parse(str(path))["workouts"] == [
        {
            "source": "fitbit",
            "device": "fitbit",
            "activity": "running",
            "recorded_at": "2024-01-15T08:00:00+00:00",
            "end": "2024-01-15T08:35:00+00:00",
            "duration_minutes": 30,
            "distance_km": 4.989,
            "calories": 320,
        }
    ]


@pytest.mark.parametrize(
    "header,values,minutes,km",
    [
        ("Duration (min),Distance (km)", "42.5,8.3", 42.5, 8.3),
        ("Duration,Distance (m)", "00:30:00,5000", 30, 5),
        ("Duration Seconds,Distance (mi)", "900,1", 15, 1.609),
        ("End Time,Calories", "00:15,0", 45, None),
    ],
)
def test_workout_variants(tmp_path, header, values, minutes, km):
    path = tmp_path / "workouts.csv"
    path.write_text(f"Date,Start Time,Name,{header}\n2024-01-15,23:30,Bike,{values}\n")
    (workout,) = fitbit.parse(str(path))["workouts"]
    assert workout["activity"] == "cycling"
    assert workout["duration_minutes"] == minutes
    assert workout["distance_km"] == km
    if "End Time" in header:
        assert workout["end"] == "2024-01-16T00:15:00"
        assert workout["calories"] == 0


def test_json_and_csv_workouts_use_the_same_units(tmp_path):
    path = tmp_path / "fitbit.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "exercise-2024-01-15.json",
            '[{"activityName":"Walk","startTime":"2024-01-15T23:30:00",'
            '"endTime":"2024-01-16T00:15:00","activeDuration":2700000,'
            '"distance":2,"distanceUnit":"Miles"}]',
        )
        archive.writestr(
            "exercise.csv",
            "Activity,Start Date,Start Time,End Date,End Time,Distance (mi)\n"
            "Walk,2024-01-15,23:30,2024-01-16,00:15,2\n",
        )
    original, new = fitbit.parse(str(path))["workouts"]
    assert new == original
    assert new["duration_minutes"] == 45
    assert new["distance_km"] == 3.219


def test_mixed_zip_and_sqlite_ingest(tmp_path):
    path = tmp_path / "fitbit.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "activities-heart-2024-01-15.json",
            '[{"dateTime":"2024-01-15","value":{"restingHeartRate":62}}]',
        )
        archive.writestr("export/heart_rate.CSV", "\ufeffTimestamp,Value\n2024-01-15 09:30,71\n")
        archive.writestr("export/hrv.csv", "Date,RMSSD\n2024-01-15,38.7\n")
        archive.writestr(
            "export/sleep.csv", "Date,Minutes Asleep,Minutes Awake\n2024-01-15,410,10\n"
        )
        archive.writestr("exercise.csv", "Activity,Start,Duration Minutes\nSwim,2024-01-15,45\n")
        archive.writestr("steps.csv", "Date,Value\n2024-01-15,3200\n")

    db = str(tmp_path / "health.db")
    assert ingest_fitbit(fitbit.parse(str(path)), db) == {
        "heart_rate": 2,
        "hrv": 1,
        "sleep": 1,
        "workouts": 1,
    }
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT metric, value FROM heart_rate ORDER BY id").fetchall() == [
            ("resting_heart_rate", 62),
            ("heart_rate", 71),
        ]
        assert conn.execute("SELECT metric, value FROM hrv").fetchone() == ("hrv_rmssd", 38.7)
        assert conn.execute("SELECT source, time_in_bed_hours FROM sleep").fetchone() == (
            "fitbit",
            7,
        )
        assert conn.execute(
            "SELECT activity, duration_minutes, device FROM workouts"
        ).fetchone() == (
            "swimming",
            45,
            "fitbit",
        )


def test_folder_merges_csv_files_in_filename_order(tmp_path):
    (tmp_path / "b.csv").write_text("Timestamp,BPM\n2024-01-16,77\n")
    (tmp_path / "a.CSV").write_text("Date,Resting_Heart_Rate\n2024-01-15,63\n")
    (tmp_path / "sleep.csv").write_text("Date,Time in Bed\n2024-01-15,480\n")
    (tmp_path / "ignored.txt").write_text("Date,BPM\n2024-01-15,75\n")
    (tmp_path / "directory.csv").mkdir()
    data = fitbit.parse_folder(str(tmp_path))
    assert [row["value"] for row in data["heart_rate"]] == [63, 77]
    assert data["heart_rate"][0]["recorded_at"] == "2024-01-15T00:00:00"
    assert data["sleep"][0]["time_in_bed_hours"] == 8


@pytest.mark.parametrize(
    "contents", ["", "Date,Value\n2024-01-15,78\n", "Date,Steps\n2024-01-15,500\n"]
)
def test_unknown_csv(tmp_path, contents):
    path = tmp_path / "other.csv"
    path.write_text(contents)
    assert fitbit.parse(str(path)) == {"heart_rate": [], "hrv": [], "sleep": [], "workouts": []}


def test_bad_rows_do_not_hide_later_records(tmp_path):
    (tmp_path / "heart.csv").write_text(
        "Timestamp,BPM\n,65\nbad-date,75\n2024-02-30,72\n2024-01-15,abc\n"
        "2024-01-15\n2024-01-15,NaN\n2024-01-15,-1\n2024-01-15,70\n"
    )
    (tmp_path / "sleep.csv").write_text(
        "Start,Minutes Asleep,Minutes Awake\n,400,20\n2024-01-15,invalid,20\n2024-01-16,390,30\n"
    )
    (tmp_path / "exercise.csv").write_text(
        "Start,Activity,Duration\n2024-01-15,,10\n2024-01-16,Run,inf\n2024-01-17,Walk,20\n"
    )
    data = fitbit.parse_folder(str(tmp_path))
    assert [row["value"] for row in data["heart_rate"]] == [70]
    assert [row["time_in_bed_hours"] for row in data["sleep"]] == [7]
    assert [row["activity"] for row in data["workouts"]] == ["walking"]


def test_filename_disambiguates_generic_value(tmp_path):
    for name in ("resting_heart_rate.csv", "hrv-2024.csv", "steps.csv"):
        (tmp_path / name).write_text("DateTime,Value\n1/15/24 08:00:05,52\n")
    data = fitbit.parse_folder(str(tmp_path))
    assert [row["metric"] for row in data["heart_rate"]] == ["resting_heart_rate"]
    assert [row["metric"] for row in data["hrv"]] == ["hrv_rmssd"]
    assert data["hrv"][0]["recorded_at"] == "2024-01-15T08:00:05"


def test_corrupt_csv_rows_do_not_abort_zip(tmp_path):
    path = tmp_path / "fitbit.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "bpm.csv",
            b'Timestamp,BPM\n2024-01-15,"60"broken\n2024-01-15,\xff\n2024-01-15,70\n',
        )
        archive.writestr("broken.csv", '"unterminated,header')
        archive.writestr("workouts.csv", "Type,Start,Duration,Distance\nRun,2024-01-15,30,5\n")
    data = fitbit.parse(str(path))
    assert [row["value"] for row in data["heart_rate"]] == [70]
    assert data["workouts"][0]["distance_km"] == 5


def test_invalid_sessions_are_skipped(tmp_path):
    (tmp_path / "sleep.csv").write_text(
        "Start Time,End Time,Minutes Asleep,Efficiency\n"
        "2024-01-15 07:00,2024-01-15 06:00,55,90\n"
        "2024-01-15 05:00,2024-01-15 06:00,120,95\n"
        "2024-01-15 05:00,2024-01-15 06:00,55,110\n"
        "2024-01-15 05:00,2024-01-15 06:00,,\n"
    )
    (tmp_path / "exercise.csv").write_text("Activity,Start,Duration\nRun,2024-01-15,01:70:00\n")
    data = fitbit.parse_folder(str(tmp_path))
    assert [row["time_in_bed_hours"] for row in data["sleep"]] == [1]
    assert data["workouts"] == []
