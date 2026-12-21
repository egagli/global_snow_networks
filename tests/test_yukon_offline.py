"""
Offline tests for Yukon feature attribution.

AquaCache serves other agencies' data beside the Government of Yukon's own,
and ownership is per measurement (Ghislain de Laplante, AquaCache's
developer, 2026-10-27). The archive's Yukon snow series are owned by the
Water Science and Stewardship Branch (pillows, snow courses) or by ECCC (the
eight YKEC stations), so each feature's licence and credit follow its own
snow series' owner. Station dicts have the shape
``YukonClient.get_all_stations`` returns (easysnowdata >= 0.3.3, which
carries each series' ``owner``); no request to AquaCache was made.
"""

import logging

from scripts.create_all_stations_geojson import (
    OGL_CANADA,
    UNIVERSAL_FIELDS,
    YUKON_LICENSE,
    YUKON_WSS_OWNER,
    yukon_station_to_feature,
)

ECCC = "Environment and Climate Change Canada"


def _series(variable, type_, owner, interval="daily"):
    return {
        "timeseries_id": "1", "location_id": "1", "variable": variable,
        "type": type_, "aggregation": "instantaneous", "interval": interval,
        "parameter_name": "snow depth", "recording_rate": "1 day",
        "units": "cm", "output_units": "cm", "start_datetime": "2000-01-01",
        "end_datetime": "", "active": True, "publicly_visible": True,
        "owner": owner, "networks": [],
    }


def _station(code, stype, series):
    return {
        "station_id": code, "name": code, "latitude": 61.0,
        "longitude": -135.0, "elevation_m": 900.0, "state": "YT",
        "station_type": stype, "network": "Yukon Snow Survey Network",
        "network_code": "YKEC" if stype == "ECCC" else "YSS",
        "operator": ECCC if stype == "ECCC" else YUKON_WSS_OWNER,
        "status": "Active", "series": series,
    }


def test_an_eccc_station_is_credited_to_eccc_under_ogl_canada():
    otter_falls = _station(
        "08AA-MET-00003", "ECCC",
        [
            _series("snwd_cm", "snwd", ECCC),
            # Not archived, so not what decides the station's credit.
            _series("air_temp_degc", "temp", "Water Survey of Canada"),
        ],
    )
    p = yukon_station_to_feature(otter_falls)["properties"]
    assert set(UNIVERSAL_FIELDS) <= set(p)
    assert p["data_owner"] == ECCC
    assert p["license"] == OGL_CANADA
    assert p["license_url"].startswith("https://open.canada.ca/")
    assert p["attribution"].startswith(f"{ECCC}, via Yukon Water Data (AquaCache)")


def test_a_yukon_pillow_is_credited_to_the_branch_under_ogl_yukon():
    tagish = _station(
        "09AA-M1", "AWS",
        [
            _series("swe_mm", "swe", YUKON_WSS_OWNER, "hourly"),
            _series("snwd_cm", "snwd", YUKON_WSS_OWNER, "hourly"),
        ],
    )
    p = yukon_station_to_feature(tagish)["properties"]
    assert p["data_owner"] == YUKON_WSS_OWNER
    assert p["license"] == YUKON_LICENSE
    assert "Open Government Licence – Yukon" in p["attribution"]


def test_a_snow_course_has_no_series_and_is_the_branchs_own():
    course = _station("09AA-SC01", "SC", [])
    p = yukon_station_to_feature(course)["properties"]
    assert p["data_owner"] == YUKON_WSS_OWNER
    assert p["license"] == YUKON_LICENSE


def test_an_owner_with_no_recorded_licence_gets_credit_but_no_licence_claim(caplog):
    station = _station(
        "29AB-M9", "AWS", [_series("snwd_cm", "snwd", "Avalanche Canada")]
    )
    with caplog.at_level(logging.WARNING):
        p = yukon_station_to_feature(station)["properties"]
    assert p["data_owner"] == "Avalanche Canada"
    # make_feature drops extras that are None: no licence key at all.
    assert "license" not in p and "license_url" not in p
    assert p["attribution"].startswith("Avalanche Canada, via Yukon Water Data")
    assert "no licence recorded" in caplog.text
