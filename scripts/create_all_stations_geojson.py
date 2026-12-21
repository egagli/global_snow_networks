# -*- coding: utf-8 -*-
"""
create_all_stations_geojson.py
==============================
Build station GeoJSON inventories from all configured clients
(DESIGN.md §6).

Two kinds of output per run:

1. **Per-client GeoJSONs** (``data/inventories/<name>_stations.geojson``,
   one per client) — ALL stations from that source, including periodic
   snow courses, with all available metadata.

2. **``all_snow_stations.geojson``** (repo root) — the combined
   inventory of every station from every client, on the universal
   schema (``UNIVERSAL_FIELDS``).  ``daily_or_better`` marks the
   stations the CSV archive and live map cover; it starts as an
   advertised candidate and the data fetch verifies it
   (``daily_verified``, DESIGN.md §4).

Duplicate stations (same physical site accessible via multiple clients)
are intentional and expected; ``possible_duplicates`` cross-links them
(DESIGN.md §5).  ``code`` is the native station identifier per client.

The ``operator`` field is recorded only when certain — AWDB partner
stations (MSNT/SNOW) get theirs borrowed from a uniquely matching native
twin, never guessed.  SNOTEL stations carry an NRCS air-temperature
bias-correction note fetched live at build time.
"""

from __future__ import annotations

import argparse
import json
import logging
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import requests

from easysnowdata.stations.clients.alberta import AlbertaClient
from easysnowdata.stations.clients.alberta.alberta_client import (
    OPERATORS as ALBERTA_OPERATORS,
    VARIABLES as ALBERTA_VARIABLES,
)
from easysnowdata.stations.clients.awdb import AWDBClient
from easysnowdata.stations.clients.awdb.awdb_client import (
    VARIABLES as AWDB_VARIABLES,
    _AWDB_DURATION_TO_INTERVAL,
)
from easysnowdata.stations.clients.cdec import CDECClient
from easysnowdata.stations.clients.ceaza import CEAZAClient
from easysnowdata.stations.clients.ceaza.ceaza_client import (
    ATTRIBUTION as CEAZA_ATTRIBUTION,
    HOME_URL as CEAZA_HOME_URL,
    OWNERS as CEAZA_OWNERS,
    VARIABLES as CEAZA_VARIABLES,
)
from easysnowdata.stations.clients.cdec.cdec_client import (
    SENSORS as CDEC_SENSORS,
)
from easysnowdata.stations.clients.fmi import FMIClient
from easysnowdata.stations.clients.databc import DataBCClient
from easysnowdata.stations.clients.databc.databc_client import (
    VARIABLES as DATABC_VARIABLES,
)
from easysnowdata.stations.clients.hydroquebec import HydroQuebecClient
from easysnowdata.stations.clients.hydroquebec.hydroquebec_client import (
    DATASET_PAGE as HYDROQUEBEC_DATASET_PAGE,
    LICENSE as HYDROQUEBEC_LICENSE,
    LICENSE_URL as HYDROQUEBEC_LICENSE_URL,
    VARIABLES as HYDROQUEBEC_VARIABLES,
    WINDOW_DAYS as HYDROQUEBEC_WINDOW_DAYS,
)
from easysnowdata.stations.clients.nve import NVEClient
from easysnowdata.stations.clients.nve.nve_client import (
    VARIABLES as NVE_VARIABLES,
    _PARAM_TO_VAR as _NVE_PARAM_TO_VAR,
)
from easysnowdata.stations.clients.slf import SLFClient
from easysnowdata.stations.clients.snih import SNIHClient
from easysnowdata.stations.clients.snih.snih_client import (
    TERMS_URL as SNIH_TERMS_URL,
)
from easysnowdata.stations.clients.slf.slf_client import (
    DATASETS as SLF_DATASET_SPECS,
    VARIABLES as SLF_VARIABLES,
)
from easysnowdata.stations.clients.yukon import YukonClient
from easysnowdata.stations.clients.yukon.yukon_client import (
    VARIABLES as YUKON_VARIABLES,
)

from scripts.get_all_stations_data import (
    USGS_UTC_OFFSETS,
    ceaza_sensor_plan,
    ceaza_user,
    prune_non_daily_duplicates,
)

# Released after the easysnowdata this repo is pinned to; see
# get_all_stations_data for the matching guard.
try:
    from easysnowdata.stations.clients.usgs import USGSClient
    from easysnowdata.stations.clients.usgs.usgs_client import (
        CITATION_DOI as USGS_CITATION_DOI,
        DOC_URL as USGS_DOC_URL,
    )
except ImportError:  # pragma: no cover - depends on the installed release
    USGSClient = None  # type: ignore[assignment,misc]
    USGS_CITATION_DOI = "https://doi.org/10.5066/F7P55KJN"
    USGS_DOC_URL = "https://api.waterdata.usgs.gov/docs/ogcapi/"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent

# Output paths
ALL_STATIONS_OUT = REPO_ROOT / "all_snow_stations.geojson"
# Per-client inventories (DESIGN.md §6.2). They used to sit in the client
# folders; the clients moved to easysnowdata and these did not, because they
# are this repo's layer-2 artefacts rather than part of the access layer.
INVENTORY_DIR = REPO_ROOT / "data" / "inventories"
AWDB_GEOJSON_OUT = INVENTORY_DIR / "awdb_stations.geojson"
CDEC_GEOJSON_OUT = INVENTORY_DIR / "cdec_stations.geojson"
DATABC_GEOJSON_OUT = INVENTORY_DIR / "databc_stations.geojson"
NVE_GEOJSON_OUT = INVENTORY_DIR / "nve_stations.geojson"
YUKON_GEOJSON_OUT = INVENTORY_DIR / "yukon_stations.geojson"
HYDROQUEBEC_GEOJSON_OUT = INVENTORY_DIR / "hydroquebec_stations.geojson"
ALBERTA_GEOJSON_OUT = INVENTORY_DIR / "alberta_stations.geojson"
SLF_GEOJSON_OUT = INVENTORY_DIR / "slf_stations.geojson"
SNIH_GEOJSON_OUT = INVENTORY_DIR / "snih_stations.geojson"
CEAZA_GEOJSON_OUT = INVENTORY_DIR / "ceaza_stations.geojson"
FMI_GEOJSON_OUT = INVENTORY_DIR / "fmi_stations.geojson"
USGS_GEOJSON_OUT = INVENTORY_DIR / "usgs_stations.geojson"

# AWDB networks queried for the all-stations GeoJSON.  SNOW (manual snow
# courses, ~2,700) and MPRC (aerial markers, ~260) carry WTEQ/SNWD at
# semi-monthly/monthly cadence — periodic sites that belong in the
# per-client inventory even though they never qualify as daily.
AWDB_NETWORKS = ["SNTL", "SNTLT", "MSNT", "SCAN", "COOP", "SNOW", "MPRC"]
SNOW_ELEMENTS = ["WTEQ", "SNWD"]

# Batching parameters for AWDB
API_BATCH = 150

# NRCS air temp bias correction JSON
BIAS_CORRECTION_URL = (
    "https://www.wcc.nrcs.usda.gov/ftpref/support/"
    "air_temp_bias/nrcs_air_temp_unbias.json"
)

# Networks that receive bias correction notes
BIAS_NETWORKS = {"SNTL", "SNTLT"}

# Operator lookup by AWDB network code.  SNOW and MPRC are deliberately
# absent: those networks mix NRCS-run and partner-run sites, and the
# operator is only recorded when certain (DESIGN.md §5) — unknown
# operators stay null rather than guessed.
AWDB_NETWORK_OPERATOR: dict[str, str] = {
    "SNTL": "USDA NRCS",
    "SNTLT": "USDA NRCS",
    "MSNT": "USDA NRCS",
    "SCAN": "USDA NRCS/ARS",
    "COOP": "NOAA NWS",
}


# Intervals that qualify a variable as a daily-or-better candidate
_DAILY_INTERVALS = {"daily", "sub_daily", "hourly"}

# ── Universal feature schema (DESIGN.md §6.1) ────────────────────────────────

# Properties present on EVERY feature across all clients — null when the
# source has nothing, never omitted.  Client-specific extras ride along
# and are dropped when None.
UNIVERSAL_FIELDS: tuple[str, ...] = (
    "code",
    "name",
    "latitude",
    "longitude",
    "elevation_m",
    "state",
    "network_code",
    "operator",
    "client",
    "data_provider",
    "status",
    "is_active",
    "begin_date",
    "end_date",
    "earliest_record_date",
    "latest_record_date",
    "station_url",
    "station_image_url",
    "station_camera_url",
    "notes",
    "data_variables",
    "has_daily_swe",
    "has_daily_snwd",
    "daily_or_better",
    "daily_verified",
    "daily_provenance",
    "day_convention",
    "possible_duplicates",
    "metadata_fetched_at",
    "upstream_status",
    "missing_upstream_since",
)

# Human-readable organization/portal behind each access path (DESIGN.md §5)
DATA_PROVIDERS: dict[str, str] = {
    "awdb": "USDA NRCS AWDB",
    "cdec": "CDEC (CA DWR)",
    "databc": "BC Data Catalogue / BC ENV",
    "nve": "NVE HydAPI",
    "yukon": "Yukon Water Data (AquaCache)",
    "hydroquebec": "Hydro-Québec open data (CC BY-NC 4.0)",
    "alberta": "Alberta River Basins (AEPA)",
    "slf": "WSL SLF (measurement-data.slf.ch, EnviDat)",
    "snih": "SNIH / SIPH Argentina (Base de Datos Hidrológica Integrada)",
    "ceaza": "CEAZA-Met (Datos provistos por el laboratorio de meteorología CEAZA)",
    "fmi": "FMI open data (opendata.fmi.fi)",
    "usgs": "USGS Water Data APIs (api.waterdata.usgs.gov)",
}

# Open Government Licence – Yukon, as linked from the Open Yukon dataset pages.
YUKON_LICENSE = "Open Government Licence – Yukon"
YUKON_LICENSE_URL = (
    "https://yukon.ca/en/your-government/open-government/"
    "open-government-licence-yukon"
)
# AquaCache serves other agencies' data beside Yukon's, and ownership is
# per measurement (Ghislain de Laplante, AquaCache, 2026-10-27). The Yukon
# licence and credit cover only Yukon's own; the eight YKEC stations' snow
# depth is ECCC's, published by ECCC under the Open Government Licence –
# Canada.
YUKON_WSS_OWNER = (
    "Yukon Government Department of Environment, Water Science and Stewardship"
)
OGL_CANADA = "Open Government Licence – Canada"
OGL_CANADA_URL = "https://open.canada.ca/en/open-government-licence-canada"
YUKON_OWNER_LICENSES: dict[str, tuple[str, str]] = {
    "Environment and Climate Change Canada": (OGL_CANADA, OGL_CANADA_URL),
}

# Carried on every Alberta feature: the app states no licence, only a
# download disclaimer.
ALBERTA_NOTE = (
    "Alberta River Basins (rivers.alberta.ca) states no licence; its download "
    "disclaimer says the data are provisional, unreviewed and may change. "
    "Read through the endpoints the public page uses (no documented API)."
)

# Canonical operator spellings.  Values of None mean "treat as unknown"
# (DESIGN.md §5: never guess an operator).
OPERATOR_NORMALIZATION: dict[str, str | None] = {
    ".None Specified": None,
    "Natural Resources Conservation Service": "USDA NRCS",
    "BC Ministry of Environment": "BC ENV",
}

# BC snow-station satellite cameras.  The camera pages use opaque
# per-station tokens, so they are tabled here; the authoritative index is
# https://www2.gov.bc.ca/gov/content/environment/air-land-water/water/
# water-science-data/water-data-tools/snow-survey-data/
# snow-station-satellite-cameras (checked 2026-07-28).
_BC_CAMERA_BASE = "https://pvs.nupointsystems.com/api/photo-slider-by-nsn"
BC_CAMERA_URLS: dict[str, str] = {
    "2A31P": _BC_CAMERA_BASE + "?pass=%F3%CB%0A-%F7%0FI6%F2%CDr%AD%F2sq%AD%F2uq%2C%F7u%F15%04%00#images-1",
    "1F04P": _BC_CAMERA_BASE + "?pass=%F3uq%2C%F7%85c%D7%2A0%9D%E5X%0E%00#images-1",
    "1C38P": _BC_CAMERA_BASE + "?pass=%F3%CDJ7%F6uq%AD%F4%CB%8A4%F0%0Bq%AD%F2uq%2C%F7u%094%04%00#images-1",
    "2F08P": _BC_CAMERA_BASE + "?pass=%F3uq%2C%F7%85c%D7%2A0%5D%15j%00%00#images-1",
    "3B26P": _BC_CAMERA_BASE + "?pass=%F3uq%2C%F7%85c%D7%2A0%9D%E5X%01%00#images-1",
    "4A02P": _BC_CAMERA_BASE + "?pass=%F3%CB%8A4%F4sq%AD%F4%0F%894%F0%0Bq%AD%F2uq%2C%F7u%094%00%00#images-1",
    "2D14P": _BC_CAMERA_BASE + "?pass=%F3uq%2C%F7%85c%D7%2A0%5D%95%5E%0E%00#images-1",
    "3A19P": _BC_CAMERA_BASE + "?pass=%F3uq%2C%F7%85c%D7%2A0%1D%12X%0E%00#images-1",
}


def normalize_operator(raw: str | None) -> str | None:
    """Canonicalize an operator string; unknown/junk becomes None."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    return OPERATOR_NORMALIZATION.get(text, text)


def _has_daily_type(data_variables: list[dict], type_str: str) -> bool:
    """Return True if any entry in data_variables has the given type and a
    qualifying daily interval."""
    return any(
        dv.get("type") == type_str
        and dv.get("interval", "").lower() in _DAILY_INTERVALS
        for dv in data_variables
    )


def _awdb_data_variables(station: dict) -> list[dict]:
    """Build the data_variables list for an AWDB station from stationElements.

    AWDB reports a period of record per element, so ``begin_date`` /
    ``end_date`` are populated here; ``n_obs`` is unknown from metadata
    alone and stays null (DESIGN.md §6.1).
    """
    seen: set[tuple] = set()
    dvars: list[dict] = []
    for el in station.get("stationElements", []):
        code = str(el.get("elementCode") or "").strip()
        if not code:
            continue
        dur_name = str(el.get("durationName") or "DAILY").upper()
        interval = _AWDB_DURATION_TO_INTERVAL.get(dur_name)
        if interval is None:
            # Unknown durations must not leak source vocabulary into the
            # inventory (DESIGN.md §3.3) — 5,772 'calendar_year' entries
            # once did exactly that.
            logger.warning(
                "AWDB station %s element %s has unmapped duration %r — "
                "skipping data_variables entry",
                station.get("stationTriplet"), code, dur_name,
            )
            continue
        key = (code, interval)
        if key in seen:
            continue
        seen.add(key)
        var_info = AWDB_VARIABLES.get(code, {})
        units = (
            var_info.get("output_units")
            or el.get("originalUnitCode", "")
        )
        end_raw = (el.get("endDate") or "")[:10]
        dvars.append({
            "name": code,
            "type": var_info.get("type", "other"),
            "interval": interval,
            "units": units,
            "description": var_info.get("description", ""),
            "notes": var_info.get("notes", ""),
            "begin_date": (el.get("beginDate") or "")[:10] or None,
            # 2100-01-01 is AWDB's "still recording" sentinel
            "end_date": (
                None if end_raw.startswith("2100") else end_raw or None
            ),
            "n_obs": None,
        })
    return dvars


#: CDEC duration code → interval (DESIGN.md §3.3), as easysnowdata's
#: CDECClient labels its records ("E", event: irregular readings).
CDEC_DURATION_INTERVALS: dict[str, str] = {
    "D": "daily", "H": "hourly", "E": "sub_daily", "M": "monthly",
}


def _cdec_data_variables(station: dict) -> list[dict]:
    """Build the data_variables list for a CDEC station from its sensor list.

    CDEC's station reports advertise snow sensors (3/18/82) on manual snow
    courses even though those sites have no continuous record, so sensor
    presence alone must not imply a daily interval.  Snow pillows (and
    other non-course stations) are daily *candidates*; manual courses
    without a pillow get ``periodic``.  The data fetch is the final
    authority on what is actually daily (DESIGN.md §4).
    """
    course_only = bool(
        station.get("is_snow_course") and not station.get("is_snow_pillow")
    )
    interval = "periodic" if course_only else "daily"
    # easysnowdata >= 0.3.7 records the CDEC durations each sensor is
    # recorded at (staSearch dur=D/H/E/M).  With them, a sensor is daily
    # only if CDEC records it daily: ~340 of ~560 snow stations are monthly
    # courses and 74 record hourly or event data only, and all of them used
    # to be advertised daily here.  Without them (older clients, or a
    # failed duration search) the course/pillow rule above stands.
    durations = station.get("sensor_durations")
    dvars: list[dict] = []
    for sensor in station.get("sensors", []):
        if isinstance(sensor, dict):
            sensor = sensor.get("sensor_num")
        try:
            snum = int(sensor)
        except (TypeError, ValueError):
            continue
        sinfo = CDEC_SENSORS.get(snum, {})
        if not sinfo:
            continue
        if durations is not None:
            codes = durations.get(snum) or durations.get(str(snum)) or []
            intervals = [CDEC_DURATION_INTERVALS[c] for c in codes
                         if c in CDEC_DURATION_INTERVALS] or ["periodic"]
        else:
            intervals = [interval]
        for sensor_interval in intervals:
            dvars.append({
                "name": sinfo.get("short_name", str(snum)),
                "type": sinfo.get("type", "other"),
                "interval": sensor_interval,
                "units": sinfo.get("output_units", ""),
                "description": sinfo.get("description", ""),
                "notes": sinfo.get("notes", ""),
                "begin_date": None,
                "end_date": None,
                "n_obs": None,
            })
    # Snow courses with no sensors listed still have periodic manual SWE
    if not dvars and station.get("is_snow_course"):
        dvars.append({
            "name": "SWE (manual)",
            "type": "swe",
            "interval": "periodic",
            "units": "cm",
            "description": "Manually measured snow water equivalent.",
            "notes": "Snow course — periodic survey only.",
            "begin_date": None,
            "end_date": None,
            "n_obs": None,
        })
    return dvars


def _databc_data_variables(station: dict) -> list[dict]:
    """Build the data_variables list for a DataBC station."""
    station_type = station.get("station_type", "ASWS")
    dvars: list[dict] = []
    for key, vinfo in DATABC_VARIABLES.items():
        source = vinfo.get("source", "")
        # Assign interval based on source and station type
        if "ASWS" in source and station_type == "ASWS":
            if "daily" in source.lower() or "SWDaily" in source:
                interval = "daily"
            elif "hourly" in source.lower() or (
                "SW.csv" in source and "SWDaily" not in source
            ):
                interval = "hourly"
            else:
                interval = "daily"
            # Variables with no archive (current season only) — still daily
        elif "MSS" in source and station_type == "MSS":
            interval = "periodic"
        else:
            continue
        # Convert swe_mm units note: returned as cm by get_data()
        units = "cm" if key == "swe_mm" else vinfo.get("units", "")
        dvars.append({
            "name": key,
            "type": vinfo.get("type", "other"),
            "interval": interval,
            "units": units,
            "description": vinfo.get("description", ""),
            "notes": vinfo.get("notes", ""),
            "begin_date": None,
            "end_date": None,
            "n_obs": None,
        })
    return dvars


# ── Air temperature bias correction ──────────────────────────────────────────

def fetch_bias_table() -> dict[str, dict]:
    """
    Fetch the NRCS SNOTEL air temperature bias correction table.

    Returns
    -------
    dict
        Keyed by station triplet (e.g. ``"303:CO:SNTL"``).  Each value is
        the full record with ``status`` (``"Complete"`` or ``"Biased"``),
        ``beginDate``, and ``endDate``.
    """
    try:
        resp = requests.get(BIAS_CORRECTION_URL, timeout=30)
        resp.raise_for_status()
        records = resp.json()
        return {r["stationTriplet"]: r for r in records}
    except Exception as exc:
        logger.warning(
            "Could not fetch air temp bias table: %s — notes will be empty",
            exc,
        )
        return {}


def bias_note(triplet: str | None, bias_table: dict) -> str:
    """Return a human-readable bias correction note for a SNOTEL triplet."""
    if not triplet or not bias_table:
        return ""
    entry = bias_table.get(str(triplet))
    if not entry:
        return ""
    status = entry.get("status", "")
    if status == "Complete":
        begin = (entry.get("beginDate") or "")[:10]
        end_raw = (entry.get("endDate") or "")[:10]
        end_str = "ongoing" if end_raw.startswith("2100") else end_raw
        return (
            f"NRCS air temperature bias correction applied: "
            f"{begin} to {end_str}"
        )
    if status == "Biased":
        return "NRCS air temperature bias correction not yet applied"
    return ""


# ── Unit conversions ──────────────────────────────────────────────────────────

def ft_to_m(feet: float | int | None) -> float | None:
    if feet is None:
        return None
    return round(float(feet) * 0.3048, 1)


def triplet_to_code(triplet: str | None) -> str:
    if not triplet:
        return ""
    return str(triplet).replace(":", "_")


def _awdb_is_active(end_date: str | None) -> bool:
    """AWDB marks active stations with a far-future endDate sentinel
    (2100-01-01) rather than a null endDate, so ``not endDate`` is wrong
    for every AWDB station.  A station is active while its period of
    record extends to today or beyond."""
    if not end_date:
        return True
    return str(end_date)[:10] >= date.today().isoformat()


# ── GeoJSON helpers ───────────────────────────────────────────────────────────

# ── Day convention (DESIGN.md §4.1) ──────────────────────────────────────────
#
# What one dated value in a station's CSV is: a reading at a clock time, or
# a statistic over a day in a stated zone. Networks differ by up to a day:
# a SNOTEL value dated D is the 00:00 PST reading that opens D, a CDEC
# value dated D the 05:00 Pacific reading of D, a DataBC value the 16:00
# UTC (08:00 PST) reading of D. Grammar:
#   "instant HH:MM <zone>"   one reading at that clock time on the dated day
#   "<stat> of day <zone>"   mean / median / first / last over that day
#   "manual morning reading", or "unknown" where no source states it.
# <zone> is an IANA name (DST applies) or a fixed UTC offset.
DAY_CONVENTIONS: dict[str, str] = {
    # TSTool's AWDB reference: SNOTEL daily SWE is the midnight value in
    # PST; the client asks AWDB for periodRef=START, so it is dated with
    # the day that midnight opens.
    "awdb:SNTL": "instant 00:00 UTC-08:00",
    "awdb:SNTLT": "instant 00:00 UTC-08:00",
    "awdb:SCAN": "instant 00:00 UTC-08:00",
    # Checked first-hand: CDEC's daily (D) SWE at Dana Meadows equals the
    # hourly 05:00 reading (OBS DATE 0500), 2024-03-10 and 03-11.
    "cdec": "instant 05:00 America/Los_Angeles",
    # Sites without a daily series: the mean of their hourly or event
    # readings over the day as CDEC dates them (Pacific local time).  Set
    # by cdec_station_to_feature, not looked up by network.
    "cdec:resampled": "mean of day America/Los_Angeles",
    "databc": "instant 16:00 UTC",
    # HydAPI resolution 1440 is a daily mean; its day boundary is not
    # documented.
    "nve": "mean of day (boundary not documented)",
    "yukon": "mean of day UTC-07:00",
    "hydroquebec": "last of day America/Toronto",
    "alberta": "mean of day UTC-07:00",
    "slf:IMIS": "median of 24 h, stamped 00:00 UTC",
    "slf:BEOB": "manual morning reading",
    "ceaza": "mean of day UTC-04:00",
    # Validated days keep the day's first value; the raw telemetry after
    # snih_validated_through is a filtered median of the day.
    "snih": "first of day UTC-03:00 (validated); median of day UTC-03:00 (raw)",
    # Checked first-hand: FMI's daily `snow` at Sodankylä Tähtelä and
    # Helsinki Kaisaniemi equals the hourly `snow_aws` reading at 06:00 UTC
    # (15 days, January-April 2024). Manual stations' reading time is not
    # stated, so they stay "unknown".
    "fmi:FMI_AWS": "instant 06:00 UTC",
    # USGS daily values (two depth stations): the API does not state their
    # day boundary. Stations without one: the mean of their hourly readings
    # over the station's standard-time day, set by usgs_station_to_feature
    # from the keys below.
    "usgs": "unknown",
    **{
        f"usgs:resampled:{zone}": f"mean of day UTC{hours:+03d}:00"
        for zone, hours in USGS_UTC_OFFSETS.items()
    },
}


def day_convention(props: dict[str, Any]) -> str:
    """The ``day_convention`` of a feature, from its client and network.

    Alaska SNOTEL/SCAN sites report in Yukon Standard Time (UTC-9) rather
    than PST. Anything not in :data:`DAY_CONVENTIONS` is ``"unknown"``.
    """
    client = str(props.get("client") or "")
    network = str(props.get("network_code") or "")
    found = DAY_CONVENTIONS.get(f"{client}:{network}") or DAY_CONVENTIONS.get(
        client
    )
    if found is None:
        return "unknown"
    if client == "awdb" and props.get("state") == "AK":
        return found.replace("UTC-08:00", "UTC-09:00")
    return found


def make_feature(
    lon: float | None,
    lat: float | None,
    props: dict[str, Any],
) -> dict:
    """Build a GeoJSON feature enforcing the universal schema.

    Universal fields (DESIGN.md §6.1) are always present — null when the
    source has nothing.  Client-specific extras are kept only when
    non-null.
    """
    properties: dict[str, Any] = {
        k: props.get(k) for k in UNIVERSAL_FIELDS
    }
    for k, v in props.items():
        if k not in UNIVERSAL_FIELDS and v is not None:
            properties[k] = v
    properties["day_convention"] = props.get("day_convention") or day_convention(
        properties
    )
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [lon, lat]},
        "properties": properties,
    }


# Old-schema → new-schema property renames, for upgrading features read
# from a previously committed inventory (fallback paths).
_LEGACY_RENAMES: dict[str, str] = {
    "Operator": "operator",
    "networkCode": "network_code",
    "isActive": "is_active",
    "beginDate": "begin_date",
    "endDate": "end_date",
    "dailySWE": "has_daily_swe",
    "dailySnowDepth": "has_daily_snwd",
}


def upgrade_legacy_feature(feature: dict) -> dict:
    """Upgrade a pre-2026-07 feature to the universal schema in place.

    Used when a source outage forces a fallback to a previously
    committed inventory that may predate the schema migration — the
    merged file must never mix vocabularies.
    """
    props = feature.get("properties", {})
    if "network_code" in props and "operator" in props:
        return feature  # already new-schema
    for old, new in _LEGACY_RENAMES.items():
        if old in props and new not in props:
            props[new] = props.pop(old)
        else:
            props.pop(old, None)
    props["operator"] = normalize_operator(props.get("operator"))
    props["data_provider"] = DATA_PROVIDERS.get(props.get("client"))
    if props.get("daily_or_better") is None:
        props["daily_or_better"] = bool(
            props.get("has_daily_swe") or props.get("has_daily_snwd")
        )
    if props.get("daily_provenance") is None:
        props["daily_provenance"] = (
            "native" if props["daily_or_better"] else "none"
        )
    # Old data_variables entries used a pre-enum vocabulary and lacked
    # the period-of-record keys
    legacy_intervals = {"non-daily": "instantaneous",
                        "calendar_year": "annual"}
    for dv in props.get("data_variables") or []:
        iv = str(dv.get("interval", "")).lower()
        dv["interval"] = legacy_intervals.get(iv, iv)
        dv.setdefault("begin_date", None)
        dv.setdefault("end_date", None)
        dv.setdefault("n_obs", None)
    # Pre-migration bloat fields with no place in the new schema
    for stale in ("snowElements", "elementCodes", "variables_daily",
                  "variables_hourly", "elevation_ft", "stationId",
                  "april1_avg_swe_in", "csv_path", "updated_date"):
        props.pop(stale, None)
    lon, lat = props.get("longitude"), props.get("latitude")
    return make_feature(lon, lat, props)


# ── Duplicate annotation (DESIGN.md §5) ──────────────────────────────────────

def _haversine_m(lat1, lon1, lat2, lon2) -> float:
    import math
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = (math.sin(dp / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2)
    return 2 * r * math.asin(math.sqrt(a))


def _access_path(props: dict) -> tuple:
    """What makes two features separate routes to a station (DESIGN.md §5).

    Usually the client.  SLF serves several datasets through one client,
    each with its own station ids — an IMIS station and a manual study plot
    can stand on the same site (Weissfluhjoch WFJ2 / 5WJ0) — so for SLF the
    dataset is part of the access path.
    """
    return props.get("client"), props.get("slf_dataset")


def annotate_possible_duplicates(
    features: list[dict],
    near_m: float = 1000.0,
    name_match_m: float = 5000.0,
) -> int:
    """Cross-link likely duplicate stations across clients.

    The same physical site appearing once per access path is intentional
    (DESIGN.md §5); this makes the links explicit instead of leaving
    consumers to rediscover them.  Two features from *different* clients
    are candidates when they are within ``near_m`` metres, or within
    ``name_match_m`` metres with the same case-folded name.  Each side
    gets a ``possible_duplicates`` list of ``{code, client, distance_m}``.
    "Different clients" means different access paths (:func:`_access_path`),
    so co-located SLF datasets are linked too.
    """
    # Grid-bucket at ~0.1° so only nearby pairs are compared
    cell = 0.1
    grid: dict[tuple[int, int], list[int]] = {}
    for idx, f in enumerate(features):
        p = f["properties"]
        lat, lon = p.get("latitude"), p.get("longitude")
        if lat is None or lon is None:
            continue
        grid.setdefault((int(lat // cell), int(lon // cell)), []).append(idx)

    links: dict[int, list[dict]] = {}
    seen_pairs: set[tuple[int, int]] = set()
    for (gy, gx), members in grid.items():
        neighborhood: list[int] = []
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                neighborhood.extend(grid.get((gy + dy, gx + dx), []))
        for i in members:
            pi = features[i]["properties"]
            for j in neighborhood:
                if j <= i:
                    continue
                pj = features[j]["properties"]
                if _access_path(pi) == _access_path(pj):
                    continue
                pair = (i, j)
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
                d = _haversine_m(
                    pi["latitude"], pi["longitude"],
                    pj["latitude"], pj["longitude"],
                )
                same_name = (
                    str(pi.get("name") or "").casefold().strip()
                    == str(pj.get("name") or "").casefold().strip()
                    and str(pi.get("name") or "").strip() != ""
                )
                if d <= near_m or (same_name and d <= name_match_m):
                    links.setdefault(i, []).append({
                        "code": pj.get("code"),
                        "client": pj.get("client"),
                        "distance_m": round(d),
                    })
                    links.setdefault(j, []).append({
                        "code": pi.get("code"),
                        "client": pi.get("client"),
                        "distance_m": round(d),
                    })

    for idx, dups in links.items():
        features[idx]["properties"]["possible_duplicates"] = sorted(
            dups, key=lambda x: x["distance_m"]
        )
    return len(links)


def borrow_operators_from_twins(features: list[dict]) -> int:
    """Fill unknown operators from a uniquely matching native twin.

    AWDB labels partner stations (MSNT/SNOW) with no trustworthy
    operator.  When such a feature has exactly one possible duplicate
    from another client and that twin declares an operator, the twin's
    value is authoritative for the same physical site (DESIGN.md §5 —
    correction only when certain).
    """
    by_key = {
        (f["properties"].get("client"), f["properties"].get("code")): f
        for f in features
    }
    borrowed = 0
    for f in features:
        p = f["properties"]
        if p.get("operator") or p.get("client") != "awdb":
            continue
        dups = p.get("possible_duplicates") or []
        if len(dups) != 1:
            continue
        twin = by_key.get((dups[0]["client"], dups[0]["code"]))
        if twin is None:
            continue
        twin_op = twin["properties"].get("operator")
        if not twin_op:
            continue
        p["operator"] = twin_op
        note = (
            f"Operator taken from {dups[0]['client']} twin "
            f"{dups[0]['code']} ({dups[0]['distance_m']} m away)."
        )
        p["notes"] = f"{p.get('notes') or ''} {note}".strip()
        borrowed += 1
    return borrowed


def drop_invalid_coordinates(features: list[dict]) -> list[dict]:
    """Drop merged-inventory features with unusable coordinates.

    Catches null-island placeholders such as CDEC's ``TST``
    ("SNOW SURVEYS TEST STATION" at 0, 0) and features with missing
    coordinates.  Per-client GeoJSONs keep every station; this filter
    applies only to the merged daily inventory that drives the map and
    data pipeline.
    """
    kept: list[dict] = []
    for f in features:
        p = f.get("properties", {})
        lat, lon = p.get("latitude"), p.get("longitude")
        if lat is None or lon is None or (lat == 0 and lon == 0):
            logger.warning(
                "Dropping %s station %s (%s) from merged inventory: "
                "invalid coordinates lat=%r lon=%r",
                p.get("client"), p.get("code"), p.get("name"), lat, lon,
            )
            continue
        kept.append(f)
    return kept


def keep_previous_if_empty(
    client_name: str,
    geojson_path: Path,
    all_feats: list[dict],
    daily_feats: list[dict],
) -> tuple[list[dict], list[dict], bool]:
    """Fall back to the last saved inventory when a client fetch is empty.

    A source outage (e.g. BC OpenMaps WFS timing out from GitHub runners,
    2026-07-03) must never overwrite a good station inventory with an
    empty one, nor silently drop the client from the merged daily file.
    Reuses the previously committed per-client GeoJSON and derives the
    daily subset from its has_daily_swe/has_daily_snwd properties.

    Returns ``(all_features, daily_features, fresh)``.  ``fresh`` is False
    when the previous inventory was reused — the caller should then skip
    rewriting the per-client file so it keeps its original metadata.
    """
    if all_feats:
        return all_feats, daily_feats, True
    try:
        with geojson_path.open(encoding="utf-8") as fp:
            previous = json.load(fp).get("features") or []
    except (OSError, json.JSONDecodeError) as exc:
        previous = []
        logger.error("[%s] Could not read previous inventory %s: %s",
                     client_name, geojson_path, exc)
    if not previous:
        logger.error(
            "[%s] Fetch returned 0 stations and there is no previous "
            "inventory to fall back on — client will be missing from "
            "the merged GeoJSON", client_name,
        )
        return all_feats, daily_feats, False
    # The previous file may predate the schema migration — the merged
    # inventory must never mix vocabularies.
    previous = [upgrade_legacy_feature(f) for f in previous]
    daily = [
        f for f in previous
        if f.get("properties", {}).get("has_daily_swe")
        or f.get("properties", {}).get("has_daily_snwd")
    ]
    logger.error(
        "[%s] Fetch returned 0 stations — KEEPING PREVIOUS inventory "
        "(%d stations, %d daily) from %s",
        client_name, len(previous), len(daily), geojson_path.name,
    )
    return previous, daily, False


def write_geojson(
    path: Path,
    features: list[dict],
    metadata: dict,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fc = {
        "type": "FeatureCollection",
        "metadata": metadata,
        "features": features,
    }
    # Atomic: these are multi-MB tracked files — an interrupt mid-write
    # must not leave a truncated inventory behind.
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(fc, f, indent=2)
    tmp_path.replace(path)
    logger.info("  Written %s (%d features)", path, len(features))


_RECORD_DATE_FIELDS = (
    "earliest_record_date",
    "latest_record_date",
    "csv_refreshed_at_utc",
)

# Probe-verified fields also carried forward across rebuilds — the data
# fetch is the authority on these (DESIGN.md §4), so a metadata rebuild
# must not reset them to advertised candidates.  ``has_daily_swe`` /
# ``has_daily_snwd`` deliberately stay *advertised* (rebuilt from source
# metadata every run) so a station that newly advertises daily data gets
# probed again even after a failed verification.
_VERIFIED_FIELDS = (
    "daily_or_better",
    "daily_verified",
    "daily_provenance",
)


def carry_forward_record_dates(
    previous_path: Path, features: list[dict]
) -> int:
    """Preserve CSV-derived record dates across inventory rebuilds.

    Stage 2 (get_all_stations_data) stamps ``earliest_record_date`` /
    ``latest_record_date`` / ``csv_refreshed_at_utc`` onto the merged
    inventory from actual CSV content.  This script rebuilds the inventory
    from source metadata every run and would otherwise wipe those fields
    each morning.  Fields are carried forward per (client, code); the
    next data refresh overwrites them with fresher values.
    """
    try:
        with previous_path.open(encoding="utf-8") as fp:
            previous = json.load(fp).get("features") or []
    except (OSError, json.JSONDecodeError):
        return 0
    prev_by_key: dict[tuple, dict] = {}
    for f in previous:
        p = f.get("properties", {})
        prev_by_key[(p.get("client"), p.get("code"))] = p
    applied = 0
    for f in features:
        p = f.get("properties", {})
        prev = prev_by_key.get((p.get("client"), p.get("code")))
        if prev is None:
            continue
        touched = False
        for k in _RECORD_DATE_FIELDS:
            if p.get(k) is None and prev.get(k) is not None:
                p[k] = prev[k]
                touched = True
        # The probe's verdict is authoritative until the next probe
        if prev.get("daily_verified"):
            for k in _VERIFIED_FIELDS:
                if prev.get(k) is not None:
                    p[k] = prev[k]
            touched = True
        if touched:
            applied += 1
    return applied


# A share of one client's previous stations vanishing in a single rebuild
# that is more likely a partial upstream response than real retirements.
# They are retained either way; this only makes the log say so loudly.
_VANISH_WARN_FRACTION = 0.10


def _missing_note(client: str, since: str) -> str:
    return (
        f"Not in the {client} station list since {since}; retained with "
        f"its archived record (DESIGN.md §6.4)."
    )


# Clients whose station list is assembled from several separately fetched
# sources, keyed by the property that says which source a feature came
# from.  When *every* previous feature of one source is absent at once, that
# source failed this run (SLF's IMIS and study-plot lists both returned 503
# on 2026-10-22; Yukon's continuous-series listing failed the same night and
# its client returned the snow courses alone).  Such a group is carried
# forward unmarked, like a whole-client outage, not marked missing.
SOURCE_GROUP_KEYS: dict[str, str] = {
    "slf": "slf_dataset",
    "yukon": "station_type",
}


def _source_group(props: dict) -> tuple:
    client = props.get("client")
    key = SOURCE_GROUP_KEYS.get(client)
    return (client, props.get(key) if key else None)


def retain_vanished_stations(
    previous_path: Path, features: list[dict], today: str
) -> int:
    """Keep stations that vanished upstream in the inventory (DESIGN.md §6.4).

    The inventory is rebuilt from source station lists every run, so a
    station its source stops listing would otherwise drop out of
    ``all_snow_stations.geojson``, the map and the Zarr store, leaving its
    CSV an orphan.  Every feature of the previously committed inventory
    whose (client, code) is absent from *features* is carried forward
    with its record dates and probe verdict, marked
    ``upstream_status = "missing"`` with ``missing_upstream_since`` (the
    first rebuild that missed it, kept across rebuilds) and a note.  The
    refresh does not fetch missing stations (``is_fetch_candidate``).

    A station that reappears upstream is fresh again: the new feature
    wins and carries no missing markers.  A client with **no** features
    in this rebuild (skipped, or an outage with nothing to fall back on)
    has its previous features carried forward unmarked — that is an
    outage, not a retirement.  The same holds for one source of a
    multi-source client (:data:`SOURCE_GROUP_KEYS`) that is entirely
    absent: an SLF dataset, a Yukon station type.

    Stamps ``upstream_status = "listed"`` on every fresh feature and
    appends the retained ones to *features* in place.  Returns the number
    of features marked missing.
    """
    for f in features:
        p = f.setdefault("properties", {})
        p["upstream_status"] = "listed"
        p["missing_upstream_since"] = None
    try:
        with previous_path.open(encoding="utf-8") as fp:
            previous = json.load(fp).get("features") or []
    except (OSError, json.JSONDecodeError):
        return 0
    fresh = {
        (f["properties"].get("client"), f["properties"].get("code"))
        for f in features
    }
    clients_present = {client for client, _ in fresh}
    groups_present = {_source_group(f["properties"]) for f in features}
    prev_by_client = Counter(
        f.get("properties", {}).get("client") for f in previous
    )
    missing = 0
    outage: Counter = Counter()
    vanished: Counter = Counter()
    for f in previous:
        p = f.get("properties", {})
        client, code = p.get("client"), p.get("code")
        if (client, code) in fresh:
            continue
        f = upgrade_legacy_feature(f)
        p = f["properties"]
        if client not in clients_present:
            # Whole client absent this run: keep its last state as it was.
            outage[client] += 1
            features.append(f)
            continue
        group = _source_group(p)
        if group[1] is not None and group not in groups_present:
            # One whole source of the client absent: also an outage.
            outage[f"{client} ({group[1]})"] += 1
            features.append(f)
            continue
        if p.get("upstream_status") != "missing":
            p["upstream_status"] = "missing"
            p["missing_upstream_since"] = today
            note = _missing_note(client, today)
            existing = p.get("notes") or ""
            p["notes"] = f"{existing} {note}".strip()
            vanished[client] += 1
        missing += 1
        features.append(f)
    for client, n in outage.items():
        logger.error(
            "[%s] no stations in this rebuild — carried its %d previous "
            "features forward unchanged", client, n,
        )
    for client, n in vanished.items():
        level = (
            logging.ERROR
            if n > _VANISH_WARN_FRACTION * prev_by_client[client]
            else logging.WARNING
        )
        logger.log(
            level,
            "[%s] %d station(s) newly missing from the source station "
            "list — retained as upstream_status=missing (DESIGN.md §6.4)",
            client, n,
        )
    return missing


# ── AWDB workflow ─────────────────────────────────────────────────────────────

def awdb_station_url(station: dict) -> str:
    network = str(station.get("networkCode") or "")
    if network not in {"SNTL", "SNTLT"}:
        return ""
    sid = station.get("stationId")
    if not sid:
        return ""
    return f"https://wcc.sc.egov.usda.gov/nwcc/site?sitenum={sid}"


def awdb_image_url(station: dict) -> str:
    network = str(station.get("networkCode") or "")
    if network not in {"SNTL", "SNTLT"}:
        return ""
    sid = str(station.get("stationId") or "").strip()
    if not sid or not sid.isdigit():
        return ""
    return f"https://www.wcc.nrcs.usda.gov/siteimages/{sid}.jpg"


def _daily_candidate_props(data_vars: list[dict]) -> dict[str, Any]:
    """Advertised daily-or-better flags shared by every client's builder.

    These are *candidates* from source metadata; the data fetch verifies
    them (DESIGN.md §4) and stamps ``daily_verified`` accordingly.
    """
    has_swe = _has_daily_type(data_vars, "swe")
    has_snwd = _has_daily_type(data_vars, "snwd")
    return {
        "data_variables": data_vars,
        "has_daily_swe": has_swe,
        "has_daily_snwd": has_snwd,
        "daily_or_better": has_swe or has_snwd,
        "daily_verified": False,
        "daily_provenance": "native" if (has_swe or has_snwd) else "none",
    }


def awdb_station_to_feature(
    station: dict,
    bias_table: dict,
) -> dict:
    """Convert an AWDB station dict to a GeoJSON feature."""
    lon = station.get("longitude")
    lat = station.get("latitude")
    triplet = station.get("stationTriplet")
    code = triplet_to_code(triplet)
    network = str(station.get("networkCode") or "")

    # Notes: bias correction for SNOTEL networks
    notes = ""
    if network in BIAS_NETWORKS:
        notes = bias_note(triplet, bias_table)

    props: dict[str, Any] = {
        "code": code,
        "awdb_station_triplet": triplet,
        "awdb_station_id": station.get("stationId"),
        "network_code": network,
        "name": station.get("name"),
        "state": station.get("stateCode"),
        "county": station.get("countyName"),
        "huc": station.get("huc"),
        "latitude": lat,
        "longitude": lon,
        "elevation_m": ft_to_m(station.get("elevation")),
        "begin_date": (station.get("beginDate") or "")[:10] or None,
        "end_date": (station.get("endDate") or "")[:10] or None,
        "is_active": _awdb_is_active(station.get("endDate")),
        "status": (
            "Active" if _awdb_is_active(station.get("endDate"))
            else "Inactive"
        ),
        "operator": AWDB_NETWORK_OPERATOR.get(network),
        "client": "awdb",
        "data_provider": DATA_PROVIDERS["awdb"],
        "notes": notes or None,
        "station_url": awdb_station_url(station) or None,
        "station_image_url": awdb_image_url(station) or None,
        "station_camera_url": None,
        "metadata_fetched_at": date.today().isoformat(),
    }
    props.update(_daily_candidate_props(_awdb_data_variables(station)))

    return make_feature(lon, lat, props)


def run_awdb_workflow(
    bias_table: dict,
) -> tuple[list[dict], list[dict]]:
    """
    Fetch AWDB stations and return (all_features, daily_features).

    ``all_features``   — ALL AWDB stations with any WTEQ/SNWD element at
                         ANY duration — including periodic snow courses
                         (SNOW) and aerial markers (MPRC) — for
                         data/inventories/awdb_stations.geojson.
    ``daily_features`` — the subset with daily-or-better WTEQ/SNWD
                         (for all_snow_stations.geojson).
    """
    client = AWDBClient()

    print("=" * 60)
    print("[AWDB] Fetching station list")
    all_stations = client.get_stations(
        networks=AWDB_NETWORKS, active_only=False
    )
    print(f"  Raw stations: {len(all_stations):,}")
    all_triplets = [s["stationTriplet"] for s in all_stations]

    print("[AWDB] Filtering to stations with WTEQ/SNWD at any duration")
    snow_metadata: list[dict] = []
    batches = [
        all_triplets[i: i + API_BATCH]
        for i in range(0, len(all_triplets), API_BATCH)
    ]
    for i, batch in enumerate(batches, 1):
        print(
            f"  Batch {i}/{len(batches)} ({len(batch)} triplets)...",
            end=" ",
            flush=True,
        )
        results = client.get_metadata(
            triplets=batch,
            elements=SNOW_ELEMENTS,
            durations="*",
            active_only=False,
        )
        kept = [s for s in results if s.get("stationElements")]
        snow_metadata.extend(kept)
        print(f"kept {len(kept)}")

    print(
        f"  Stations with WTEQ/SNWD: {len(snow_metadata):,}  "
        f"({dict(Counter(s['networkCode'] for s in snow_metadata))})"
    )

    print("[AWDB] Fetching full metadata for variable inventories")
    eligible = [s["stationTriplet"] for s in snow_metadata]
    print(
        f"  Requesting {len(eligible):,} triplets with adaptive fallback batching..."
    )
    full_meta = client.get_metadata(
        triplets=eligible,
        elements="*",
        durations="*",
        include_forecast_point=True,
        include_reservoir=True,
        active_only=False,
    )
    print(f"  Fetched {len(full_meta):,} full-metadata station records")

    # Per-client GeoJSON: all stations with full metadata
    all_features = [
        awdb_station_to_feature(s, bias_table) for s in full_meta
    ]

    # Merged daily inventory: only daily-or-better WTEQ/SNWD
    daily_features = [
        f for f in all_features
        if f["properties"].get("has_daily_swe")
        or f["properties"].get("has_daily_snwd")
    ]
    print(
        f"  Daily-or-better stations: {len(daily_features):,} of "
        f"{len(all_features):,}"
    )

    return all_features, daily_features


# ── CDEC workflow ─────────────────────────────────────────────────────────────

def cdec_station_to_feature(station: dict) -> dict:
    """Convert a CDEC station dict to a GeoJSON feature."""
    sid = str(station.get("station_id") or "").strip()
    lat = station.get("latitude")
    lon = station.get("longitude")
    elev_ft = station.get("elevation_ft")

    april1_in = station.get("april1_avg_swe_in")
    props: dict[str, Any] = {
        "code": sid,
        "name": station.get("name", ""),
        "latitude": lat,
        "longitude": lon,
        "elevation_m": ft_to_m(elev_ft),
        "state": "CA",
        "river_basin": station.get("river_basin") or None,
        "county": station.get("county") or None,
        "operator": normalize_operator(
            station.get("operator")
            or station.get("measuring_agency")
        ),
        "client": "cdec",
        "data_provider": DATA_PROVIDERS["cdec"],
        "network_code": "CCSS",
        "notes": None,
        "status": None,
        "is_active": None,
        "begin_date": None,
        "end_date": None,
        "is_snow_course": station.get("is_snow_course", False),
        "is_snow_pillow": station.get("is_snow_pillow", False),
        "sensors": station.get("sensors", []),
        "station_url": station.get(
            "station_url",
            f"https://cdec.water.ca.gov/dynamicapp/staMeta"
            f"?station_id={sid}",
        ),
        "station_image_url": None,
        "station_camera_url": None,
        "april1_avg_swe_cm": (
            round(april1_in * 2.54, 1) if april1_in is not None else None
        ),
        "course_number": station.get("course_number"),
        "measuring_agency": station.get("measuring_agency"),
        "metadata_fetched_at": date.today().isoformat(),
    }
    dvars = _cdec_data_variables(station)
    props.update(_daily_candidate_props(dvars))
    # Where the archive's daily values come from: CDEC's own daily series
    # when a snow sensor is recorded daily; otherwise the mean of its
    # hourly, or else event (~15-minute), readings over the day as CDEC
    # dates them (DESIGN.md §4: resample only without a native daily).
    # The 74 sites this applies to on 2026-11-05 are mostly wireless
    # snow-depth sensor nodes (UC Davis, UC Merced, CW3E, EBMUD).
    source = cdec_daily_source(dvars)
    props["cdec_daily_source"] = source
    if source != "native" and props.get("daily_or_better"):
        props["daily_provenance"] = source
        props["day_convention"] = DAY_CONVENTIONS["cdec:resampled"]
        props["notes"] = (
            "No daily series at CDEC: daily values are the mean of its "
            f"{'hourly' if source == 'resampled_hourly' else 'event (~15-minute)'} "
            "readings over the day as CDEC dates them. Raw, unvalidated "
            "sensor data: values outside 0–15 m are dropped and isolated "
            "one-day spikes removed, but sustained sensor errors remain."
        )

    return make_feature(lon, lat, props)


def cdec_daily_source(dvars: list[dict]) -> str:
    """``native``, ``resampled_hourly`` or ``resampled_sub_daily``: where a
    CDEC station's daily snow values come from (``native`` also when it
    has no sub-daily snow series either)."""
    snow = [d for d in dvars if d.get("type") in ("swe", "snwd")]
    intervals = {d.get("interval") for d in snow}
    if "daily" in intervals:
        return "native"
    if "hourly" in intervals:
        return "resampled_hourly"
    if "sub_daily" in intervals:
        return "resampled_sub_daily"
    return "native"


def run_cdec_workflow() -> tuple[list[dict], list[dict]]:
    """
    Fetch CDEC snow stations.

    Returns (all_features, daily_features).
    ``all_features``   — all CDEC snow stations (courses + pillows).
    ``daily_features`` — only stations with daily SWE or snow depth.
    """
    client = CDECClient()

    print("=" * 60)
    print("[CDEC] Fetching snow station list (sensors 3, 18, 82)")
    try:
        stations = client.get_stations(sensors=(3, 18, 82))
        print(f"  Total CDEC snow stations: {len(stations):,}")
    except Exception as exc:
        logger.error("CDEC station fetch failed: %s", exc)
        return [], []

    courses = sum(1 for s in stations if s.get("is_snow_course"))
    pillows = sum(1 for s in stations if s.get("is_snow_pillow"))
    daily = sum(
        1
        for s in stations
        if s.get("has_daily_swe") or s.get("has_daily_snwd")
    )
    print(
        f"  Snow courses: {courses}  |  Snow pillows: {pillows}  "
        f"|  With daily data: {daily}"
    )

    all_features = [cdec_station_to_feature(s) for s in stations]
    daily_features = [
        f for f in all_features
        if f["properties"].get("has_daily_swe") or f["properties"].get("has_daily_snwd")
    ]

    return all_features, daily_features


# ── DataBC workflow ───────────────────────────────────────────────────────────

def databc_station_to_feature(station: dict) -> dict:
    """Convert a DataBC station dict to a GeoJSON feature."""
    loc_id = str(station.get("location_id") or "").strip()
    lat = station.get("latitude")
    lon = station.get("longitude")
    stype = station.get("station_type", "")

    props: dict[str, Any] = {
        "code": loc_id,
        "name": station.get("name", ""),
        "latitude": lat,
        "longitude": lon,
        "elevation_m": station.get("elevation_m"),
        "state": "BC",
        "operator": normalize_operator(
            station.get("operator") or "BC ENV"
        ),
        "client": "databc",
        "data_provider": DATA_PROVIDERS["databc"],
        "network_code": "BCSS",
        "notes": None,
        "begin_date": None,
        "end_date": None,
        "station_type": stype,  # "ASWS" or "MSS" — automated vs manual
        "status": station.get("status") or None,
        "is_active": str(station.get("status", "")).lower() == "active",
        "station_url": station.get("station_url") or None,
        # The photo slot holds the AQRT site photo only.  The WFS
        # CAMERA_URL is a live snapshot, so it belongs with the camera,
        # never in place of a missing photo.
        "station_image_url": (
            station.get("station_image_url") if stype == "ASWS" else None
        ),
        "station_camera_url": (
            BC_CAMERA_URLS.get(loc_id) or station.get("camera_url") or None
        ),
        "metadata_fetched_at": date.today().isoformat(),
    }
    props.update(_daily_candidate_props(_databc_data_variables(station)))

    return make_feature(lon, lat, props)


def run_databc_workflow(
    fetch_images: bool = True,
) -> tuple[list[dict], list[dict]]:
    """
    Fetch DataBC stations.

    Returns (all_features, daily_features).
    ``all_features``   — all DataBC stations (ASWS + MSS).
    ``daily_features`` — only ASWS stations (have daily SWE).

    Parameters
    ----------
    fetch_images : bool
        If True (default), fetch station photo URLs from the AQRT BCMOE
        portal for each ASWS station.  This adds ~2 HTTP requests per
        station (~300 requests total) and may take 2–5 minutes.
        Pass ``--skip-station-images`` on the command line to disable.
    """
    client = DataBCClient()

    print("=" * 60)
    print("[DataBC] Fetching ASWS station locations from WFS")
    try:
        asws = client.get_asws_stations()
        print(f"  ASWS stations: {len(asws):,}")
    except Exception as exc:
        logger.error("DataBC ASWS fetch failed: %s", exc)
        asws = []

    print("[DataBC] Fetching MSS (manual snow survey) locations from WFS")
    try:
        mss = client.get_mss_stations()
        print(f"  MSS sites: {len(mss):,}")
    except Exception as exc:
        logger.error("DataBC MSS fetch failed: %s", exc)
        mss = []

    if fetch_images and asws:
        print(
            f"[DataBC] Fetching station image URLs for {len(asws):,} "
            f"ASWS stations (AQRT BCMOE portal)..."
        )
        found = 0
        for sta in asws:
            lid = sta["location_id"]
            try:
                img_url = client.get_station_image_url(lid)
                if img_url:
                    sta["station_image_url"] = img_url
                    found += 1
            except Exception as exc:
                logger.debug(
                    "Image URL fetch failed for %s: %s", lid, exc
                )
        print(f"  Found images for {found}/{len(asws)} ASWS stations")
    elif not fetch_images:
        print("[DataBC] Skipping station image URL fetch (--skip-station-images)")

    all_stations = asws + mss
    all_features = [databc_station_to_feature(s) for s in all_stations]

    daily_features = [
        f for f in all_features
        if f["properties"].get("has_daily_swe") or f["properties"].get("has_daily_snwd")
    ]

    return all_features, daily_features


# ── NVE workflow ──────────────────────────────────────────────────────────────

def _nve_data_variables(station: dict) -> list[dict]:
    """Build data_variables for an NVE station from its parameter list.

    Metadata comes from the NVE client's ``VARIABLES`` registry — the one
    source of truth — rather than literals duplicated here.  ``interval``
    is "daily" only when the station's series actually has a daily
    (1440-minute) resolution per HydAPI /Stations seriesList; otherwise
    the parameter exists only at instantaneous/hourly resolution, which
    is recorded as "instantaneous" (a non-daily interval that keeps the
    station out of the daily inventory until the pipeline can resample).
    """
    param_ids = station.get("parameters", [])
    daily_ids = station.get("daily_parameters", [])
    dvars: list[dict] = []
    for param_id, var_key in _NVE_PARAM_TO_VAR.items():
        if param_id not in param_ids:
            continue
        vinfo = NVE_VARIABLES[var_key]
        dvars.append({
            "name": var_key,
            "type": vinfo["type"],
            "interval": (
                "daily" if param_id in daily_ids else "instantaneous"
            ),
            "units": vinfo["output_units"],
            "description": vinfo["description"],
            "notes": vinfo["notes"],
            "begin_date": None,
            "end_date": None,
            "n_obs": None,
        })
    return dvars


def nve_station_to_feature(station: dict) -> dict:
    """Convert an NVE station dict to a GeoJSON feature."""
    sid = str(station.get("station_id") or "").strip()
    lat = station.get("latitude")
    lon = station.get("longitude")

    notes = ""
    if station.get("coordinates_overridden"):
        notes = (
            "Coordinates corrected by client: HydAPI reports a position "
            "~60° of longitude west of the station's actual location "
            "(Nepal cooperation station)."
        )

    props: dict[str, Any] = {
        "code": sid,
        "name": station.get("name", ""),
        "latitude": lat,
        "longitude": lon,
        "elevation_m": station.get("elevation_m"),
        "state": "NO",
        "operator": "NVE",
        "client": "nve",
        "data_provider": DATA_PROVIDERS["nve"],
        "network_code": "NVE",
        "notes": notes or None,
        "begin_date": None,
        "end_date": None,
        "status": station.get("status") or None,
        "is_active": station.get("status") == "Active",
        "station_url": station.get("station_url") or None,
        "station_image_url": None,
        "station_camera_url": None,
        "drainage_basin_key": station.get("drainage_basin_key") or None,
        "metadata_fetched_at": date.today().isoformat(),
    }
    props.update(_daily_candidate_props(_nve_data_variables(station)))

    return make_feature(lon, lat, props)


def run_nve_workflow() -> tuple[list[dict], list[dict]]:
    """
    Fetch NVE snow stations and return (all_features, daily_features).

    ``all_features``   — all NVE stations with snow parameters (SWE and/or
                         snow depth) for data/inventories/nve_stations.geojson.
    ``daily_features`` — filtered to stations with daily SWE or depth.
    """
    client = NVEClient()

    print("=" * 60)
    print("[NVE] Fetching snow station list (parameters 2003 SWE, 2002 snow depth)")
    try:
        stations = client.get_all_stations()
        print(f"  Total NVE snow stations: {len(stations):,}")
    except Exception as exc:
        logger.error("NVE station fetch failed: %s", exc)
        return [], []

    active = sum(1 for s in stations if s.get("status") == "Active")
    swe_count = sum(1 for s in stations if 2003 in s.get("parameters", []))
    snwd_count = sum(1 for s in stations if 2002 in s.get("parameters", []))
    print(
        f"  Active: {active}  |  With SWE: {swe_count}  "
        f"|  With snow depth: {snwd_count}"
    )

    all_features = [nve_station_to_feature(s) for s in stations]
    daily_features = [
        f for f in all_features
        if f["properties"].get("has_daily_swe") or f["properties"].get("has_daily_snwd")
    ]
    print(f"  Daily stations: {len(daily_features):,}")

    return all_features, daily_features


# ── Yukon workflow ────────────────────────────────────────────────────────────

def _yukon_data_variables(station: dict) -> list[dict]:
    """
    Build the data_variables list for a Yukon AquaCache station.

    Unlike the other clients this is derived from the live ``/timeseries``
    catalogue rather than a hardcoded per-station table, so the interval
    and units always reflect what the source currently serves.  Snow
    courses have no continuous series — they report SWE and snow depth
    periodically, so those two entries are synthesised.
    """
    dvars: list[dict] = []

    if station.get("station_type") == "SC":
        for key in ("swe_mm", "snwd_cm"):
            vinfo = YUKON_VARIABLES[key]
            dvars.append({
                "name": key,
                "type": vinfo["type"],
                "interval": "periodic",
                "units": vinfo["output_units"],
                "description": vinfo["description"],
                "notes": vinfo["notes"],
                "begin_date": station.get("first_survey") or None,
                "end_date": station.get("last_survey") or None,
                "n_obs": None,
            })
        return dvars

    # One entry per continuous series.  A location can hold several series
    # of the same parameter (ECCC daily air temperature exists as minimum,
    # maximum and mean), so entries are keyed on the resolved variable name
    # and de-duplicated by (name, interval).
    seen: set[tuple[str, str]] = set()
    for series in station.get("series") or []:
        key = series["variable"]
        vinfo = YUKON_VARIABLES[key]
        ident = (key, series["interval"])
        if ident in seen:
            continue
        seen.add(ident)
        notes = vinfo["notes"]
        notes = (
            f"{notes} AquaCache timeseries {series['timeseries_id']}, "
            f"aggregation '{series['aggregation']}', recording rate "
            f"'{series['recording_rate']}'."
        )
        dvars.append({
            "name": key,
            "type": vinfo["type"],
            "interval": series["interval"],
            "units": vinfo["output_units"],
            "description": vinfo["description"],
            "notes": notes,
            "begin_date": (series.get("start_datetime") or "")[:10] or None,
            "end_date": (series.get("end_datetime") or "")[:10] or None,
            "n_obs": None,
        })
    return dvars


def _yukon_snow_owner(station: dict) -> str:
    """Whose this station's archived (SWE / snow-depth) data are.

    The owner of its snow series, from ``/timeseries``' ``default_owner``,
    which the client carries on each series. Snow courses have no series;
    they are the Yukon Snow Survey Network's own, so the Water Science and
    Stewardship Branch. Several owners are ``"; "``-joined.
    """
    owners = sorted(
        {
            str(s.get("owner") or "").strip()
            for s in station.get("series") or []
            if s.get("type") in ("swe", "snwd")
        }
        - {""}
    )
    return "; ".join(owners) or YUKON_WSS_OWNER


def _yukon_license(owner: str) -> tuple[str | None, str | None, str]:
    """``(license, license_url, attribution)`` for data owned by *owner*.

    Government of Yukon owners get the Open Government Licence – Yukon;
    owners in :data:`YUKON_OWNER_LICENSES` their own licence. Anything else
    gets no licence claim, only the credit, and a warning so it is looked
    at rather than relicensed by default.
    """
    via = "via Yukon Water Data (AquaCache) API v2"
    owners = owner.split("; ")
    if all(o.startswith("Yukon Government") for o in owners):
        return (
            YUKON_LICENSE,
            YUKON_LICENSE_URL,
            (
                f"{owner}, {via}. Contains information licensed under the "
                "Open Government Licence – Yukon."
            ),
        )
    if len(owners) == 1 and owner in YUKON_OWNER_LICENSES:
        name, url = YUKON_OWNER_LICENSES[owner]
        credit = f"{owner}, {via}. Contains information licensed under the {name}."
        return name, url, credit
    logger.warning(
        "Yukon station data owned by %r: no licence recorded for that owner; "
        "the feature carries the credit only.",
        owner,
    )
    return None, None, f"{owner}, {via}."


def yukon_station_to_feature(station: dict) -> dict:
    """Convert a Yukon AquaCache station dict to a GeoJSON feature."""
    code = station["station_id"]
    lat = station.get("latitude")
    lon = station.get("longitude")
    stype = station.get("station_type", "")

    notes = station.get("note", "")
    if stype == "SC" and not station.get("has_survey_metadata"):
        extra = (
            "Listed in /locations but absent from /snow-survey/metadata; "
            "no survey rows are published under this code."
        )
        notes = f"{notes} {extra}".strip()

    owner = _yukon_snow_owner(station)
    license_name, license_url, attribution = _yukon_license(owner)

    props: dict[str, Any] = {
        "code": code,
        "name": station.get("name", ""),
        "latitude": lat,
        "longitude": lon,
        "elevation_m": station.get("elevation_m"),
        # Not blanket "YT": the Yukon Snow Survey also runs courses in BC
        # and Alaska (e.g. "Atlin (B.C.)", "Boundary (Alaska)").
        "state": station.get("state") or None,
        "operator": normalize_operator(station.get("operator")),
        "client": "yukon",
        "data_provider": DATA_PROVIDERS["yukon"],
        "network_code": station.get("network_code", "YSS"),
        "notes": notes or None,
        "begin_date": station.get("first_survey") or None,
        "end_date": None,
        # "SC" = manual snow course, "AWS" = automated snow-weather station
        # (snow-pillow SWE), "ECCC" = mirrored ECCC climate station.
        "station_type": stype,
        "network_name": station.get("network") or None,
        "status": station.get("status") or None,
        "is_active": station.get("status") == "Active",
        "station_url": station.get("station_url") or None,
        "station_image_url": None,
        "station_camera_url": None,
        "dataset_url": station.get("dataset_url") or None,
        "sub_basin": station.get("sub_basin"),
        "first_survey": station.get("first_survey"),
        "last_survey": station.get("last_survey"),
        "data_owner": owner,
        "license": license_name,
        "license_url": license_url,
        "attribution": attribution,
        "metadata_fetched_at": date.today().isoformat(),
    }
    props.update(_daily_candidate_props(_yukon_data_variables(station)))

    return make_feature(lon, lat, props)


def run_yukon_workflow() -> tuple[list[dict], list[dict]]:
    """
    Fetch Yukon AquaCache stations and return (all_features, daily_features).

    ``all_features``   — every snow station: manual snow courses, automated
                         snow-weather stations, and the ECCC climate
                         stations mirrored into AquaCache.
    ``daily_features`` — only stations with a continuous SWE or snow-depth
                         series.  Snow courses are periodic (Feb 1 / Mar 1 /
                         Apr 1 / May 1 / May 15 targets) and are therefore
                         excluded, matching how DataBC MSS sites are handled.
    """
    client = YukonClient()

    print("=" * 60)
    print("[Yukon] Fetching snow courses and continuous snow series")
    try:
        stations = client.get_all_stations()
        print(f"  Total Yukon snow stations: {len(stations):,}")
    except Exception as exc:
        logger.error("Yukon station fetch failed: %s", exc)
        return [], []

    counts = Counter(s.get("station_type", "") for s in stations)
    active = sum(1 for s in stations if s.get("status") == "Active")
    print(
        f"  Snow courses: {counts.get('SC', 0)}  |  "
        f"Automated snow-weather: {counts.get('AWS', 0)}  |  "
        f"ECCC climate: {counts.get('ECCC', 0)}  |  Active: {active}"
    )

    all_features = [yukon_station_to_feature(s) for s in stations]
    daily_features = [
        f for f in all_features
        if f["properties"].get("has_daily_swe") or f["properties"].get("has_daily_snwd")
    ]
    print(f"  Daily stations: {len(daily_features):,}")

    return all_features, daily_features


# ── Hydro-Québec workflow ─────────────────────────────────────────────────────

# Note carried on every Hydro-Québec feature: the licence is the one in this
# archive that restricts reuse, and the feed holds no history.
HYDROQUEBEC_NOTE = (
    f"Hydro-Québec open data, {HYDROQUEBEC_LICENSE} "
    f"({HYDROQUEBEC_LICENSE_URL}): attribution required, no commercial use. "
    f"The feed keeps only a rolling ~{HYDROQUEBEC_WINDOW_DAYS}-day window, so "
    "this archive's CSV is the accumulated record from the first nightly "
    "refresh on; GMON history before that is in CanSWE (HQ- stations)."
)


def _hydroquebec_data_variables(station: dict) -> list[dict]:
    """Build data_variables for a Hydro-Québec station.

    Every series is published hourly (SWE changes only every 6 h, the
    hours in between repeat the last GMON reading), so each entry is
    ``"hourly"``.  ``begin_date``/``end_date``/``n_obs`` describe the
    rolling window the feed held when the inventory was built, not a
    period of record.
    """
    dvars: list[dict] = []
    for label, info in (station.get("variables") or {}).items():
        vinfo = HYDROQUEBEC_VARIABLES.get(label)
        if vinfo is None:
            continue
        dvars.append({
            "name": label,
            "type": vinfo["type"],
            "interval": "hourly",
            "units": vinfo["output_units"],
            "description": vinfo["description"],
            "notes": (
                f"{vinfo['notes']} Dates and n_obs cover the rolling "
                "window only."
            ),
            "begin_date": (info.get("first") or "")[:10] or None,
            "end_date": (info.get("last") or "")[:10] or None,
            "n_obs": info.get("n_obs"),
        })
    return dvars


def hydroquebec_station_to_feature(station: dict) -> dict:
    """Convert a Hydro-Québec station dict to a GeoJSON feature."""
    sid = str(station.get("station_id") or "").strip()
    lat = station.get("latitude")
    lon = station.get("longitude")

    props: dict[str, Any] = {
        "code": sid,
        "name": station.get("name", ""),
        "latitude": lat,
        "longitude": lon,
        "elevation_m": station.get("elevation_m"),
        "state": "QC",
        "operator": "Hydro-Québec",
        "client": "hydroquebec",
        "data_provider": DATA_PROVIDERS["hydroquebec"],
        "network_code": "HQ",
        "notes": HYDROQUEBEC_NOTE,
        # Commissioning date; the feed itself starts ~10 days ago.
        "begin_date": station.get("commissioned") or None,
        "end_date": station.get("decommissioned") or None,
        "status": station.get("status") or None,
        "is_active": station.get("status") == "Active",
        "station_url": station.get("station_url") or None,
        "station_image_url": None,
        "station_camera_url": None,
        "hq_code": station.get("hq_code") or None,
        "region": station.get("region") or None,
        "measurement_method": station.get("measurement_method") or None,
        "license": HYDROQUEBEC_LICENSE,
        "license_url": HYDROQUEBEC_LICENSE_URL,
        "metadata_fetched_at": date.today().isoformat(),
    }
    dvars = _hydroquebec_data_variables(station)
    props.update(_daily_candidate_props(dvars))
    # The feed lists a variable for a station whether or not it has ever
    # sent a value for it: in October 2026 three stations listed snow depth
    # with no valid reading in any window, so the refresh never had
    # anything to write and the map showed them as daily stations with no
    # data.  Only a snow series with values in the current window makes a
    # candidate.  A station that goes quiet after its probe passed keeps
    # its verdict through the rebuild (carry_forward_record_dates), so a
    # sensor outage does not take it off the map.
    reporting = [dv for dv in dvars if dv.get("n_obs")]
    has_swe = _has_daily_type(reporting, "swe")
    has_snwd = _has_daily_type(reporting, "snwd")
    props.update({
        "has_daily_swe": has_swe,
        "has_daily_snwd": has_snwd,
        "daily_or_better": has_swe or has_snwd,
        "daily_provenance": "native" if (has_swe or has_snwd) else "none",
    })
    # No native daily product: the pipeline stores the client's
    # local-day aggregation of the hourly series (DESIGN.md §4).
    if props["daily_or_better"]:
        props["daily_provenance"] = "resampled_hourly"

    return make_feature(lon, lat, props)


def run_hydroquebec_workflow() -> tuple[list[dict], list[dict]]:
    """
    Fetch Hydro-Québec snow stations and return (all_features, daily_features).

    ``all_features``   — every station listing SWE or snow depth in the
                         current window (the GMON network and the
                         depth-only weather stations).
    ``daily_features`` — those with SWE or depth values in the current
                         window: every snow series is hourly, which is
                         daily-or-better once aggregated, but a listed
                         series with no values is not a candidate.
    """
    client = HydroQuebecClient()

    print("=" * 60)
    print("[Hydro-Québec] Fetching snow stations (rolling ~10-day feed)")
    try:
        stations = client.get_all_stations()
        print(f"  Total Hydro-Québec snow stations: {len(stations):,}")
    except Exception as exc:
        logger.error("Hydro-Québec station fetch failed: %s", exc)
        return [], []
    if not stations:
        # The feed keeps ~10 days; a silent empty listing is how the
        # archive would start losing data.
        logger.error("[Hydro-Québec] station list is EMPTY")

    active = sum(1 for s in stations if s.get("status") == "Active")
    swe_count = sum(1 for s in stations if s.get("has_swe"))
    snwd_count = sum(1 for s in stations if s.get("has_snwd"))
    print(
        f"  Active: {active}  |  With SWE: {swe_count}  "
        f"|  With snow depth: {snwd_count}"
    )

    all_features = [hydroquebec_station_to_feature(s) for s in stations]
    daily_features = [
        f for f in all_features
        if f["properties"].get("has_daily_swe") or f["properties"].get("has_daily_snwd")
    ]
    print(f"  Daily stations: {len(daily_features):,}")

    return all_features, daily_features


# ── Alberta workflow ──────────────────────────────────────────────────────────

# Alberta River Basins republishes stations that are archived through their
# own operator's client.  Archiving the mirror too would put a second CSV of
# the same series in the archive, so mirrors are inventoried, linked to their
# twin (``mirror_of``) and never fetched.  A mirror is told apart by its
# name suffix, or — for the BC pillows the app lists without a name — by
# the province/state it reports.
ALBERTA_MIRROR_SUFFIX: dict[str, str] = {"BC": "databc", "Snotel": "awdb"}
ALBERTA_MIRROR_STATE: dict[str, str] = {"BC": "databc", "MT": "awdb"}


# Alberta's station numbers are the source agencies' own (BC Snow Survey
# "1A01P", WSC-style "05BB803"), so a bare number collides with a code in
# another network: on 2026-10-22 34 Alberta mirrors shared DataBC's codes,
# which broke the Zarr build and let finalize stamp both features from one
# CSV.  Every Alberta code is namespaced, like SLF's; the bare number is
# kept in ``alberta_station_id``.
ALBERTA_CODE_PREFIX = "ARB-"


def alberta_code(station_id: str) -> str:
    """The archive code for an Alberta River Basins station."""
    return f"{ALBERTA_CODE_PREFIX}{station_id}"


def alberta_mirror_client(station: dict) -> str | None:
    """The client that archives *station*'s series itself, or None."""
    suffix = station.get("operator_code")
    if suffix in ALBERTA_MIRROR_SUFFIX:
        return ALBERTA_MIRROR_SUFFIX[suffix]
    return ALBERTA_MIRROR_STATE.get(str(station.get("state") or ""))


def _alberta_data_variables(station: dict) -> list[dict]:
    """Build data_variables for an Alberta River Basins station.

    The catalog gives one period for the station, not one per series, so
    the per-variable dates are null.  ``SW``/``SD`` are ``"daily"``
    because the source publishes its own daily aggregate (``A.DayMean``);
    snow surveys are ``"periodic"``; air temperature is native 15-minute.
    """
    dvars: list[dict] = []
    for param in station.get("parameters") or []:
        vinfo = ALBERTA_VARIABLES.get(param)
        if vinfo is None:
            continue
        intervals = vinfo["intervals"]
        interval = (
            "daily" if "daily" in intervals and vinfo["type"] != "temp"
            else intervals[0]
        )
        dvars.append({
            "name": param,
            "type": vinfo["type"],
            "interval": interval,
            "units": vinfo["output_units"],
            "description": vinfo["description"],
            "notes": vinfo["notes"],
            "begin_date": None,
            "end_date": None,
            "n_obs": None,
        })
    return dvars


def alberta_station_to_feature(station: dict) -> dict:
    """Convert an Alberta River Basins station dict to a GeoJSON feature."""
    sid = str(station.get("station_id") or "").strip()
    lat = station.get("latitude")
    lon = station.get("longitude")
    suffix = station.get("operator_code")
    mirror = alberta_mirror_client(station)

    notes = ALBERTA_NOTE
    if mirror:
        notes = (
            f"{notes} Mirror of a station archived through the {mirror} "
            "client (see mirror_of); inventoried here, not archived twice."
        )

    props: dict[str, Any] = {
        "code": alberta_code(sid),
        "alberta_station_id": sid,
        "name": station.get("name", ""),
        "latitude": lat,
        "longitude": lon,
        "elevation_m": station.get("elevation_m"),
        "state": station.get("state") or None,
        # Only the suffixes the client expands unambiguously (DESIGN.md §5).
        "operator": ALBERTA_OPERATORS.get(suffix or ""),
        "operator_code": suffix,
        "client": "alberta",
        "data_provider": DATA_PROVIDERS["alberta"],
        "network_code": "ARB",
        "notes": notes,
        "begin_date": station.get("begin_date") or None,
        "end_date": None,
        "status": station.get("status") or None,
        "source_status": station.get("source_status") or None,
        "is_active": station.get("status") == "Active",
        "station_url": station.get("station_url") or None,
        "station_image_url": None,
        "station_camera_url": None,
        "measurement_method": station.get("measurement_method") or None,
        "mirror_client": mirror,
        "metadata_fetched_at": date.today().isoformat(),
    }
    props.update(_daily_candidate_props(_alberta_data_variables(station)))
    if mirror:
        props.update({
            "has_daily_swe": False,
            "has_daily_snwd": False,
            "daily_or_better": False,
            "daily_provenance": "none",
        })

    return make_feature(lon, lat, props)


def link_alberta_mirrors(features: list[dict]) -> int:
    """Point each Alberta mirror at its twin(s) (``mirror_of``).

    Runs after :func:`annotate_possible_duplicates` and before
    :func:`prune_non_daily_duplicates`, which would drop the mirror's
    links because the mirror is not daily-or-better.  A DataBC twin is
    also matched by its station number (``alberta_station_id`` equals the
    DataBC code).  Returns the number of mirrors linked.
    """
    by_key = {
        (f["properties"].get("client"), f["properties"].get("code"))
        for f in features
    }
    linked = 0
    for f in features:
        p = f["properties"]
        mirror = p.get("mirror_client")
        if p.get("client") != "alberta" or not mirror:
            continue
        twins = [
            dict(d) for d in p.get("possible_duplicates") or []
            if d.get("client") == mirror
        ]
        native = p.get("alberta_station_id")
        if mirror == "databc" and (mirror, native) in by_key and not any(
            d["code"] == native for d in twins
        ):
            twins.append(
                {"code": native, "client": mirror, "distance_m": None}
            )
        if twins:
            p["mirror_of"] = twins
            linked += 1
    return linked


def run_alberta_workflow() -> tuple[list[dict], list[dict]]:
    """
    Fetch Alberta River Basins snow stations; return (all_features, daily_features).

    ``all_features``   — every snow station: AEPA pillows and depth sensors,
                         the other operators' depth stations, manual snow
                         courses, and the BC / SNOTEL mirrors.
    ``daily_features`` — automated SWE or depth stations that are not
                         mirrors.
    """
    client = AlbertaClient()

    print("=" * 60)
    print("[Alberta] Fetching Alberta River Basins snow stations")
    try:
        stations = client.get_all_stations()
        print(f"  Total Alberta snow stations: {len(stations):,}")
    except Exception as exc:
        logger.error("Alberta station fetch failed: %s", exc)
        return [], []

    mirrors = Counter(alberta_mirror_client(s) for s in stations)
    print(
        f"  Pillow SWE: {sum(1 for s in stations if s.get('has_pillow_swe'))}"
        f"  |  Snow courses: {sum(1 for s in stations if s.get('has_survey'))}"
        f"  |  Mirrors of DataBC: {mirrors.get('databc', 0)}, "
        f"of AWDB: {mirrors.get('awdb', 0)}"
    )

    all_features = [alberta_station_to_feature(s) for s in stations]
    daily_features = [
        f for f in all_features
        if f["properties"].get("has_daily_swe") or f["properties"].get("has_daily_snwd")
    ]
    print(f"  Daily stations: {len(daily_features):,}")

    return all_features, daily_features


# ── SLF workflow ──────────────────────────────────────────────────────────────

# SLF datasets in the inventory, and the code prefix that keeps each
# dataset's station ids globally unique (an IMIS id like "ADE2" is a
# plausible code in another network).  IMIS and the study plots are daily
# depth networks; GCOS is the biweekly manual SWE series at 11 study plots,
# inventoried as periodic only.
SLF_DATASETS: dict[str, str] = {
    "imis": "SLF-IMIS-",
    "study_plot": "SLF-SP-",
    "gcos": "SLF-GCOS-",
}
SLF_ATTRIBUTION = (
    "WSL Institute for Snow and Avalanche Research SLF (www.slf.ch), "
    "CC BY 4.0"
)


def slf_code(dataset: str, station_id: str) -> str:
    """The archive code for an SLF station: dataset prefix + SLF's id."""
    return f"{SLF_DATASETS[dataset]}{station_id}"


def _slf_data_variables(dataset: str) -> list[dict]:
    """data_variables for an SLF station, from the dataset's variable table.

    SLF publishes one table per dataset, not per station, and no period of
    record per series, so the per-variable dates are null.  Each variable
    is listed at its native cadence (the first interval the client lists).
    """
    dvars: list[dict] = []
    for name, spec in SLF_DATASET_SPECS[dataset]["variables"].items():
        vinfo = SLF_VARIABLES[name]
        dvars.append({
            "name": name,
            "type": vinfo["type"],
            "interval": spec["intervals"][0],
            "units": vinfo["output_units"],
            "description": vinfo["description"],
            "notes": vinfo["notes"],
            "begin_date": None,
            "end_date": None,
            "n_obs": None,
        })
    return dvars


def slf_station_to_feature(station: dict) -> dict:
    """Convert an SLF station dict (any dataset) to a GeoJSON feature."""
    dataset = station["dataset"]
    spec = SLF_DATASET_SPECS[dataset]
    sid = str(station.get("station_id") or "").strip()
    lat = station.get("latitude")
    lon = station.get("longitude")

    props: dict[str, Any] = {
        "code": slf_code(dataset, sid),
        "name": station.get("name", ""),
        "latitude": lat,
        "longitude": lon,
        "elevation_m": station.get("elevation_m"),
        "state": "CH",
        "operator": "WSL SLF",
        "client": "slf",
        "data_provider": DATA_PROVIDERS["slf"],
        # Verbatim from SLF: IMIS, BEOB (study plots), GCOS.
        "network_code": station.get("network") or dataset.upper(),
        "notes": (
            f"{spec['title']}, DOI {spec['doi']}, licence {spec['license']}. "
            f"Credit {SLF_ATTRIBUTION.split(',')[0]} with a link to "
            "www.slf.ch."
        ),
        "begin_date": None,
        "end_date": None,
        "status": station.get("status") or None,
        "is_active": station.get("status") == "Active",
        "station_url": station.get("station_url") or None,
        "station_image_url": None,
        "station_camera_url": None,
        "slf_dataset": dataset,
        "slf_station_id": sid,
        "station_type": station.get("station_type") or None,
        "measurement_method": station.get("measurement_method") or None,
        "doi": spec["doi"],
        "license": spec["license"],
        "metadata_fetched_at": date.today().isoformat(),
    }
    props.update(_daily_candidate_props(_slf_data_variables(dataset)))

    return make_feature(lon, lat, props)


def run_slf_workflow() -> tuple[list[dict], list[dict]]:
    """
    Fetch SLF stations from every dataset in :data:`SLF_DATASETS`.

    Returns (all_features, daily_features).  A dataset whose listing fails
    is logged and left out; the others still return.  ``daily_features``
    are the IMIS stations and study plots (daily snow depth); GCOS is
    periodic.
    """
    all_features: list[dict] = []
    print("=" * 60)
    print("[SLF] Fetching IMIS stations, study plots and GCOS SWE sites")
    for dataset in SLF_DATASETS:
        try:
            stations = SLFClient(dataset=dataset).get_all_stations()
        except Exception as exc:
            logger.error("SLF %s station fetch failed: %s", dataset, exc)
            continue
        active = sum(1 for s in stations if s.get("status") == "Active")
        print(f"  {dataset}: {len(stations):,} stations ({active} active)")
        all_features.extend(slf_station_to_feature(s) for s in stations)

    daily_features = [
        f for f in all_features
        if f["properties"].get("has_daily_swe") or f["properties"].get("has_daily_snwd")
    ]
    print(f"  Daily stations: {len(daily_features):,}")
    return all_features, daily_features


# ── SNIH workflow ─────────────────────────────────────────────────────────────

# SNIH codes are bare integers ("19145"), which other networks can use too;
# the prefix keeps the archive code (and its CSV name) unique.
SNIH_PREFIX = "SNIH-"
SNIH_NOTE = (
    "SNIH (Secretaría de Infraestructura y Política Hídrica, Argentina) "
    "terms of use: free use including commercial use and redistribution, "
    "citing SIPH and/or the network and the date of the last update "
    f"({SNIH_TERMS_URL}). Validated daily pillow SWE ends in 2023–2024; "
    "later daily values are resampled from raw, unvalidated telemetry "
    "(see snih_validated_through)."
)


def snih_code(station_id: str) -> str:
    return f"{SNIH_PREFIX}{station_id}"


def _snih_data_variables(meta: dict) -> list[dict]:
    """data_variables from ``SNIHClient.get_metadata`` (real periods).

    The client lists each variable once per interval it serves — pillow
    SWE as ``"daily"`` (validated) and ``"sub_daily"`` (raw telemetry) —
    with begin/end/n_obs read from the historical series.
    """
    return [
        {
            "name": e["name"],
            "type": e["type"],
            "interval": e["interval"],
            "units": e["units"],
            "description": e["description"],
            "notes": e["notes"],
            "begin_date": e.get("begin_date"),
            "end_date": e.get("end_date"),
            "n_obs": e.get("n_obs"),
        }
        for e in meta.get("data_variables") or []
    ]


def snih_validated_through(meta: dict) -> str | None:
    """Last date of the station's validated daily pillow SWE, or None."""
    for e in meta.get("data_variables") or []:
        if e["name"] == "SWE_PILLOW" and e["interval"] == "daily":
            return e.get("end_date")
    return None


def snih_station_to_feature(meta: dict) -> dict:
    """Convert a ``SNIHClient.get_metadata`` dict to a GeoJSON feature."""
    sid = str(meta.get("station_id") or "").strip()
    lat = meta.get("latitude")
    lon = meta.get("longitude")
    validated_through = snih_validated_through(meta)

    props: dict[str, Any] = {
        "code": snih_code(sid),
        "name": meta.get("name") or sid,
        "latitude": lat,
        "longitude": lon,
        "elevation_m": meta.get("elevation_m"),   # -999 / 0 → None in-client
        "state": "AR",
        # The network SNIH names (Red Hidrológica Nacional / Red
        # Meteorológica RMET); the agency running each station is not
        # stated and is not guessed (DESIGN.md §5).
        "operator": None,
        "client": "snih",
        "data_provider": DATA_PROVIDERS["snih"],
        "network_code": "RMET" if "RMET" in str(meta.get("network")) else "RHN",
        "network_name": meta.get("network") or None,
        "notes": SNIH_NOTE,
        "begin_date": None,
        "end_date": None,
        "status": meta.get("status") or None,
        "is_active": meta.get("status") == "Active",
        "station_url": meta.get("station_url") or None,
        "station_image_url": None,
        "station_camera_url": None,
        "snih_station_id": sid,
        "province": meta.get("province") or None,
        "country": "AR",
        "measurement_method": meta.get("measurement_method") or None,
        "last_raw_obs": meta.get("last_raw_obs") or None,
        "snih_validated_through": validated_through,
        "metadata_fetched_at": date.today().isoformat(),
    }
    props.update(_daily_candidate_props(_snih_data_variables(meta)))
    # Raw telemetry beyond the validated record is resampled to daily by
    # the pipeline (DESIGN.md §4); a pillow that reports it is not
    # "native" even when it also has a validated history.
    if props["daily_or_better"] and meta.get("status") == "Active":
        props["daily_provenance"] = "resampled_sub_daily"
    return make_feature(lon, lat, props)


def run_snih_workflow() -> tuple[list[dict], list[dict]]:
    """
    Fetch SNIH snow stations and return (all_features, daily_features).

    Uses ``get_metadata`` per station rather than the bare listing: it
    reads each series' real period, including where the validated daily
    pillow SWE ends — the boundary the refresh switches to raw telemetry
    at.  About 100 s for the 50 snow stations.
    """
    client = SNIHClient()

    print("=" * 60)
    print("[SNIH] Fetching Argentine snow stations (pillows and courses)")
    try:
        stations = client.get_all_stations()
        print(f"  Total SNIH snow stations: {len(stations):,}")
    except Exception as exc:
        logger.error("SNIH station fetch failed: %s", exc)
        return [], []

    metas = []
    for s in stations:
        try:
            metas.append(client.get_metadata(s["station_id"]))
        except Exception as exc:
            # Keep the station from the listing, without series periods.
            logger.warning("SNIH metadata for %s failed: %s", s["station_id"], exc)
            metas.append({**s, "data_variables": []})

    pillows = sum(1 for m in metas if 73 in (m.get("snow_codes") or []))
    active = sum(1 for m in metas if m.get("status") == "Active")
    print(f"  Snow pillows: {pillows}  |  Reporting (30 days): {active}")

    all_features = [snih_station_to_feature(m) for m in metas]
    daily_features = [
        f for f in all_features
        if f["properties"].get("has_daily_swe") or f["properties"].get("has_daily_snwd")
    ]
    print(f"  Daily stations: {len(daily_features):,}")
    return all_features, daily_features


# ── CEAZA workflow ────────────────────────────────────────────────────────────

CEAZA_PREFIX = "CEAZA-"
CEAZA_NOTE = (
    f"{CEAZA_ATTRIBUTION} ({CEAZA_HOME_URL}). No licence is stated; the "
    "terms of use ask users to register a user name and to credit the "
    "source with a link. Raw logger output, not quality controlled."
)


def ceaza_code(station_id: str) -> str:
    return f"{CEAZA_PREFIX}{station_id}"


def _ceaza_data_variables(sensors: list[dict]) -> list[dict]:
    """One data_variables entry per served sensor (a station can have two
    of one variable; each record names its sensor)."""
    dvars: list[dict] = []
    for sen in sensors:
        vinfo = CEAZA_VARIABLES.get(sen.get("variable") or "")
        if vinfo is None:
            continue
        dvars.append({
            "name": f"{sen['variable']}:{sen['sensor']}",
            "type": vinfo["type"],
            "interval": "daily",
            "units": vinfo["output_units"],
            "description": vinfo["description"],
            "notes": (
                f"{vinfo['notes']} Sensor {sen['sensor']} at "
                f"{sen.get('height_m')} m; daily = the service's mean over "
                "the UTC−4 day."
            ),
            "begin_date": sen.get("begin_date"),
            "end_date": sen.get("end_date"),
            "n_obs": None,
        })
    return dvars


def ceaza_station_to_feature(station: dict, sensors: list[dict]) -> dict:
    """Convert a CEAZA-Met station dict (+ its sensor list) to a feature."""
    sid = str(station.get("station_id") or "").strip()
    lat = station.get("latitude")
    lon = station.get("longitude")
    owner = station.get("owner")

    props: dict[str, Any] = {
        "code": ceaza_code(sid),
        "name": station.get("name") or sid,
        "latitude": lat,
        "longitude": lon,
        "elevation_m": station.get("elevation_m"),
        "state": "CL",
        # Only owners the client names unambiguously (DESIGN.md §5).
        "operator": CEAZA_OWNERS.get(owner or ""),
        "owner_code": owner,
        "client": "ceaza",
        "data_provider": DATA_PROVIDERS["ceaza"],
        "network_code": "CEAZA",
        "notes": CEAZA_NOTE,
        "begin_date": station.get("begin_date") or None,
        "end_date": None,
        "status": station.get("status") or None,
        "is_active": station.get("status") == "Active",
        "station_url": station.get("station_url") or None,
        "station_image_url": None,
        "station_camera_url": None,
        "ceaza_station_id": sid,
        "measurement_method": station.get("measurement_method") or None,
        # Which sensor the archive uses for which dates (one per variable
        # per date; see get_all_stations_data.ceaza_sensor_plan).
        "ceaza_sensor_plan": ceaza_sensor_plan(sensors) or None,
        "metadata_fetched_at": date.today().isoformat(),
    }
    props.update(_daily_candidate_props(_ceaza_data_variables(sensors)))
    return make_feature(lon, lat, props)


def run_ceaza_workflow(user: str) -> tuple[list[dict], list[dict]]:
    """
    Fetch CEAZA-Met snow stations; return (all_features, daily_features).

    Two requests: the station list and the network-wide sensor list.  Only
    called with a registered user name (``CEAZA_USER``).
    """
    client = CEAZAClient(user=user)

    print("=" * 60)
    print("[CEAZA] Fetching CEAZA-Met snow stations")
    try:
        stations = client.get_all_stations()
        print(f"  Total CEAZA snow stations: {len(stations):,}")
    except Exception as exc:
        logger.error("CEAZA station fetch failed: %s", exc)
        return [], []

    active = sum(1 for s in stations if s.get("status") == "Active")
    print(f"  Active (90 days): {active}")
    all_features = [
        ceaza_station_to_feature(s, client.get_sensors(s["station_id"]))
        for s in stations
    ]
    daily_features = [
        f for f in all_features
        if f["properties"].get("has_daily_swe") or f["properties"].get("has_daily_snwd")
    ]
    print(f"  Daily stations: {len(daily_features):,}")
    return all_features, daily_features


# ── FMI workflow ──────────────────────────────────────────────────────────────

FMI_PREFIX = "FMI-"
FMI_OPERATOR = "Finnish Meteorological Institute"
FMI_NOTE = (
    "Finnish Meteorological Institute open data, CC BY 4.0. Snow depth "
    "only (no SWE). A value of -1 upstream (snow-free ground) is archived "
    "as 0 cm."
)
FMI_NOT_SERVED_NOTE = (
    "Listed by FMI's station metadata, but the observation service "
    "returned no daily snow depth for it on any sampled day (many such "
    "closed stations are unknown to the service, HTTP 400 'Unknown fmisid "
    "value!'), so it is not fetched."
)


def fmi_sample_days(today: date | None = None) -> list[date]:
    """Days the first inventory samples to find FMI's daily snow stations.

    A whole-Finland request for one day returns only stations with a value
    that day, so a few days a year find every station with a daily record:
    15 January for 1880-1958 (only a handful of stations have snow depth in
    the service before 1959; Helsinki Kaisaniemi's starts by 1895), and the
    15th of January, March, May and November from 1959.  About 350
    requests of ~1 MB.
    """
    today = today or date.today()
    days = [date(y, 1, 15) for y in range(1880, 1959)]
    days += [
        date(y, m, 15)
        for y in range(1959, today.year + 1)
        for m in (1, 3, 5, 11)
        if date(y, m, 15) < today
    ]
    return days


def fmi_code(station_id: str) -> str:
    return f"{FMI_PREFIX}{station_id}"


def fmi_previous_served(path: Path = FMI_GEOJSON_OUT) -> dict[str, bool]:
    """``{fmisid: served}`` from the last per-client inventory.

    ``served`` means the observation service returned daily snow depth for
    the station on a sampled day.  Finding out over the whole record costs
    ~350 requests, so earlier verdicts are carried forward and later runs
    only sample the last two days (:func:`run_fmi_workflow`).
    """
    try:
        with path.open(encoding="utf-8") as fp:
            features = json.load(fp).get("features") or []
    except (OSError, json.JSONDecodeError):
        return {}
    out: dict[str, bool] = {}
    for f in features:
        p = f.get("properties") or {}
        sid, served = p.get("fmi_station_id"), p.get("fmi_served")
        if sid is not None and isinstance(served, bool):
            out[str(sid)] = served
    return out


def fmi_previous_positions(path: Path = FMI_GEOJSON_OUT) -> dict[str, dict]:
    """``{fmisid: {latitude, longitude}}`` taken from observation responses
    on an earlier run, for stations whose listed position is coarse."""
    try:
        with path.open(encoding="utf-8") as fp:
            features = json.load(fp).get("features") or []
    except (OSError, json.JSONDecodeError):
        return {}
    out: dict[str, dict] = {}
    for f in features:
        p = f.get("properties") or {}
        if p.get("fmi_position_source") == "observations":
            out[str(p.get("fmi_station_id"))] = {
                "latitude": p.get("latitude"), "longitude": p.get("longitude"),
            }
    return out


def fmi_previous_latest(path: Path = ALL_STATIONS_OUT) -> dict[str, str]:
    """``{fmisid: latest_record_date}`` for FMI stations in the last combined
    inventory (the archive's own record dates, stamped by the refresh)."""
    try:
        with path.open(encoding="utf-8") as fp:
            features = json.load(fp).get("features") or []
    except (OSError, json.JSONDecodeError):
        return {}
    out: dict[str, str] = {}
    for f in features:
        p = f.get("properties") or {}
        if p.get("client") == "fmi" and p.get("latest_record_date"):
            out[str(p.get("fmi_station_id"))] = str(p["latest_record_date"])[:10]
    return out


#: An FMI station counts as active only if it reported snow depth within
#: this many days.  FMI's own list calls a station active while any of its
#: networks is open, so airports that stopped measuring snow depth between
#: 1985 and 2010 read as active (21 on 2026-11-05).  Automatic stations
#: report snow-free days too (-1), so a year without a value means the
#: station no longer measures snow depth.
FMI_ACTIVE_DAYS = 365


def fmi_station_to_feature(
    station: dict,
    served: bool,
    position: dict | None = None,
    reporting: bool | None = None,
) -> dict:
    """Convert an FMI station dict to a feature.

    ``station`` is :meth:`FMIClient.get_metadata`'s dict (the station plus
    ``data_variables``).  A station the observation service does not
    serve keeps no data variables, so it is never a daily candidate.
    ``reporting`` says whether it reported snow depth within
    :data:`FMI_ACTIVE_DAYS`; when False, a station FMI lists as active is
    marked Inactive.  ``None`` keeps FMI's own status.
    """
    sid = str(station.get("station_id") or "").strip()
    lat = station.get("latitude")
    lon = station.get("longitude")
    data_vars = list(station.get("data_variables") or []) if served else []
    notes = FMI_NOTE if served else f"{FMI_NOTE} {FMI_NOT_SERVED_NOTE}"
    # Stations only FMI's public station table lists come with positions
    # rounded to 0.1°; an observation response gives the exact one.
    position_source = "station_list"
    if station.get("coordinate_precision_deg"):
        if position and position.get("latitude") is not None:
            lat, lon = position["latitude"], position["longitude"]
            position_source = "observations"
        else:
            position_source = "station_table"
            notes += (
                " Position from FMI's public station table, rounded to 0.1° "
                "(up to ~6 km off)."
            )
    network = station.get("network_code")
    status = station.get("status") or None
    if status == "Active" and reporting is False:
        status = "Inactive"
        notes += (
            f" FMI lists the station as active, but it has reported no snow "
            f"depth in the last {FMI_ACTIVE_DAYS} days."
        )
    props: dict[str, Any] = {
        "code": fmi_code(sid),
        "name": station.get("name") or sid,
        "latitude": lat,
        "longitude": lon,
        "elevation_m": station.get("elevation_m"),
        # Every station is in Finland by the source, but for FMI's Antarctic
        # station Aboa, whose region is "AQ".
        "state": "AQ" if station.get("region") == "AQ" else "FI",
        # The four networks read are FMI's own (third-party networks are
        # not), so the operator is certain (DESIGN.md §5).
        "operator": FMI_OPERATOR,
        "client": "fmi",
        "data_provider": DATA_PROVIDERS["fmi"],
        "network_code": f"FMI_{network}" if network else None,
        "notes": notes,
        "begin_date": station.get("begin_date"),
        "end_date": station.get("end_date"),
        "status": status,
        "is_active": status == "Active",
        "station_url": None,
        "station_image_url": None,
        "station_camera_url": None,
        "fmi_station_id": sid,
        "fmi_listed_status": station.get("status") or None,
        "fmi_wmo_id": station.get("wmo_id"),
        "fmi_networks": station.get("networks") or None,
        "fmi_served": served,
        "fmi_position_source": position_source,
        "fmi_begin_year": station.get("begin_year"),
        "fmi_end_year": station.get("end_year"),
        "metadata_fetched_at": date.today().isoformat(),
    }
    props.update(_daily_candidate_props(data_vars))
    return make_feature(lon, lat, props)


def run_fmi_workflow(
    previous: dict[str, bool] | None = None,
    today: date | None = None,
) -> tuple[list[dict], list[dict]]:
    """
    Fetch FMI's snow-depth stations; return (all_features, daily_features).

    Two requests for the station list (WFS plus the station table that
    holds elevations), then which stations have daily snow depth at all.
    With no previous inventory that is a sample of the whole record
    (:func:`fmi_sample_days`, ~350 requests, ~3 minutes); otherwise the
    previous verdicts (:func:`fmi_previous_served`) are kept and the last
    two days are sampled, so a station that starts reporting is picked up.
    """
    client = FMIClient()
    previous = previous if previous is not None else fmi_previous_served()
    positions = dict(fmi_previous_positions()) if previous else {}
    today = today or date.today()

    print("=" * 60)
    print("[FMI] Fetching FMI snow-depth stations (AWS, climate, weather, precipitation)")
    try:
        stations = client.get_all_stations()
        print(f"  Total FMI snow-depth stations: {len(stations):,}")
    except Exception as exc:
        logger.error("FMI station fetch failed: %s", exc)
        return [], []

    days = (
        [today - timedelta(days=2), today - timedelta(days=1)]
        if previous
        else fmi_sample_days(today)
    )
    print(f"  Sampling {len(days)} day(s) for stations with daily snow depth...")
    found: set[str] = set()
    recent: set[str] = set()
    recent_from = today - timedelta(days=FMI_ACTIVE_DAYS)
    try:
        for d in days:
            for sid, pos in client.reporting_stations(d).items():
                found.add(sid)
                if d >= recent_from:
                    recent.add(sid)
                if pos.get("latitude") is not None:
                    positions.setdefault(sid, pos)
    except Exception as exc:
        logger.error("FMI sampling failed: %s", exc)
        return [], []
    served = {
        s["station_id"]: previous.get(s["station_id"], False) or s["station_id"] in found
        for s in stations
    }
    # Recent snow depth: on a sampled day this run, or in the archive's
    # record (the last combined inventory's latest_record_date).
    for sid, last in fmi_previous_latest().items():
        if last >= recent_from.isoformat():
            recent.add(sid)
    active = sum(1 for s in stations if s.get("status") == "Active")
    print(
        f"  Listed active: {active}  |  Reported snow depth in "
        f"{FMI_ACTIVE_DAYS} days: {len(recent)}  |  With daily snow depth: "
        f"{sum(served.values())}"
    )

    all_features = [
        fmi_station_to_feature(
            client.get_metadata(s["station_id"]),
            served[s["station_id"]],
            positions.get(s["station_id"]),
            reporting=s["station_id"] in recent,
        )
        for s in stations
        # DESIGN.md §1: a station qualifies for the inventory only with at
        # least one snow series. FMI's metadata lists ~1,550 stations the
        # observation service holds no snow depth for (mostly closed
        # precipitation stations, many unknown to it); they are left out.
        if served[s["station_id"]]
    ]
    daily_features = [
        f for f in all_features
        if f["properties"].get("has_daily_swe") or f["properties"].get("has_daily_snwd")
    ]
    print(
        f"  Inventoried: {len(all_features):,} (left out, no snow depth served: "
        f"{len(stations) - len(all_features):,})  |  Daily candidates: {len(daily_features):,}"
    )
    return all_features, daily_features


# ── Main ──────────────────────────────────────────────────────────────────────

# ── USGS workflow ─────────────────────────────────────────────────────────────

USGS_NOTE = (
    "USGS Water Data APIs, public domain (cite USGS Water Data for the "
    f"Nation, {USGS_CITATION_DOI}). Most recent values are provisional and "
    "may be revised by the USGS."
)

# One interval per data_variables entry (DESIGN.md §3.3), the best the
# series offers: a USGS daily statistic, else the on-the-hour readings of a
# continuous series, else field measurements.
_USGS_INTERVAL_ORDER = ("daily", "hourly", "instantaneous", "periodic")


def _usgs_interval(intervals: list[str] | str | None) -> str | None:
    if isinstance(intervals, str):
        intervals = [intervals]
    for name in _USGS_INTERVAL_ORDER:
        if name in (intervals or []):
            return name
    return None


def _usgs_data_variables(meta: dict) -> list[dict]:
    """One entry per USGS series, from ``USGSClient.get_metadata``."""
    dvars: list[dict] = []
    for dv in meta.get("data_variables") or []:
        interval = _usgs_interval(dv.get("interval"))
        stat = dv.get("statistic")
        notes = [dv.get("notes") or ""]
        if interval == "daily" and stat:
            notes.append(f"USGS daily {stat}.")
        notes.append(f"Series {dv.get('sensor')}.")
        dvars.append({
            "name": f"{dv.get('name')}:{dv.get('sensor')}",
            "type": dv.get("type"),
            "interval": interval,
            "units": dv.get("output_units"),
            "description": dv.get("native_name"),
            "notes": " ".join(n for n in notes if n).strip() or None,
            "begin_date": dv.get("begin_date"),
            "end_date": dv.get("end_date"),
            "n_obs": None,
        })
    return dvars


def usgs_daily_source(dvars: list[dict]) -> str:
    """``native`` or ``resampled_hourly``: where a USGS station's daily snow
    values come from (:func:`cdec_daily_source`'s rule; USGS stations have
    no event series)."""
    return cdec_daily_source(dvars)


def usgs_station_to_feature(meta: dict) -> dict:
    """Convert ``USGSClient.get_metadata``'s dict to a feature."""
    code = str(meta.get("station_id") or "")
    lat = meta.get("latitude")
    lon = meta.get("longitude")
    active = meta.get("status") == "Active"
    tz = meta.get("time_zone")
    props: dict[str, Any] = {
        "code": code,
        "name": meta.get("name") or code,
        "latitude": lat,
        "longitude": lon,
        "elevation_m": meta.get("elevation_m"),
        "state": meta.get("state"),
        "county": meta.get("county"),
        "huc": meta.get("huc"),
        "site_type": meta.get("site_type"),
        # The monitoring location's agency; the client names it only when
        # it is the USGS (DESIGN.md §5).
        "operator": meta.get("operator"),
        "agency_code": meta.get("agency_code"),
        "client": "usgs",
        "data_provider": DATA_PROVIDERS["usgs"],
        "network_code": "USGS",
        "notes": USGS_NOTE,
        "status": meta.get("status"),
        "is_active": active,
        "begin_date": meta.get("begin_date"),
        "end_date": None if active else meta.get("end_date"),
        "station_url": meta.get("station_url"),
        "station_image_url": None,
        "station_camera_url": None,
        "usgs_site_number": code.removeprefix("USGS-"),
        "usgs_time_zone": tz,
        "usgs_uses_dst": meta.get("uses_dst"),
        "measurement_method": meta.get("measurement_method"),
        "metadata_fetched_at": date.today().isoformat(),
    }
    dvars = _usgs_data_variables(meta)
    props.update(_daily_candidate_props(dvars))
    source = usgs_daily_source(dvars)
    props["usgs_daily_source"] = source
    if source == "resampled_hourly" and props.get("daily_or_better"):
        props["daily_provenance"] = source
        found = DAY_CONVENTIONS.get(f"usgs:resampled:{str(tz or '').upper()}")
        if found:
            props["day_convention"] = found
        props["notes"] = (
            f"{USGS_NOTE} No USGS daily series: daily values are the mean of "
            "the on-the-hour readings over the local standard-time day."
        )
    elif source == "native" and props.get("daily_or_better"):
        stats = sorted({
            d["notes"].split("USGS daily ")[1].split(".")[0]
            for d in dvars
            if d.get("type") in ("swe", "snwd") and d.get("interval") == "daily"
            and "USGS daily " in (d.get("notes") or "")
        })
        props["notes"] = (
            f"{USGS_NOTE} Daily values are the USGS daily "
            f"{' / '.join(stats) or 'statistic'}; the API does not state "
            "the day boundary."
        )
    return make_feature(lon, lat, props)


def run_usgs_workflow(client: Any = None) -> tuple[list[dict], list[dict]]:
    """Fetch USGS snow stations; return (all_features, daily_features).

    Four requests, all in ``get_all_stations``; ``get_metadata`` reads the
    client's cache.
    """
    client = client or USGSClient()
    print("=" * 60)
    print("[USGS] Fetching USGS snow stations (Water Data API v1)")
    try:
        stations = client.get_all_stations()
    except Exception as exc:
        logger.error("USGS station fetch failed: %s", exc)
        return [], []
    print(f"  Total USGS snow stations: {len(stations):,}")
    all_features = [
        usgs_station_to_feature(client.get_metadata(s["station_id"]))
        for s in stations
    ]
    daily_features = [
        f for f in all_features
        if f["properties"].get("has_daily_swe") or f["properties"].get("has_daily_snwd")
    ]
    print(f"  Daily-or-better candidates: {len(daily_features):,}")
    return all_features, daily_features


def main() -> None:
    ap = argparse.ArgumentParser(
        description=(
            "Create station GeoJSON inventories from all configured clients."
        )
    )
    ap.add_argument(
        "--output",
        default=str(ALL_STATIONS_OUT),
        help="Path for the combined all-stations GeoJSON (default: all_snow_stations.geojson)",
    )
    ap.add_argument(
        "--skip-awdb",
        action="store_true",
        help="Skip AWDB client (useful for testing CDEC/DataBC only)",
    )
    ap.add_argument(
        "--skip-cdec",
        action="store_true",
        help="Skip CDEC client",
    )
    ap.add_argument(
        "--skip-databc",
        action="store_true",
        help="Skip DataBC client",
    )
    ap.add_argument(
        "--skip-station-images",
        action="store_true",
        help=(
            "Skip fetching ASWS station photo URLs from the AQRT BCMOE portal. "
            "Saves ~2-5 minutes but omits station_image_url for BC Snow Survey stations."
        ),
    )
    ap.add_argument(
        "--skip-nve",
        action="store_true",
        help="Skip NVE client",
    )
    ap.add_argument(
        "--skip-yukon",
        action="store_true",
        help="Skip Yukon (AquaCache) client",
    )
    ap.add_argument(
        "--skip-hydroquebec",
        action="store_true",
        help="Skip Hydro-Québec client",
    )
    ap.add_argument(
        "--skip-alberta",
        action="store_true",
        help="Skip Alberta River Basins client",
    )
    ap.add_argument(
        "--skip-slf",
        action="store_true",
        help="Skip SLF (IMIS, study plots, GCOS) client",
    )
    ap.add_argument(
        "--skip-snih",
        action="store_true",
        help="Skip SNIH (Argentina) client",
    )
    ap.add_argument(
        "--skip-ceaza",
        action="store_true",
        help="Skip CEAZA-Met (Chile) client",
    )
    ap.add_argument(
        "--skip-fmi",
        action="store_true",
        help="Skip FMI (Finland) client",
    )
    ap.add_argument(
        "--skip-usgs",
        action="store_true",
        help="Skip USGS Water Data APIs client",
    )
    args = ap.parse_args()

    today = date.today().isoformat()
    all_features_merged: list[dict] = []
    daily_count = 0

    # ── Fetch bias correction table (used by AWDB) ────────────────────────────
    print("Fetching NRCS air temp bias correction table...")
    bias_table = fetch_bias_table()
    print(
        f"  {len(bias_table):,} stations in bias table "
        f"({sum(1 for v in bias_table.values() if v.get('status') == 'Complete')} Complete, "
        f"{sum(1 for v in bias_table.values() if v.get('status') == 'Biased')} Biased)"
    )

    # ── AWDB ──────────────────────────────────────────────────────────────────
    if not args.skip_awdb:
        awdb_all: list[dict] = []
        awdb_daily: list[dict] = []
        try:
            awdb_all, awdb_daily = run_awdb_workflow(bias_table)
        except Exception as exc:
            logger.warning("[AWDB] Workflow failed: %s", exc)
        awdb_all, awdb_daily, fresh = keep_previous_if_empty(
            "AWDB", AWDB_GEOJSON_OUT, awdb_all, awdb_daily
        )
        if fresh:
            write_geojson(
                AWDB_GEOJSON_OUT,
                awdb_all,
                {
                    "generated": today,
                    "source": "USDA NRCS AWDB REST API v1",
                    "client": "awdb",
                    "networks": AWDB_NETWORKS,
                    "description": (
                        "All AWDB stations with WTEQ and/or SNWD at any "
                        "duration — including periodic snow courses "
                        "(SNOW) and aerial markers (MPRC). Includes full "
                        "element inventory. Only stations with daily-or-"
                        "better snow data appear in "
                        "all_snow_stations.geojson."
                    ),
                    "total": len(awdb_all),
                },
            )
        all_features_merged.extend(awdb_all)
        daily_count += len(awdb_daily)
        print(
            f"[AWDB] {len(awdb_daily):,} daily stations added to merged GeoJSON"
        )

    # ── CDEC ──────────────────────────────────────────────────────────────────
    if not args.skip_cdec:
        cdec_all: list[dict] = []
        cdec_daily: list[dict] = []
        try:
            cdec_all, cdec_daily = run_cdec_workflow()
        except Exception as exc:
            logger.warning("[CDEC] Workflow failed: %s", exc)
        cdec_all, cdec_daily, fresh = keep_previous_if_empty(
            "CDEC", CDEC_GEOJSON_OUT, cdec_all, cdec_daily
        )
        if fresh:
            write_geojson(
                CDEC_GEOJSON_OUT,
                cdec_all,
                {
                    "generated": today,
                    "source": "CDEC — California Data Exchange Center (CA DWR)",
                    "client": "cdec",
                    "description": (
                        "All CDEC stations with snow sensors (3, 18, 82), "
                        "including manual snow courses (periodic) and "
                        "automated snow pillows (daily). "
                        "Only stations with probe-verified daily data are "
                        "daily_or_better in all_snow_stations.geojson."
                    ),
                    "total": len(cdec_all),
                },
            )
        all_features_merged.extend(cdec_all)
        daily_count += len(cdec_daily)
        print(
            f"[CDEC] {len(cdec_daily):,} daily stations added to merged GeoJSON"
        )

    # ── DataBC ────────────────────────────────────────────────────────────────
    if not args.skip_databc:
        databc_all: list[dict] = []
        databc_daily: list[dict] = []
        try:
            databc_all, databc_daily = run_databc_workflow(
                fetch_images=not args.skip_station_images,
            )
        except Exception as exc:
            logger.warning("[DataBC] Workflow failed: %s", exc)
        databc_all, databc_daily, fresh = keep_previous_if_empty(
            "DataBC", DATABC_GEOJSON_OUT, databc_all, databc_daily
        )
        if fresh:
            write_geojson(
                DATABC_GEOJSON_OUT,
                databc_all,
                {
                    "generated": today,
                    "source": (
                        "BC Data Catalogue — BC Ministry of Environment "
                        "(BC OpenMaps WFS)"
                    ),
                    "client": "databc",
                    "description": (
                        "All BC snow survey stations: ASWS (automated, daily SWE) "
                        "and MSS (manual snow courses, periodic). "
                        "Only ASWS stations appear in all_snow_stations.geojson."
                    ),
                    "total": len(databc_all),
                },
            )
        all_features_merged.extend(databc_all)
        daily_count += len(databc_daily)
        print(
            f"[DataBC] {len(databc_daily):,} daily stations added to merged GeoJSON"
        )

    # ── NVE ───────────────────────────────────────────────────────────────────
    if not args.skip_nve:
        nve_all: list[dict] = []
        nve_daily: list[dict] = []
        try:
            nve_all, nve_daily = run_nve_workflow()
        except Exception as exc:
            logger.warning("[NVE] Workflow failed: %s", exc)
        nve_all, nve_daily, fresh = keep_previous_if_empty(
            "NVE", NVE_GEOJSON_OUT, nve_all, nve_daily
        )
        if fresh:
            write_geojson(
                NVE_GEOJSON_OUT,
                nve_all,
                {
                    "generated": today,
                    "source": "NVE HydAPI v1 — https://hydapi.nve.no/api/v1",
                    "client": "nve",
                    "description": (
                        "All NVE (Norwegian Water Resources and Energy Directorate) "
                        "snow monitoring stations with SWE (parameter 2003) and/or "
                        "snow depth (parameter 2002). Daily automated measurements."
                    ),
                    "total": len(nve_all),
                },
            )
        all_features_merged.extend(nve_all)
        daily_count += len(nve_daily)
        print(
            f"[NVE] {len(nve_daily):,} daily stations added to merged GeoJSON"
        )

    # ── Yukon ─────────────────────────────────────────────────────────────────
    if not args.skip_yukon:
        yukon_all: list[dict] = []
        yukon_daily: list[dict] = []
        try:
            yukon_all, yukon_daily = run_yukon_workflow()
        except Exception as exc:
            logger.warning("[Yukon] Workflow failed: %s", exc)
        yukon_all, yukon_daily, fresh = keep_previous_if_empty(
            "Yukon", YUKON_GEOJSON_OUT, yukon_all, yukon_daily
        )
        if fresh:
            write_geojson(
                YUKON_GEOJSON_OUT,
                yukon_all,
                {
                    "generated": today,
                    "source": (
                        "Yukon Water Data (AquaCache) API v2 — "
                        "https://service.yukon.ca/water-data/api/v2"
                    ),
                    "client": "yukon",
                    "license": (
                        f"{YUKON_LICENSE} (Government of Yukon data); "
                        f"{OGL_CANADA} (ECCC data, the YKEC stations)"
                    ),
                    "license_url": YUKON_LICENSE_URL,
                    "attribution": (
                        "Government of Yukon, Department of Environment, "
                        "Water Science and Stewardship Branch. Contains "
                        "information licensed under the Open Government "
                        "Licence – Yukon. The YKEC stations' data are "
                        "Environment and Climate Change Canada's, via Yukon "
                        "Water Data (AquaCache): credit ECCC for them. Each "
                        "feature's data_owner, license and attribution say "
                        "which applies."
                    ),
                    "description": (
                        "All Yukon snow monitoring stations: manual snow "
                        "courses (YSS, periodic Feb/Mar/Apr/May surveys), "
                        "automated snow-weather stations with snow-pillow "
                        "SWE (YSS), and ECCC climate stations with daily "
                        "snow depth mirrored into AquaCache (YKEC). "
                        "Only stations with a continuous series appear in "
                        "all_snow_stations.geojson."
                    ),
                    "total": len(yukon_all),
                },
            )
        all_features_merged.extend(yukon_all)
        daily_count += len(yukon_daily)
        print(
            f"[Yukon] {len(yukon_daily):,} daily stations added to merged GeoJSON"
        )

    # ── Hydro-Québec ──────────────────────────────────────────────────────────
    if not args.skip_hydroquebec:
        hq_all: list[dict] = []
        hq_daily: list[dict] = []
        try:
            hq_all, hq_daily = run_hydroquebec_workflow()
        except Exception as exc:
            logger.warning("[Hydro-Québec] Workflow failed: %s", exc)
        hq_all, hq_daily, fresh = keep_previous_if_empty(
            "Hydro-Québec", HYDROQUEBEC_GEOJSON_OUT, hq_all, hq_daily
        )
        if fresh:
            write_geojson(
                HYDROQUEBEC_GEOJSON_OUT,
                hq_all,
                {
                    "generated": today,
                    "source": (
                        "Hydro-Québec open data (Opendatasoft), dataset "
                        "donnees-hydrometeorologiques"
                    ),
                    "client": "hydroquebec",
                    "license": HYDROQUEBEC_LICENSE,
                    "license_url": HYDROQUEBEC_LICENSE_URL,
                    "description": (
                        "Hydro-Québec stations listing SWE (GMON passive "
                        "gamma, 6-hourly) or snow depth (hourly). The feed "
                        "holds only a rolling ~10-day window; the archive "
                        "accumulates it nightly. CC BY-NC 4.0: attribution "
                        "required, no commercial use."
                    ),
                    "references": [
                        HYDROQUEBEC_DATASET_PAGE,
                        HYDROQUEBEC_LICENSE_URL,
                        "https://doi.org/10.5281/zenodo.4734371",
                    ],
                    "total": len(hq_all),
                },
            )
        all_features_merged.extend(hq_all)
        daily_count += len(hq_daily)
        print(
            f"[Hydro-Québec] {len(hq_daily):,} daily stations added to "
            f"merged GeoJSON"
        )

    # ── Alberta ───────────────────────────────────────────────────────────────
    if not args.skip_alberta:
        ab_all: list[dict] = []
        ab_daily: list[dict] = []
        try:
            ab_all, ab_daily = run_alberta_workflow()
        except Exception as exc:
            logger.warning("[Alberta] Workflow failed: %s", exc)
        ab_all, ab_daily, fresh = keep_previous_if_empty(
            "Alberta", ALBERTA_GEOJSON_OUT, ab_all, ab_daily
        )
        if fresh:
            write_geojson(
                ALBERTA_GEOJSON_OUT,
                ab_all,
                {
                    "generated": today,
                    "source": (
                        "Alberta River Basins (rivers.alberta.ca) — the "
                        "public page's ArcGIS catalog and WISKI download"
                    ),
                    "client": "alberta",
                    "license": None,
                    "description": (
                        "All Alberta River Basins stations with automated or "
                        "manual SWE / snow depth: AEPA pillows, other "
                        "operators' depth sensors, snow courses (periodic), "
                        "and BC Snow Survey / SNOTEL mirrors (inventory only, "
                        "linked by mirror_of; archived through their own "
                        "clients). No licence is stated; data are "
                        "provisional per the download disclaimer."
                    ),
                    "references": [
                        "https://rivers.alberta.ca/",
                        "https://www.alberta.ca/disclaimer.aspx",
                    ],
                    "total": len(ab_all),
                },
            )
        all_features_merged.extend(ab_all)
        daily_count += len(ab_daily)
        print(f"[Alberta] {len(ab_daily):,} daily stations added to merged GeoJSON")

    # ── SLF ───────────────────────────────────────────────────────────────────
    if not args.skip_slf:
        slf_all: list[dict] = []
        slf_daily: list[dict] = []
        try:
            slf_all, slf_daily = run_slf_workflow()
        except Exception as exc:
            logger.warning("[SLF] Workflow failed: %s", exc)
        slf_all, slf_daily, fresh = keep_previous_if_empty(
            "SLF", SLF_GEOJSON_OUT, slf_all, slf_daily
        )
        if fresh:
            write_geojson(
                SLF_GEOJSON_OUT,
                slf_all,
                {
                    "generated": today,
                    "source": (
                        "WSL SLF — measurement-data.slf.ch (IMIS, study "
                        "plots) and EnviDat (GCOS SWE)"
                    ),
                    "client": "slf",
                    "license": "CC BY 4.0 (IMIS, study plots); ODbL 1.0 + DbCL 1.0 (GCOS)",
                    "attribution": SLF_ATTRIBUTION,
                    "description": (
                        "SLF IMIS automatic stations and manual study plots "
                        "(daily snow depth), and the 11 GCOS sites (biweekly "
                        "manual SWE, periodic). Codes are SLF-IMIS-<id>, "
                        "SLF-SP-<id> and SLF-GCOS-<id>; slf_station_id holds "
                        "SLF's own id."
                    ),
                    "references": [
                        "https://measurement-data.slf.ch/",
                        "https://doi.org/10.16904/envidat.406",
                        "https://doi.org/10.16904/envidat.408",
                        "https://doi.org/10.16904/15",
                        "https://www.slf.ch/en/services-and-products/slf-data-service/",
                    ],
                    "total": len(slf_all),
                },
            )
        all_features_merged.extend(slf_all)
        daily_count += len(slf_daily)
        print(f"[SLF] {len(slf_daily):,} daily stations added to merged GeoJSON")

    # ── SNIH ──────────────────────────────────────────────────────────────────
    if not args.skip_snih:
        snih_all: list[dict] = []
        snih_daily: list[dict] = []
        try:
            snih_all, snih_daily = run_snih_workflow()
        except Exception as exc:
            logger.warning("[SNIH] Workflow failed: %s", exc)
        snih_all, snih_daily, fresh = keep_previous_if_empty(
            "SNIH", SNIH_GEOJSON_OUT, snih_all, snih_daily
        )
        if fresh:
            write_geojson(
                SNIH_GEOJSON_OUT,
                snih_all,
                {
                    "generated": today,
                    "source": (
                        "SNIH — Base de Datos Hidrológica Integrada "
                        "(snih.hidricosargentina.gob.ar page methods)"
                    ),
                    "client": "snih",
                    "license": "SNIH terms of use (free use incl. commercial; cite SIPH / the network and the last-update date)",
                    "description": (
                        "The 50 SNIH stations with a snow parameter: 34 snow "
                        "pillows (validated daily SWE to 2023–2024, raw "
                        "telemetry to the present) and manual snow courses "
                        "(periodic). Codes are SNIH-<Codigo>."
                    ),
                    "references": [
                        "https://snih.hidricosargentina.gob.ar/",
                        SNIH_TERMS_URL,
                    ],
                    "total": len(snih_all),
                },
            )
        all_features_merged.extend(snih_all)
        daily_count += len(snih_daily)
        print(f"[SNIH] {len(snih_daily):,} daily stations added to merged GeoJSON")

    # ── CEAZA ─────────────────────────────────────────────────────────────────
    # CEAZA-Met's terms ask for a registered user name before any use, so
    # the station list is not read either until CEAZA_USER is set.  A
    # previously built inventory is still carried (keep_previous_if_empty).
    if not args.skip_ceaza:
        ceaza_all: list[dict] = []
        ceaza_daily: list[dict] = []
        user = ceaza_user()
        if not user:
            print(
                "[CEAZA] skipped: CEAZA_USER is not set (CEAZA-Met asks "
                "users to register a user name first)"
            )
        else:
            try:
                ceaza_all, ceaza_daily = run_ceaza_workflow(user)
            except Exception as exc:
                logger.warning("[CEAZA] Workflow failed: %s", exc)
        if user or CEAZA_GEOJSON_OUT.exists():
            ceaza_all, ceaza_daily, fresh = keep_previous_if_empty(
                "CEAZA", CEAZA_GEOJSON_OUT, ceaza_all, ceaza_daily
            )
            if fresh:
                write_geojson(
                    CEAZA_GEOJSON_OUT,
                    ceaza_all,
                    {
                        "generated": today,
                        "source": "CEAZA-Met web service — https://www.ceazamet.cl/ws/pop_ws.php",
                        "client": "ceaza",
                        "license": None,
                        "attribution": CEAZA_ATTRIBUTION,
                        "description": (
                            "CEAZA-Met stations with a snow sensor (depth, "
                            "SWE or snow weight), Coquimbo and Atacama "
                            "Andes, Chile. Raw logger data, not quality "
                            "controlled; ceaza_sensor_plan says which sensor "
                            "the archive uses for which dates."
                        ),
                        "references": [
                            CEAZA_HOME_URL,
                            "https://www.ceazamet.cl/ws/pop_ws_doc.php",
                        ],
                        "total": len(ceaza_all),
                    },
                )
            all_features_merged.extend(ceaza_all)
            daily_count += len(ceaza_daily)
            print(f"[CEAZA] {len(ceaza_daily):,} daily stations added to merged GeoJSON")

    # ── FMI ───────────────────────────────────────────────────────────────────
    if not args.skip_fmi:
        fmi_all: list[dict] = []
        fmi_daily: list[dict] = []
        try:
            fmi_all, fmi_daily = run_fmi_workflow()
        except Exception as exc:
            logger.warning("[FMI] Workflow failed: %s", exc)
        fmi_all, fmi_daily, fresh = keep_previous_if_empty(
            "FMI", FMI_GEOJSON_OUT, fmi_all, fmi_daily
        )
        if fresh:
            write_geojson(
                FMI_GEOJSON_OUT,
                fmi_all,
                {
                    "generated": today,
                    "source": "FMI open-data WFS — https://opendata.fmi.fi/wfs",
                    "client": "fmi",
                    "license": "CC BY 4.0",
                    "attribution": "Finnish Meteorological Institute",
                    "description": (
                        "Every station of FMI's four snow-depth networks "
                        "(automatic weather, manned weather, climate and "
                        "precipitation stations), open and closed. Daily "
                        "snow depth, no SWE. fmi_served says whether the "
                        "observation service knows the station; codes are "
                        "FMI-<fmisid>."
                    ),
                    "references": [
                        "https://en.ilmatieteenlaitos.fi/open-data-manual-fmi-wfs-services",
                        "https://en.ilmatieteenlaitos.fi/open-data-licence",
                        "https://en.ilmatieteenlaitos.fi/observation-stations",
                    ],
                    "total": len(fmi_all),
                },
            )
        all_features_merged.extend(fmi_all)
        daily_count += len(fmi_daily)
        print(f"[FMI] {len(fmi_daily):,} daily candidates added to merged GeoJSON")

    # ── USGS ──────────────────────────────────────────────────────────────────
    # USGSClient is newer than the pinned easysnowdata; until the pin
    # reaches it, a previously built inventory is still carried.
    if not args.skip_usgs:
        usgs_all: list[dict] = []
        usgs_daily: list[dict] = []
        if USGSClient is None:
            print(
                "[USGS] skipped: the installed easysnowdata has no USGSClient "
                "(raise the easysnowdata pin)"
            )
        else:
            try:
                usgs_all, usgs_daily = run_usgs_workflow()
            except Exception as exc:
                logger.warning("[USGS] Workflow failed: %s", exc)
        if USGSClient is not None or USGS_GEOJSON_OUT.exists():
            usgs_all, usgs_daily, fresh = keep_previous_if_empty(
                "USGS", USGS_GEOJSON_OUT, usgs_all, usgs_daily
            )
            if fresh:
                write_geojson(
                    USGS_GEOJSON_OUT,
                    usgs_all,
                    {
                        "generated": today,
                        "source": "USGS Water Data OGC API v1 — https://api.waterdata.usgs.gov/ogcapi/v1",
                        "client": "usgs",
                        "license": "Public domain (CC0 1.0 on the DOI record)",
                        "attribution": "U.S. Geological Survey",
                        "description": (
                            "USGS monitoring locations with a SWE or snow-depth "
                            "series: mostly NGWOS meteorological stations in the "
                            "Colorado headwaters (hourly SWE, depth, density), "
                            "plus highway and research sites in the Northeast "
                            "and Wyoming. usgs_daily_source says whether the "
                            "archive uses a USGS daily series or the mean of "
                            "hourly readings. Codes are USGS-<site number>."
                        ),
                        "references": [
                            USGS_DOC_URL,
                            USGS_CITATION_DOI,
                            "https://www.usgs.gov/mission-areas/water-resources/science/next-generation-water-observing-system-ngwos",
                        ],
                        "total": len(usgs_all),
                    },
                )
            all_features_merged.extend(usgs_all)
            daily_count += len(usgs_daily)
            print(f"[USGS] {len(usgs_daily):,} daily candidates added to merged GeoJSON")

    # ── Write merged all_snow_stations.geojson ──────────────────────────────
    all_features_merged = drop_invalid_coordinates(all_features_merged)
    retained = retain_vanished_stations(
        Path(args.output), all_features_merged, today
    )
    if retained:
        print(
            f"Retained {retained:,} stations missing from their source "
            f"station list (DESIGN.md §6.4)"
        )
    carried = carry_forward_record_dates(
        Path(args.output), all_features_merged
    )
    if carried:
        print(f"Carried forward record/verified fields for {carried:,} stations")

    linked = annotate_possible_duplicates(all_features_merged)
    print(f"Cross-linked possible duplicates on {linked:,} features")

    # Retained stations and fallback inventories come from files written
    # before the field existed.
    for feat in all_features_merged:
        props = feat.setdefault("properties", {})
        if not props.get("day_convention"):
            props["day_convention"] = day_convention(props)
    mirrored = link_alberta_mirrors(all_features_merged)
    if mirrored:
        print(f"Linked {mirrored:,} Alberta mirrors to their twins")
    borrowed = borrow_operators_from_twins(all_features_merged)
    if borrowed:
        print(f"Borrowed operators from native twins for {borrowed:,} stations")
    pruned = prune_non_daily_duplicates(all_features_merged)
    if pruned:
        print(
            f"Pruned duplicate links involving periodic stations "
            f"on {pruned:,} features"
        )

    print("=" * 60)
    print(
        f"Writing merged all_snow_stations.geojson "
        f"({len(all_features_merged):,} features, "
        f"{daily_count:,} daily-or-better candidates)"
    )
    clients_used = sorted(
        {
            f.get("properties", {}).get("client", "")
            for f in all_features_merged
        }
    )
    by_client = Counter(
        f.get("properties", {}).get("client", "")
        for f in all_features_merged
    )
    print(f"  By client: {dict(by_client)}")

    write_geojson(
        Path(args.output),
        all_features_merged,
        {
            "generated": today,
            "clients": clients_used,
            "description": (
                "Combined inventory of ALL known snow point-observation "
                "stations (SWE and/or snow depth) from AWDB (US + partner "
                "networks), CDEC (California), DataBC (BC, Canada), NVE "
                "(Norway), Yukon AquaCache, Hydro-Québec (Québec; CC "
                "BY-NC 4.0, non-commercial), Alberta River Basins, SLF "
                "(Switzerland), SNIH (Argentina), CEAZA-Met (Chile), "
                "FMI (Finland) and USGS (United States) "
                "— including periodic snow "
                "courses and other manual sites. daily_or_better marks "
                "stations with a (probe-verified, see daily_verified) "
                "daily-or-better record; the CSV archive and live map "
                "cover exactly those. The same physical site may appear "
                "once per access path — see possible_duplicates. "
                "Schema: DESIGN.md §6.1."
            ),
            "references": [
                "https://github.com/egagli/global_snow_networks/blob/main/DESIGN.md",
                "https://github.com/egagli/global_snow_networks/blob/main/docs/SOURCES.md",
            ],
            "total": len(all_features_merged),
            "by_client": dict(by_client),
        },
    )
    print("\nDone.")


if __name__ == "__main__":
    main()
