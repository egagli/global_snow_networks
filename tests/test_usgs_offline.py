"""
Offline tests for the USGS network (USGS Water Data APIs, easysnowdata's
``USGSClient``).

Station dicts have the shape ``USGSClient.get_metadata`` returns, trimmed to
the keys the pipeline reads. Names, positions, time zones and series dates
are the ones the API gave on 2026-12-11 for Taylor Pass (hourly SWE and
depth), Cambridge Reservoir (a USGS daily depth maximum) and CT RT 15
(field-measured depth only); no request to the USGS is made here.
"""

from datetime import date, datetime, timezone
from typing import ClassVar

import pytest

import scripts.get_all_stations_data as gasd
from scripts.create_all_stations_geojson import (
    DAY_CONVENTIONS,
    UNIVERSAL_FIELDS,
    run_usgs_workflow,
    usgs_station_to_feature,
)
from scripts.get_all_stations_data import (
    USGS_LOOKBACK_DAYS,
    RefreshStats,
    RevisionLog,
    StationWriter,
    passed_provenance,
    read_station_csv,
    refresh_usgs,
    usgs_daily_from_hourly,
    usgs_first_sensor,
    usgs_utc_offset,
)


def _dv(name, vtype, interval, sensor, statistic=None, begin="2023-12-11"):
    return {
        "name": name, "sensor": sensor, "native_name": "x", "type": vtype,
        "units": "mm", "output_units": "cm", "interval": interval,
        "statistic": statistic, "description": None, "notes": "",
        "begin_date": begin, "end_date": "2026-12-11", "n_obs": None,
    }


TAYLOR = {
    "station_id": "USGS-390012106455401",
    "name": "TAYLOR PASS METEOROLOGICAL STATION, CO",
    "latitude": 39.0033, "longitude": -106.7651, "elevation_m": 3722.2,
    "state": "CO", "county": "Pitkin County", "huc": "140100040103",
    "site_type": "Atmosphere", "operator": "U.S. Geological Survey",
    "agency_code": "USGS", "status": "Active", "begin_date": "2023-12-11",
    "end_date": "2026-12-11", "time_zone": "MST", "uses_dst": True,
    "measurement_method": "automatic",
    "station_url": "https://waterdata.usgs.gov/monitoring-location/390012106455401/",
    "data_variables": [
        _dv("72341", "swe", ["instantaneous", "hourly"], "swe-a"),
        _dv("72189", "snwd", ["instantaneous", "hourly"], "snwd-a"),
        _dv("00020", "temp", ["instantaneous", "hourly"], "t-a"),
    ],
}
CAMBRIDGE = {
    **TAYLOR,
    "station_id": "USGS-422518071162501",
    "name": "CAMBRIDGE RES., MET. STATION, NEAR LEXINGTON, MA",
    "latitude": 42.4217, "longitude": -71.2736, "elevation_m": 58.2,
    "state": "MA", "begin_date": "2012-12-07", "time_zone": "EST",
    "data_variables": [
        _dv("72198", "snwd", ["daily"], "dmax", statistic="max", begin="2012-12-07"),
        _dv("82300", "snwd", ["periodic"], "field", begin="2026-03-02"),
    ],
}
CT_RT15 = {
    **TAYLOR,
    "station_id": "USGS-411500073043801", "name": "CT RT 15 STA 241 MILFORD, CT",
    "state": "CT", "time_zone": "EST", "status": "Inactive",
    "end_date": "2014-03-01",
    "data_variables": [_dv("82300", "snwd", ["periodic"], "field")],
}


def test_hourly_station_is_a_resampled_candidate_on_its_standard_day():
    p = usgs_station_to_feature(TAYLOR)["properties"]
    assert set(UNIVERSAL_FIELDS) <= set(p)
    assert p["code"] == "USGS-390012106455401" and p["client"] == "usgs"
    assert p["network_code"] == "USGS" and p["state"] == "CO"
    assert p["has_daily_swe"] and p["has_daily_snwd"] and p["daily_or_better"]
    assert p["usgs_daily_source"] == "resampled_hourly"
    assert p["daily_provenance"] == "resampled_hourly"
    assert p["day_convention"] == "mean of day UTC-07:00"
    assert p["end_date"] is None and p["is_active"]
    # one interval string per entry (DESIGN.md §3.3), not the client's list
    assert {d["interval"] for d in p["data_variables"]} == {"hourly"}
    assert p["data_variables"][0]["name"] == "72341:swe-a"


def test_daily_station_is_native_with_an_unstated_day_boundary():
    p = usgs_station_to_feature(CAMBRIDGE)["properties"]
    assert p["usgs_daily_source"] == "native"
    assert p["daily_provenance"] == "native"
    assert p["day_convention"] == "unknown"
    assert "daily max" in p["notes"]
    assert {d["interval"] for d in p["data_variables"]} == {"daily", "periodic"}


def test_field_measurements_alone_are_not_a_daily_candidate():
    p = usgs_station_to_feature(CT_RT15)["properties"]
    assert not p["daily_or_better"] and not p["has_daily_snwd"]
    assert p["end_date"] == "2014-03-01" and p["is_active"] is False


def test_every_archived_client_has_a_convention_entry():
    assert "usgs" in {k.split(":")[0] for k in DAY_CONVENTIONS}


def test_offsets_are_standard_time_and_unknown_zones_raise():
    assert usgs_utc_offset("MST") == -7 and usgs_utc_offset("est") == -5
    with pytest.raises(ValueError, match="unknown USGS time zone"):
        usgs_utc_offset("XYZ")
    with pytest.raises(ValueError):
        usgs_utc_offset(None)


def _hourly(stamp, value, vtype="swe", sensor="swe-a"):
    return {
        "station_id": "USGS-1", "date": stamp[:10], "datetime": stamp,
        "variable": "72341", "type": vtype, "value": value, "units": "cm",
        "interval": "hourly", "sensor": sensor,
    }


def test_hourly_values_are_averaged_over_the_local_standard_day():
    recs = [
        # 06:00 UTC on the 2nd is 23:00 MST on the 1st
        _hourly("2025-01-02T06:00:00+00:00", 10.0),
        _hourly("2025-01-02T07:00:00+00:00", 20.0),  # 00:00 MST on the 2nd
        _hourly("2025-01-02T08:00:00+00:00", 30.0),
        _hourly("2025-01-03T07:00:00+00:00", 99.0),  # the 3rd: dropped
    ]
    out = usgs_daily_from_hourly(recs, -7, before_day=date(2025, 1, 3))
    assert [(r["date"], r["value"]) for r in out] == [
        ("2025-01-01", 10.0), ("2025-01-02", 25.0)
    ]
    out = usgs_daily_from_hourly(recs, -7, first_day=date(2025, 1, 2))
    assert [r["date"] for r in out] == ["2025-01-02", "2025-01-03"]


def test_the_primary_sensor_wins_and_the_second_fills_its_gaps():
    recs = [
        _hourly("2025-01-01T12:00:00+00:00", 10.0, sensor="primary"),
        _hourly("2025-01-02T12:00:00+00:00", None, sensor="primary"),
        _hourly("2025-01-01T12:00:00+00:00", 50.0, sensor="second"),
        _hourly("2025-01-02T12:00:00+00:00", 60.0, sensor="second"),
    ]
    out = usgs_daily_from_hourly(recs, 0)
    assert [(r["date"], r["value"], r["sensor"]) for r in out] == [
        ("2025-01-01", 10.0, "primary"), ("2025-01-02", 60.0, "second"),
    ]
    daily = [{**r, "datetime": None} for r in recs]
    assert [r["value"] for r in usgs_first_sensor(daily)] == [10.0, 60.0]


class _FakeClient:
    calls: ClassVar[list[dict]] = []

    def get_data(self, station_ids, variables, interval, begin_date, end_date):
        _FakeClient.calls.append({
            "ids": station_ids, "variables": variables, "interval": interval,
            "begin": begin_date, "end": end_date,
        })
        if interval == "daily":
            return [{
                "station_id": station_ids[0], "date": begin_date, "type": "snwd",
                "value": 12.0, "sensor": "dmax",
            }]
        lo = date.fromisoformat(begin_date)
        return [
            _hourly(f"{d.isoformat()}T19:00:00+00:00", 5.0 + i)
            for i, d in enumerate(
                date.fromordinal(lo.toordinal() + k) for k in range(3)
            )
        ]


def _writer(tmp_path, feats):
    return StationWriter(
        features=feats, data_dir=tmp_path, refreshed_at_utc="t",
        stats=RefreshStats(), revisions=RevisionLog(detected_utc="t"),
    )


def test_first_refresh_is_full_then_a_lookback_merge(tmp_path):
    _FakeClient.calls = []
    feats = [usgs_station_to_feature(TAYLOR)]
    code = TAYLOR["station_id"]
    now = datetime(2023, 12, 13, 17, 0, tzinfo=timezone.utc)
    refresh_usgs([(0, code)], _writer(tmp_path, feats), now=now, client=_FakeClient())
    call = _FakeClient.calls[-1]
    # Full record from a day before the station's begin date, to today
    assert call == {
        "ids": [code], "variables": ["swe", "snwd"], "interval": "hourly",
        "begin": "2023-12-10", "end": "2023-12-13",
    }
    csv = read_station_csv(tmp_path / f"{code}.csv")
    # 19:00 UTC is 12:00 MST of the same day; the 13th (today) is left out
    assert csv["date"].tolist() == ["2023-12-10", "2023-12-11", "2023-12-12"]
    assert csv["wteq_cm"].tolist() == [5.0, 6.0, 7.0]

    _FakeClient.calls = []
    later = datetime(2024, 3, 1, 17, 0, tzinfo=timezone.utc)
    refresh_usgs([(0, code)], _writer(tmp_path, feats), now=later, client=_FakeClient())
    start = date(2024, 3, 1).toordinal() - USGS_LOOKBACK_DAYS
    assert _FakeClient.calls[-1]["begin"] == date.fromordinal(start - 1).isoformat()
    csv = read_station_csv(tmp_path / f"{code}.csv").set_index("date")
    # merged: the first fetch's days are kept; the request's first
    # (partial) local day is not stored
    assert {"2023-12-10", date.fromordinal(start).isoformat()} <= set(csv.index)
    assert date.fromordinal(start - 1).isoformat() not in set(csv.index)


def test_native_station_reads_the_usgs_daily_series(tmp_path):
    _FakeClient.calls = []
    feats = [usgs_station_to_feature(CAMBRIDGE)]
    code = CAMBRIDGE["station_id"]
    now = datetime(2026, 12, 11, 17, 0, tzinfo=timezone.utc)
    refresh_usgs([(0, code)], _writer(tmp_path, feats), now=now, client=_FakeClient())
    assert _FakeClient.calls[-1]["interval"] == "daily"
    assert _FakeClient.calls[-1]["begin"] == "2012-12-07"
    csv = read_station_csv(tmp_path / f"{code}.csv")
    assert csv["snwd_cm"].tolist() == [12.0]


def test_refresh_without_the_client_is_skipped_loudly(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(gasd, "USGSClient", None)
    feats = [usgs_station_to_feature(TAYLOR)]
    refresh_usgs([(0, TAYLOR["station_id"])], _writer(tmp_path, feats))
    assert "::warning title=USGS refresh::" in capsys.readouterr().out
    assert not list(tmp_path.iterdir())


def test_a_resampled_station_that_passes_is_never_native():
    p = usgs_station_to_feature(TAYLOR)["properties"]
    assert passed_provenance(p) == "resampled_hourly"
    assert passed_provenance(usgs_station_to_feature(CAMBRIDGE)["properties"]) == "native"


class _FakeInventoryClient:
    def get_all_stations(self):
        return [{"station_id": s["station_id"]} for s in (TAYLOR, CAMBRIDGE, CT_RT15)]

    def get_metadata(self, sid):
        return {s["station_id"]: s for s in (TAYLOR, CAMBRIDGE, CT_RT15)}[sid]


def test_workflow_lists_every_station_and_the_daily_candidates():
    all_f, daily = run_usgs_workflow(_FakeInventoryClient())
    assert [f["properties"]["code"] for f in all_f] == [
        TAYLOR["station_id"], CAMBRIDGE["station_id"], CT_RT15["station_id"]
    ]
    assert len(daily) == 2
