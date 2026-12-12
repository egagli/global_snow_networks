#!/usr/bin/env python3
"""
Generate the live interactive SWE / Snow Depth percent-of-normal map.

Input: station CSV directory + station geojson
Output: live_swe_map.html + charts/*.json

The frontend template and behavior are kept in parity with the prior
implementation so the map looks and feels the same.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib import request

import numpy as np
import pandas as pd
from easysnowdata.processing.wateryear import (
    day_of_water_year,
    water_year,
    water_year_start,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

GEOJSON_PATH = REPO_ROOT / "all_snow_stations.geojson"
CSV_DIR = REPO_ROOT / "data" / "stations"
OUTPUT_HTML = REPO_ROOT / "live_swe_map.html"
CHARTS_DIR = REPO_ROOT / "charts"
ASSET_CACHE_DIR = REPO_ROOT / ".cache" / "live_map_assets"

LEAFLET_CSS_URL = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
LEAFLET_JS_URL = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
PLOTLY_JS_URL = "https://cdn.plot.ly/plotly-basic-2.30.0.min.js"

N_DOWY = 366
MIN_YEARS = 10

REF_PERIODS = {
    "por": (None, None),
    "n9120": (1991, 2020),
    "n8110": (1981, 2010),
    "n7100": (1971, 2000),
}

# Past water years the page offers in its "Water year" menu, besides the
# current one.  Their daily values are not embedded in the page (one full
# season of every station is ~11 MB); each is written to
# ``charts/wy_<WY>.json`` and fetched when chosen.
N_PAST_WYS = 2

# ── Context imagery (browser-side, best-effort — DESIGN.md §8) ───────────────
# Microsoft Planetary Computer serves a keyless, CORS-enabled STAC search plus
# a renderer that crops an arbitrary bbox out of a *single* scene at native
# resolution, so a station-scale chip needs no build-time raster work and no
# committed image assets.  Nothing here runs in this script: the browser talks
# to MPC only when a station panel opens, and every failure degrades to a
# message.  Station values, marker colors, and charts never depend on it.
#
# Sentinel-2 L2A only: 10 m, ~5-day revisit, global, free.  HLS needs an
# Earthdata login and Planet is licensed, so neither can be reached from a
# public static page.
#
# Renders are lists of (key, value) pairs — the frontend feeds them to
# URLSearchParams, which encodes them and preserves the repeated `assets` /
# `rescale` keys that titiler needs in band order.
IMAGERY_CONFIG = {
    "enabled": True,
    "collection": "sentinel-2-l2a",
    "collection_label": "Sentinel-2 L2A",
    "search_url": "https://planetarycomputer.microsoft.com/api/stac/v1/search",
    "render_url": (
        "https://planetarycomputer.microsoft.com/api/data/v1/item/bbox"
    ),
    "stats_url": (
        "https://planetarycomputer.microsoft.com/api/data/v1/item/statistics"
    ),
    "item_url": (
        "https://planetarycomputer.microsoft.com/api/stac/v1/collections"
        "/sentinel-2-l2a/items"
    ),
    "credit": "Copernicus Sentinel-2 L2A via Microsoft Planetary Computer",
    "credit_url": "https://planetarycomputer.microsoft.com/dataset/sentinel-2-l2a",
    # Search windows, in days back from the date the slider is on.
    "recent_window_days": 45,
    "clearest_window_days": 90,
    # Polar-night latitudes get no optical acquisitions for months; widen once
    # rather than reporting "no imagery" for every Norwegian station in January.
    "empty_window_days": 400,
    "search_limit": 40,
    "max_scenes": 6,
    "chip_max_size": 640,
    "chip_hires_max_size": 1400,
    "thumb_max_size": 160,
    "chip_aspect": 1.5,
    "extent_min_km": 1,
    "extent_max_km": 30,
    "extent_step_km": 1,
    "default_extent_km": 10,
    "default_render": "true_color",
    # Per-chip contrast. A fixed 0–10000 rescale spends almost the whole
    # output range on brightness the chip does not contain: a 1 km forest
    # chip spans roughly 1100–1800 reflectance and renders as near-black
    # mud. The statistics endpoint returns percentiles for the exact chip,
    # which become the stretch. `stats_min_span` keeps a uniform chip (solid
    # cloud, solid snow) from having its sensor noise stretched to full range.
    "stats_percentiles": [2, 98],
    "stats_max_size": 128,
    "stats_min_span": 500,
    # Thumbnails reuse the selected scene's stretch, loosened by this factor
    # so brighter or darker dates in the strip do not clip to flat white.
    "thumb_stretch_factor": 1.6,
    "renders": {
        # TCI (the `visual` asset) clips hard on snow, so these are raw bands.
        # Per-band percentiles white-balance the chip, which reads far more
        # naturally than one shared stretch (that leaves forest neon green).
        "true_color": {
            "label": "True color",
            "bands": ["B04", "B03", "B02"],
            "stretch": "per_band",
            "fallback_rescale": [[0, 10000], [0, 10000], [0, 10000]],
            "color_formula": "gamma RGB 1.1",
        },
        # Snow is dark in SWIR and bright in NIR; cloud is bright in both.
        # B11/B08/B04 therefore renders snow cyan and cloud white/grey — the
        # single most useful view for "is that snow or weather?". That reading
        # is a *ratio* between the bands, so this render stretches all three
        # together: stretching per band re-brightens SWIR, turns bare ground
        # red, and destroys the very distinction the render exists for.
        "swir": {
            "label": "SWIR false color (snow vs cloud)",
            "bands": ["B11", "B08", "B04"],
            "stretch": "common",
            "fallback_rescale": [[0, 9000], [0, 11000], [0, 11000]],
            "color_formula": "gamma RGB 1.15",
        },
    },
    # STAC fields extension: the full 40-item response is ~600 kB, trimmed
    # to ~20 kB.  `geometry` stays — the frontend uses the granule footprint
    # to skip scenes that only clip the corner of the chip.
    "search_fields": {
        "include": [
            "id", "geometry", "properties.datetime",
            "properties.eo:cloud_cover", "properties.platform",
        ],
        "exclude": ["assets", "links", "stac_extensions", "bbox", "collection"],
    },
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger(__name__)


def _clean_meta_text(raw) -> str:
    if raw is None:
        return ""
    if pd.isna(raw):
        return ""
    s = str(raw).strip()
    if s.lower() in ("nan", "none", ""):
        return ""
    return s


_NUPOINT_BASE = "https://pvs.nupointsystems.com"


def _camera_snapshot_url(cam: str) -> str:
    """Latest still frame for a live-camera link, or "" if unknown.

    BC's satellite cameras (NuPoint) serve the newest frame at
    ``latest.php?pass=<token>`` for the same token their photo-slider
    page takes, so the panel can show the frame and still link the page.
    """
    if not cam.startswith(_NUPOINT_BASE):
        return ""
    if "/latest.php" in cam:
        return cam
    query = cam.split("#", 1)[0].partition("?")[2]
    for part in query.split("&"):
        if part.startswith("pass="):
            return f"{_NUPOINT_BASE}/latest.php?{part}"
    return ""


# Display order/labels for the shared interval enum
# (easysnowdata.stations.clients._common);
# unknown values render last under their raw name rather than disappearing.
_INTERVAL_ORDER = (
    "daily", "sub_daily", "hourly", "sub_hourly", "instantaneous",
    "semi_monthly", "monthly", "annual", "periodic",
)
_INTERVAL_LABELS = {
    "daily": "Daily", "sub_daily": "Sub-daily", "hourly": "Hourly",
    "sub_hourly": "Sub-hourly", "instantaneous": "Instantaneous",
    "semi_monthly": "Semi-monthly", "monthly": "Monthly",
    "annual": "Annual", "periodic": "Periodic",
}


def _vars_by_interval(data_vars) -> list[list[str]]:
    """Group every data_variables entry by interval for the popups.

    Returns ``[[label, "NAME1, NAME2"], ...]`` covering ALL intervals a
    station serves — nothing is filtered out.
    """
    groups: dict[str, set] = {}
    for dv in data_vars or []:
        name = dv.get("name")
        if not name:
            continue
        groups.setdefault(str(dv.get("interval") or "unknown"), set()).add(
            str(name)
        )
    out = []
    for iv in _INTERVAL_ORDER:
        if iv in groups:
            out.append([_INTERVAL_LABELS[iv], ", ".join(sorted(groups.pop(iv)))])
    for iv in sorted(groups):
        out.append([iv, ", ".join(sorted(groups[iv]))])
    return out


def _build_chart_stats(pivot: pd.DataFrame) -> dict[str, list]:
    p10: list[float | None] = []
    p20: list[float | None] = []
    p30: list[float | None] = []
    p40: list[float | None] = []
    p50: list[float | None] = []
    p60: list[float | None] = []
    p70: list[float | None] = []
    p80: list[float | None] = []
    p90: list[float | None] = []
    mins: list[float | None] = []
    maxs: list[float | None] = []
    min_yrs: list[int | None] = []
    max_yrs: list[int | None] = []

    pr = pivot.reindex(range(1, N_DOWY + 1))
    for dowy in range(1, N_DOWY + 1):
        day = pr.loc[dowy].dropna()
        if day.empty:
            p10.append(None)
            p20.append(None)
            p30.append(None)
            p40.append(None)
            p50.append(None)
            p60.append(None)
            p70.append(None)
            p80.append(None)
            p90.append(None)
            mins.append(None)
            maxs.append(None)
            min_yrs.append(None)
            max_yrs.append(None)
            continue

        vals = day.to_numpy(dtype=float)
        years = day.index.to_numpy(dtype=int)

        q = np.quantile(
            vals,
            [0.10, 0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80, 0.90],
        )
        mn = float(np.min(vals))
        mx = float(np.max(vals))
        mn_year = int(years[np.where(vals == mn)[0][0]])
        mx_year = int(years[np.where(vals == mx)[0][0]])

        p10.append(round(float(q[0]), 3))
        p20.append(round(float(q[1]), 3))
        p30.append(round(float(q[2]), 3))
        p40.append(round(float(q[3]), 3))
        p50.append(round(float(q[4]), 3))
        p60.append(round(float(q[5]), 3))
        p70.append(round(float(q[6]), 3))
        p80.append(round(float(q[7]), 3))
        p90.append(round(float(q[8]), 3))
        mins.append(round(mn, 3))
        maxs.append(round(mx, 3))
        min_yrs.append(mn_year)
        max_yrs.append(mx_year)

    return {
        "p10": p10,
        "p20": p20,
        "p30": p30,
        "p40": p40,
        "p50": p50,
        "p60": p60,
        "p70": p70,
        "p80": p80,
        "p90": p90,
        "mins": mins,
        "maxs": maxs,
        "minYrs": min_yrs,
        "maxYrs": max_yrs,
    }


def _escape_inline_script(js_text: str) -> str:
    return js_text.replace("</script>", "<\\/script>")


def _load_asset_text(url: str, cache_name: str) -> str | None:
    cache_path = ASSET_CACHE_DIR / cache_name
    if cache_path.exists():
        return cache_path.read_text(encoding="utf-8")

    try:
        with request.urlopen(url, timeout=30) as resp:
            text = resp.read().decode("utf-8")
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(text, encoding="utf-8")
        return text
    except Exception as exc:
        logger.warning(f"Could not download frontend asset {url}: {exc}")
        return None


def _build_frontend_asset_tags() -> dict[str, str]:
    leaf_css = _load_asset_text(LEAFLET_CSS_URL, "leaflet.css")
    leaf_js = _load_asset_text(LEAFLET_JS_URL, "leaflet.js")
    plotly_js = _load_asset_text(PLOTLY_JS_URL, "plotly-basic-2.30.0.min.js")

    css_tag = (
        f"<style>\n{leaf_css}\n</style>"
        if leaf_css
        else f'<link rel="stylesheet" href="{LEAFLET_CSS_URL}"/>'
    )
    leaflet_js_tag = (
        f"<script>\n{_escape_inline_script(leaf_js)}\n</script>"
        if leaf_js
        else f'<script src="{LEAFLET_JS_URL}"></script>'
    )
    plotly_js_tag = (
        f"<script>\n{_escape_inline_script(plotly_js)}\n</script>"
        if plotly_js
        else f'<script src="{PLOTLY_JS_URL}"></script>'
    )

    return {
        "leaflet_css": css_tag,
        "leaflet_js": leaflet_js_tag,
        "plotly_js": plotly_js_tag,
    }


def _load_station_csv(csv_path: Path) -> pd.DataFrame | None:
    if not csv_path.exists():
        return None
    try:
        df = pd.read_csv(csv_path)
    except Exception as exc:
        logger.warning(f"Could not read CSV {csv_path.name}: {exc}")
        return None

    if "date" not in df.columns:
        return None

    out = pd.DataFrame()
    out["time"] = pd.to_datetime(df["date"], errors="coerce")
    out["WTEQ"] = pd.to_numeric(df.get("wteq_cm"), errors="coerce")
    out["SNWD"] = pd.to_numeric(df.get("snwd_cm"), errors="coerce")
    out = out.dropna(subset=["time"]).sort_values("time")
    if out.empty:
        return None
    return out


def station_hemisphere(lat) -> str:
    """``"southern"`` for a station south of the equator, else ``"northern"``.

    Water years follow the station's hemisphere (easysnowdata's
    ``processing.wateryear``): 1 October–30 September named for the year
    it ends in the north, 1 April–31 March named for the year it starts in
    the south, so a southern snow season is not split across two years.
    """
    try:
        return "southern" if float(lat) < 0 else "northern"
    except (TypeError, ValueError):
        return "northern"


def process_station_from_csv(
    code: str,
    csv_path: Path,
    meta: dict,
    today: pd.Timestamp,
    n_past_wys: int = N_PAST_WYS,
    recent_cutoff: pd.Timestamp | None = None,
) -> dict | None:
    df = _load_station_csv(csv_path)
    if df is None:
        return None

    # Every DOWY-indexed quantity below (medians, n-years, chart stats,
    # embedded seasons, today's percent of normal) is in the station's own
    # water year.
    hemisphere = station_hemisphere(meta.get("lat"))
    today_dowy = int(day_of_water_year(today, hemisphere))
    current_wy = int(water_year(today, hemisphere))
    # The page's date control spans one *northern* water year at a time
    # (the current one, or a past one chosen from its menu), which for a
    # southern station crosses 1 April once a year.  The current northern
    # year's station water years are embedded; each past northern year's
    # go to its own file (``_past``).
    north_start = water_year_start(today)
    north_wy = int(water_year(today))

    def station_wys(start: pd.Timestamp) -> list[int]:
        end = min(start + pd.DateOffset(years=1) - pd.Timedelta(days=1), today)
        return list(range(int(water_year(start, hemisphere)),
                          int(water_year(end, hemisphere)) + 1))

    embed_wys = station_wys(north_start)
    past_wys = {
        north_wy - k: station_wys(north_start - pd.DateOffset(years=k))
        for k in range(1, n_past_wys + 1)
    }

    df["_wy"] = water_year(df["time"], hemisphere).to_numpy()
    df["_dowy"] = day_of_water_year(df["time"], hemisphere).to_numpy()
    snow = df[(df["_dowy"] >= 1) & (df["_dowy"] <= N_DOWY)].copy()
    if snow.empty:
        return None

    cur: dict = {}
    for var in ("WTEQ", "SNWD"):
        if var in snow.columns:
            s = snow[var].dropna()
            if not s.empty:
                val = float(s.iloc[-1])
                if not np.isnan(val):
                    cur[var] = {
                        "val": round(val, 4),
                        "date": str(snow.loc[s.index[-1], "time"].date()),
                    }

    stat: dict = {}
    meds: dict = {}
    chart = {"wteq": None, "snwd": None}

    for var in ("WTEQ", "SNWD"):
        vk = var.lower()
        stat[vk] = {}

        if var not in snow.columns:
            for rk in REF_PERIODS:
                stat[vk][rk] = {"pct": None, "n": 0, "med": None}
                meds[f"pm_{rk}_{vk}"] = [0] * N_DOWY
                meds[f"pn_{rk}_{vk}"] = [0] * N_DOWY
            continue

        pivot = snow.pivot_table(
            index="_dowy",
            columns="_wy",
            values=var,
            aggfunc="first",
        )

        for rk, (y0, y1) in REF_PERIODS.items():
            if y0 is None:
                p = pivot
            else:
                cols = [c for c in pivot.columns if y0 <= c <= y1]
                p = pivot[cols] if cols else pd.DataFrame()

            if not p.empty and today_dowy in p.index:
                day = p.loc[today_dowy].dropna()
                n = len(day)
                med = float(day.median()) if n > 0 else None
            else:
                n = 0
                med = None

            cur_val = cur.get(var, {}).get("val")
            if cur_val is not None and med is not None and med > 1e-6:
                pct = round(cur_val / med * 100, 1)
            else:
                pct = None

            stat[vk][rk] = {
                "pct": pct,
                "n": n,
                "med": round(med, 2) if med is not None else None,
            }

            if not p.empty:
                pr = p.reindex(range(1, N_DOWY + 1))
                med_arr = (
                    (pr.median(axis=1) * 10)
                    .clip(0, 32767)
                    .fillna(0)
                    .round()
                    .astype(int)
                    .tolist()
                )
                n_arr = (
                    pr.count(axis=1)
                    .clip(0, 255)
                    .fillna(0)
                    .astype(int)
                    .tolist()
                )
            else:
                med_arr = [0] * N_DOWY
                n_arr = [0] * N_DOWY

            meds[f"pm_{rk}_{vk}"] = med_arr
            meds[f"pn_{rk}_{vk}"] = n_arr

        # A column that is all gaps leaves an empty pivot: no chart, not an
        # all-null one, so the panel can tell the variable is missing.
        chart[vk] = _build_chart_stats(pivot) if not pivot.empty else None

    def wy_entry_for(wy: int) -> dict:
        wy_df = snow[snow["_wy"] == wy].sort_values("_dowy")
        entry: dict = {}
        for var, vk in (("WTEQ", "wteq"), ("SNWD", "snwd")):
            if var not in wy_df.columns:
                continue
            sub = wy_df[["_dowy", var]].dropna()
            sub = sub[sub[var] >= 0]
            if not sub.empty:
                entry[vk] = {
                    "d": sub["_dowy"].astype(int).tolist(),
                    "v": [round(float(x), 4) for x in sub[var]],
                }
        return entry

    wy_data: dict = {}
    for wy in embed_wys:
        entry = wy_entry_for(wy)
        if entry:
            wy_data[str(wy)] = entry
    past_data: dict = {}
    for nwy, swys in past_wys.items():
        block = {str(w): e for w in swys if (e := wy_entry_for(w))}
        if block:
            past_data[str(nwy)] = block

    network = _clean_meta_text(meta.get("network_code")) or "?"
    state_code = _clean_meta_text(meta.get("state") or "")
    if not state_code and code.count("_") >= 2:
        state_code = code.split("_")[1]

    station_name = _clean_meta_text(meta.get("name") or code)
    vars_by_interval = _vars_by_interval(meta.get("data_variables"))

    obs_cols = [c for c in ("WTEQ", "SNWD") if c in df.columns]
    bdate = ""
    edate = ""
    if obs_cols:
        valid_mask = df[obs_cols].notna().any(axis=1)
        if valid_mask.any():
            valid_times = df.loc[valid_mask, "time"]
            bdate = str(valid_times.min().date())
            edate = str(valid_times.max().date())

    upd = (
        _clean_meta_text(meta.get("latest_record_date"))
        or _clean_meta_text(meta.get("csv_refreshed_at_utc"))
        or _clean_meta_text(meta.get("metadata_fetched_at"))
        or edate
    )

    return {
        "lat": round(meta["lat"], 5),
        "lon": round(meta["lon"], 5),
        # "S": water years run 1 April–31 March, named for the start year
        "hem": "S" if hemisphere == "southern" else "N",
        "name": station_name,
        "url": _clean_meta_text(meta.get("station_url")),
        "img": _clean_meta_text(meta.get("station_image_url")),
        "net": network,
        "op": _clean_meta_text(meta.get("operator")),
        "cli": _clean_meta_text(meta.get("client")),
        "st": state_code,
        "elev_m": meta.get("elevation"),
        "bdate": bdate,
        "edate": edate,
        "vars": vars_by_interval,
        "upd": upd,
        "mtype": "automated",
        "dp": _clean_meta_text(meta.get("data_provider")),
        # set only for stations retained after vanishing upstream (§6.4)
        "gone": _clean_meta_text(meta.get("missing_upstream_since")),
        "cam": _clean_meta_text(meta.get("station_camera_url")),
        "camimg": _camera_snapshot_url(
            _clean_meta_text(meta.get("station_camera_url"))
        ),
        "prov": _clean_meta_text(meta.get("daily_provenance")),
        "dups": meta.get("possible_duplicates") or [],
        "wteq": cur.get("WTEQ", {}).get("val"),
        "snwd": cur.get("SNWD", {}).get("val"),
        "wteq_d": cur.get("WTEQ", {}).get("date"),
        "snwd_d": cur.get("SNWD", {}).get("date"),
        "stat": stat,
        **meds,
        "wy": wy_data,
        # Daily data since the start of the earliest water year the page
        # offers: stations without are hidden until the "historical"
        # overlay is switched on.
        "rec": bool(
            recent_cutoff is None
            or (edate and pd.Timestamp(edate) >= recent_cutoff)
        ),
        "_chart": chart,
        "_past": past_data,
    }


_HTML_TEMPLATE = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<!-- Google tag (gtag.js) — GA4 property shared with egagli.github.io.
     Inside egagli.github.io/maps/*.html the wrapper page already counted this
     visit, so skip the page view there and mark events as embedded. -->
<script async src="https://www.googletagmanager.com/gtag/js?id=G-M59931E34K"></script>
<script>
  window.dataLayer = window.dataLayer || [];
  function gtag(){dataLayer.push(arguments);}
  gtag('js', new Date());
  var gaEmbedded = window.self !== window.top;
  gtag('set', { embedded: gaEmbedded });
  gtag('config', 'G-M59931E34K', { send_page_view: !gaEmbedded });
</script>
<title>Live SWE Map</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"/>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script src="https://cdn.plot.ly/plotly-basic-2.30.0.min.js"></script>
<style>
*{box-sizing:border-box;margin:0;padding:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Arial,sans-serif}
html,body{height:100%;overflow:hidden}
#app{display:flex;flex-direction:column;height:100%}
#topbar{background:#1a2a3a;color:#eee;padding:6px 12px;display:flex;
  flex-direction:column;align-items:stretch;gap:8px;z-index:1000;flex-shrink:0;position:relative}
#map-title-block{display:flex;flex-direction:column;align-items:center;gap:2px}
#map-title-main{font-weight:650;font-size:16px;line-height:1.2;color:#d0e8ff;text-align:center}
#map-title-sub{font-weight:500;font-size:12px;line-height:1.2;color:#c0d9f3;text-align:center}
#top-controls{display:flex;flex-wrap:wrap;align-items:center;justify-content:center;gap:8px}
.ctl-group{display:flex;align-items:center;gap:4px}
.ctl-label{font-size:11px;color:#aac;white-space:nowrap}
.var-btns{display:inline-flex}
.var-btn{padding:2px 10px;border:1px solid #5a6e85;background:#24384d;color:#cfe0f2;
  font-size:12px;cursor:pointer;line-height:1.4}
.var-btn:first-child{border-radius:3px 0 0 3px}
.var-btn:last-child{border-radius:0 3px 3px 0;border-left:none}
.var-btn:hover{background:#2f4862}
.var-btn.active{background:#d0e8ff;color:#1a2a3a;border-color:#d0e8ff;font-weight:600}
#clock-block{position:absolute;top:6px;right:12px;display:flex;flex-direction:column;align-items:flex-start;gap:2px;
  padding:6px 8px;border:1px solid #3f5165;border-radius:4px;background:rgba(18,34,52,0.72);
  width:fit-content;max-width:min(36vw, 330px)}
#clock-now{font-size:11px;color:#e8f3ff;font-weight:700;line-height:1.25;white-space:nowrap}
#clock-utc{font-size:11px;color:#e8f3ff;font-weight:600;line-height:1.25;
  font-variant-numeric:tabular-nums;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;white-space:nowrap}
#clock-pt{font-size:11px;color:#e8f3ff;font-weight:600;line-height:1.25;
  font-variant-numeric:tabular-nums;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  white-space:nowrap}
.clock-tz-line{display:flex;align-items:baseline;justify-content:flex-start;gap:0.3ch}
.clock-tz-label{display:inline-block;width:4ch;text-align:right}
#clock-note{font-size:10px;color:#b9d2ea;line-height:1.25;white-space:normal}
select{font-size:11px;padding:3px 5px;border-radius:3px;border:1px solid #446;
       background:#223;color:#eee;cursor:pointer}
select:focus{outline:none;border-color:#4af}
#main-area{display:flex;flex:1;overflow:hidden}
#map{flex:1;min-width:0}
#station-panel{width:560px;max-width:70vw;flex-shrink:0;display:none;flex-direction:column;
               overflow-y:auto;background:#f5f7fa;border-left:2px solid #ccd;
               padding:12px}
#station-panel.visible{display:flex}
#close-btn{align-self:flex-end;background:none;border:none;font-size:20px;
           cursor:pointer;color:#555;line-height:1;padding:0 4px}
#close-btn:hover{color:#000}
#station-info{font-size:13px;line-height:1.6;color:#222}
#station-info h2{font-size:16px;margin-bottom:6px;color:#1a2a3a}
#station-photo-wrap{margin:4px auto 8px;display:flex;flex-direction:column;align-items:flex-start;
                    width:fit-content;max-width:100%}
#station-photo{width:auto;max-width:100%;height:220px;object-fit:contain;border-radius:4px;
               border:1px solid #ccd;display:block}
#station-photo-credit{font-size:10px;color:#666;margin-top:2px}
#station-photo-no-img{font-size:12px;color:#888;font-style:italic;padding:8px 0}
#station-camera-link{margin-top:4px;font-size:12px;font-weight:600}
#station-camera-wrap{margin-top:10px;display:flex;flex-direction:column;align-items:flex-start;
                     max-width:100%}
#station-camera-title{font-size:12px;font-weight:650;color:#1a2a3a;margin-bottom:3px}
#station-camera-img{width:auto;max-width:100%;height:220px;object-fit:contain;border-radius:4px;
                    border:1px solid #ccd;display:block}
#network-legend .cam-note{display:flex;align-items:center;gap:6px;margin-top:5px;padding-top:4px;
                          border-top:1px solid #ddd;font-size:11px;color:#333}
#station-camera-link a{color:#0b6bcb;text-decoration:none}
#station-camera-link a:hover{text-decoration:underline}
#station-info .info-row{display:flex;gap:4px}
#station-info .info-key{color:#555;min-width:120px;font-weight:500}
#station-info .swe-line{margin:6px 0;padding:6px 8px;border-radius:4px;background:#e8f0fe}
#station-info .snwd-line{margin:6px 0;padding:6px 8px;border-radius:4px;background:#e8fef0}
#station-info .na-line{color:#888;font-style:italic;font-size:12px}
#imagery-section{margin:12px 0 4px;padding:8px;border:1px solid #d3dae4;
                 border-radius:4px;background:#fff}
#imagery-section.imagery-empty{display:none}
.imagery-head{display:flex;align-items:baseline;justify-content:space-between;
              gap:8px;flex-wrap:wrap;margin-bottom:6px}
.imagery-title{font-size:13px;font-weight:650;color:#1a2a3a}
.imagery-controls{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
.imagery-controls select{font-size:11px;background:#fff;color:#223;
                         border:1px solid #aab}
.imagery-extent-ctl{display:inline-flex;align-items:center;gap:5px;
  border:1px solid #aab;border-radius:3px;padding:1px 6px;background:#fff}
.imagery-extent-ctl input[type=range]{width:104px;height:14px;cursor:pointer;accent-color:#1a2a3a}
#imagery-extent-val{font-size:11px;color:#223;font-variant-numeric:tabular-nums;
  min-width:5ch;text-align:right}
.imagery-frame{position:relative;width:100%;background:#e9edf2;border-radius:3px;
               overflow:hidden;min-height:60px}
.imagery-frame img{display:block;width:100%;height:auto}
.imagery-frame.is-loading img{opacity:0.35}
/* Ring only, no cross hairs — the lines covered the ground they were
   pointing at, which is the part you actually want to look at. */
.imagery-marker{position:absolute;left:50%;top:50%;width:17px;height:17px;
  transform:translate(-50%,-50%);pointer-events:none;border-radius:50%;
  border:1.5px solid rgba(255,45,45,0.95);
  box-shadow:0 0 2px rgba(0,0,0,0.8), inset 0 0 2px rgba(0,0,0,0.5)}
.imagery-scalebar{position:absolute;left:8px;bottom:8px;height:5px;
  border:1.5px solid rgba(255,255,255,0.95);border-top:none;
  background:rgba(0,0,0,0.30);box-shadow:0 0 2px rgba(0,0,0,0.7)}
.imagery-scalebar span{position:absolute;left:0;bottom:6px;font-size:10px;
  font-weight:700;color:#fff;white-space:nowrap;text-shadow:0 0 3px rgba(0,0,0,0.95)}
.imagery-status{position:absolute;left:0;right:0;top:0;bottom:0;display:flex;
  align-items:center;justify-content:center;text-align:center;padding:10px;
  font-size:12px;color:#556;font-style:italic}
.imagery-caption{font-size:12px;color:#333;margin-top:5px;line-height:1.45}
.imagery-caption a{color:#0b6bcb}
.imagery-note{font-size:11px;color:#8a5a00;margin-top:3px;line-height:1.4}
.imagery-strip{display:flex;gap:5px;margin-top:6px;overflow-x:auto;padding-bottom:2px}
.imagery-thumb{flex:0 0 auto;width:84px;border:2px solid transparent;border-radius:3px;
  background:#eef1f5;padding:0;cursor:pointer;overflow:hidden;text-align:center}
.imagery-thumb img{display:block;width:100%;height:56px;object-fit:cover;background:#dde3ea}
.imagery-thumb.active{border-color:#1a2a3a}
.imagery-thumb .th-date{display:block;font-size:9.5px;line-height:1.25;color:#333;padding:1px 0 0}
.imagery-thumb .th-cloud{display:block;font-size:9px;line-height:1.25;color:#667;padding:0 0 2px}
.imagery-credit{font-size:10px;color:#777;margin-top:5px}
.imagery-credit a{color:#777}
#chart-controls{display:flex;gap:6px;margin:8px 0 4px;flex-wrap:wrap}
.chart-btn{padding:4px 10px;border:1px solid #889;border-radius:3px;background:#fff;
           font-size:12px;cursor:pointer;color:#444}
.chart-btn.active{background:#1a2a3a;color:#fff;border-color:#1a2a3a}
/* Variable with no record at this station: hatched and greyed. */
.chart-btn.unavail{color:#888;border-style:dashed;
  background-image:repeating-linear-gradient(45deg,rgba(0,0,0,0.22) 0 2px,transparent 2px 6px)}
.chart-btn.active.unavail{color:#ddd;background-color:#56616d;border-color:#56616d;
  background-image:repeating-linear-gradient(45deg,rgba(255,255,255,0.3) 0 2px,transparent 2px 6px)}
/* The other variable, when it has data and the selected one does not. */
.chart-btn.suggest{border-color:#0a84ff;color:#0a5cc2;font-weight:600;
  animation:chart-btn-pulse 1.4s ease-in-out infinite}
@keyframes chart-btn-pulse{
  0%,100%{box-shadow:0 0 0 0 rgba(10,132,255,0.65)}
  50%{box-shadow:0 0 0 6px rgba(10,132,255,0)}}
@media (prefers-reduced-motion: reduce){
  .chart-btn.suggest{animation:none;box-shadow:0 0 0 3px rgba(10,132,255,0.45)}}
#chart-loading{color:#666;font-style:italic;font-size:12px;margin:8px 0}
#chart-div{min-height:380px;position:relative}
#chart-frozen-tip{position:absolute;top:8px;right:8px;z-index:20;background:rgba(255,255,255,0.98);
  border:1px solid rgba(0,0,0,0.45);padding:6px 8px;font-size:12px;line-height:1.35;
  color:#111;border-radius:4px;max-width:260px;pointer-events:none;display:none}
.js-plotly-plot .cursor-crosshair{cursor:default !important}
.js-plotly-plot .hoverlayer line{stroke:#000;stroke-width:2px !important;opacity:1 !important}
#legend-stack{position:absolute;bottom:28px;left:8px;z-index:900;display:flex;
        flex-direction:column;gap:8px;align-items:flex-start}
#legend{background:rgba(255,255,255,0.92);border:1px solid #bbb;border-radius:4px;
  padding:8px 10px;font-size:11px;min-width:140px}
#legend h3{font-size:12px;margin-bottom:5px;color:#333}
.legend-row{display:flex;align-items:center;gap:6px;margin:2px 0}
.legend-dot{width:12px;height:12px;border-radius:50%;flex-shrink:0;border:1px solid rgba(0,0,0,0.2)}
#network-legend{background:rgba(255,255,255,0.92);border:1px solid #bbb;
    border-radius:4px;padding:8px 10px;font-size:11px;min-width:120px}
#network-legend h3{font-size:12px;margin-bottom:5px;color:#333}
.nlrow{display:flex;align-items:center;gap:6px;margin:2px 0;cursor:pointer;
  padding:1px 3px;border-radius:3px;user-select:none;transition:background 0.12s}
.nlrow:hover{background:rgba(0,0,0,0.07)}
.nlrow.net-off{opacity:0.38}
.nlrow .net-label{font-size:11px;color:#333;white-space:nowrap;flex:1}
.nlrow .net-count{font-size:10px;color:#888;margin-left:2px}
.nshape{width:14px;height:14px;flex-shrink:0;display:flex;align-items:center;justify-content:center}
#date-slider-wrap{display:flex;flex-direction:column;align-items:stretch;
                  width:min(860px, calc(100vw - 712px));margin:7px auto 0;gap:2px}
#date-slider-title{font-size:10px;font-weight:600;color:#cfe5fb;text-align:center;line-height:1.2;margin-bottom:2px}
#date-slider-row{display:flex;align-items:center;gap:8px;width:100%}
#date-slider-track{position:relative;flex:1 1 auto;min-width:0;height:24px;--thumb-w:9px;--thumb-half:4.5px}
#snap-current-day{height:24px;padding:0 9px;border:1px solid rgba(220,236,252,0.65);
                  border-radius:3px;background:rgba(17,28,40,0.35);color:#eef7ff;
                  font-size:11px;font-weight:700;letter-spacing:0.1px;cursor:pointer;
                  white-space:nowrap;flex:0 0 17ch;width:17ch;text-align:center;
                  display:flex;align-items:center;justify-content:center;
                  box-sizing:border-box;overflow:hidden}
#snap-current-day:disabled{opacity:0.45;cursor:default}
#share-view{height:22px;padding:0 9px;border:1px solid rgba(220,236,252,0.65);
            border-radius:3px;background:rgba(17,28,40,0.35);color:#eef7ff;
            font-size:11px;font-weight:700;cursor:pointer;white-space:nowrap;
            min-width:13ch}
#share-view:hover{background:rgba(17,28,40,0.6)}
#share-url{font-size:11px;padding:3px 5px;border-radius:3px;border:1px solid #446;
           background:#223;color:#eee;width:min(380px,60vw)}
#sel-wy{flex:0 0 auto;height:24px;background:rgba(17,28,40,0.35);color:#eef7ff;
        border:1px solid rgba(220,236,252,0.65);font-weight:700}
#sel-date{position:absolute;inset:0;width:100%;height:24px;appearance:none;-webkit-appearance:none;
          background:#5d6773;background-repeat:no-repeat;background-position:center;
          background-size:100% 6px;border-radius:0;outline:none;z-index:2;
          margin:0;padding:0;box-sizing:border-box;cursor:pointer}
#sel-date::-webkit-slider-runnable-track{height:6px;background:transparent;border-radius:0}
#sel-date::-webkit-slider-thumb{-webkit-appearance:none;width:9px;height:24px;
                                border-radius:1px;background:transparent;
                                border:2px solid rgba(246,251,255,0.98);
                                box-sizing:border-box;
                                margin-top:-9px;box-shadow:0 0 0 1px rgba(0,0,0,0.75)}
#sel-date::-moz-range-track{height:6px;background:transparent;border-radius:0}
#sel-date::-moz-range-thumb{width:9px;height:24px;border-radius:1px;
                            background:transparent;
                            border:2px solid rgba(246,251,255,0.98);
                            box-sizing:border-box;
                            box-shadow:0 0 0 1px rgba(0,0,0,0.75)}
#day-ticks{position:absolute;left:0;right:0;top:9px;height:6px;pointer-events:none;z-index:3}
.day-tick{position:absolute;width:1px;height:6px;background:rgba(236,244,252,0.9);
          transform:translateX(-0.5px)}
.day-tick.month-tick{height:10px;transform:translate(-0.5px,-2px);background:rgba(244,250,255,0.98)}
#date-tick-labels{width:100%;position:relative;height:16px;margin-top:5px;
                  font-size:11px;font-weight:700;color:#edf6ff;line-height:1;pointer-events:none}
.date-tick-label{position:absolute;transform:translateX(-50%);white-space:nowrap}
/* Below 1240 px the clock leaves the top-right corner for the flow, so the
   slider row (with its water-year menu) never runs under it. */
@media (max-width: 1240px){
  #clock-block{position:static;width:auto;max-width:none;margin:0 auto;align-items:center}
  #clock-note{text-align:center}
  #date-slider-wrap{width:min(860px, calc(100vw - 40px))}
}
/* The legends scroll when the map is short. Top room: the map has no zoom
   buttons (pinch, wheel, double-click and keys zoom), only a small margin. */
#legend-stack{max-height:calc(100% - 44px)}
#network-legend{overflow-y:auto;min-height:0;flex:0 1 auto}
#legend{flex-shrink:0}
/* Overlay toggles carry a long label (desktop) and a short one (phone sheet). */
.ov-short{display:none}
/* Phone / tablet sheet (see sheetUI in the script). Same query as sheetUI;
   html.m-on is set once the sheet is built, so nothing here touches desktop. */
@media (max-width: 1023px), (pointer: coarse) and (max-height: 520px) {
  html.m-on {
    --m-vis: 140px;
    --m-bg: #1a2a3a;          /* the app's own header colour */
    --m-bg2: #223348;         /* raised controls on the sheet */
    --m-line: #3f5165;
    --m-edge: #4b6078;
    --m-ink: #e8f3ff;
    --m-mute: #b3c7dc;        /* 8.3:1 on --m-bg */
    --m-accent: #d0e8ff;
    --m-ease: cubic-bezier(.2,.8,.2,1);
  }

  /* Full-bleed map: the top bar is emptied into the sheet. */
  html.m-on #topbar { display: none; }
  html.m-on #main-area { position: relative; }
  html.m-on #map { width: 100%; }
  html.m-on #legend-stack { display: none; }

  /* ── Sheet ───────────────────────────────────────────────────── */
  #m-sheet {
    position: absolute; left: 0; right: 0; bottom: 0; z-index: 1100;
    display: flex; flex-direction: column; overflow: hidden;
    background: var(--m-bg); color: var(--m-ink);
    border-radius: 16px 16px 0 0; box-shadow: 0 -4px 16px rgba(0,0,0,.25);
    transition: transform 220ms var(--m-ease); will-change: transform;
    font-size: 14px; line-height: 1.35;
  }
  #m-sheet.m-card { transition: height 220ms var(--m-ease); }
  #m-sheet.m-dragging { transition: none; }
  #m-top { flex: 0 0 auto; padding: 0 12px 6px; padding-left: max(12px, env(safe-area-inset-left)); padding-right: max(12px, env(safe-area-inset-right)); }
  #m-header { position: relative; display: flex; align-items: flex-start; min-height: 48px; }
  #m-hzone {
    flex: 1 1 auto; min-width: 0; display: flex; align-items: flex-start; gap: 4px;
    padding: 15px 0 2px; cursor: grab; touch-action: none; user-select: none; -webkit-user-select: none;
    border-radius: 8px; outline: none;
  }
  #m-hzone:focus-visible, #m-sheet button:focus-visible, #m-sheet select:focus-visible, #m-sheet input:focus-visible {
    outline: 2px solid #7cc0ff; outline-offset: 2px;
  }
  .m-grip {
    position: absolute; top: 8px; left: 50%; width: 36px; height: 4px; margin-left: -18px;
    border-radius: 2px; background: #6f849a;
  }
  #m-titles { flex: 1 1 auto; min-width: 0; }
  html.m-on #map-title-main {
    font-size: 17px; font-weight: 600; line-height: 1.25; text-align: left; color: var(--m-accent);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  #m-date-short { font-size: 13px; color: var(--m-mute); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .m-chev { flex: 0 0 auto; margin: 1px -2px 0 0; color: var(--m-mute); transition: transform 220ms var(--m-ease); }
  #m-hzone[data-dir="down"] .m-chev { transform: rotate(180deg); }

  /* Slider */
  html.m-on #date-slider-wrap { width: 100%; margin: 4px 0 0; gap: 0; }
  html.m-on #date-slider-title { display: none; }
  html.m-on #date-slider-row { gap: 0; }
  html.m-on #date-slider-track { height: 32px; --thumb-w: 16px; --thumb-half: 8px; }
  html.m-on #sel-date { height: 32px; border-radius: 4px; touch-action: pan-y; }
  html.m-on #sel-date::-webkit-slider-runnable-track { height: 32px; }
  html.m-on #sel-date::-webkit-slider-thumb { width: 16px; height: 32px; margin-top: 0; border-width: 3px; border-radius: 4px; }
  html.m-on #sel-date::-moz-range-thumb { width: 16px; height: 32px; border-width: 3px; }
  html.m-on #day-ticks { top: 13px; }
  html.m-on .day-tick:not(.month-tick) { display: none; }
  html.m-on .day-tick.month-tick { height: 32px; top: -13px; transform: translateX(-0.5px); background: rgba(255,255,255,.35); }
  html.m-on #date-tick-labels { height: 14px; margin-top: 3px; font-size: 12px; font-weight: 600; color: var(--m-mute); }
  html.m-on .date-tick-label:nth-child(even) { display: none; }
  html.m-on .date-tick-label:first-child { transform: none; }

  /* Compact legend */
  #m-legend { display: flex; align-items: center; gap: 6px; margin-top: 8px; }
  #m-legend[hidden] { display: none; }
  #m-legend .m-unit { font-size: 12px; font-weight: 700; color: var(--m-mute); }
  #m-legend .m-bar { flex: 1 1 auto; display: flex; height: 20px; border-radius: 4px; overflow: hidden; min-width: 0; }
  #m-legend .m-bar span { flex: 1 1 0; display: flex; align-items: center; justify-content: center; font-size: 12px; font-weight: 700; line-height: 1; white-space: nowrap; min-width: 0; }
  #m-legend > span:last-child { display: inline-flex; gap: 6px; }
  #m-legend .m-chip { display: inline-flex; align-items: center; gap: 3px; font-size: 12px; color: var(--m-mute); white-space: nowrap; }
  #m-legend .m-chip i { width: 10px; height: 10px; border-radius: 50%; display: inline-block; border: 1px solid rgba(255,255,255,.35); }

  /* Station open: the header names the station and gets a close button. */
  #m-st-title { display: flex; align-items: center; gap: 8px; min-width: 0; }
  #m-st-title[hidden] { display: none; }
  #m-sheet.m-station #map-title-main { display: none; }
  #m-st-dot { width: 12px; height: 12px; border-radius: 50%; flex: 0 0 auto; border: 1.5px solid #fff; }
  #m-st-name { flex: 1 1 auto; min-width: 0; font-size: 17px; font-weight: 600; line-height: 1.25; color: #fff; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  #m-st-close { flex: 0 0 44px; width: 44px; height: 44px; margin: 6px 0 0 8px; border: 0; border-radius: 22px; background: rgba(255,255,255,.08); color: var(--m-ink); display: grid; place-items: center; cursor: pointer; }
  #m-st-close[hidden] { display: none; }

  /* Body */
  #m-body {
    flex: 1 1 auto; min-height: 0; overflow-y: auto; overscroll-behavior: contain;
    -webkit-overflow-scrolling: touch; border-top: 1px solid var(--m-line);
    padding: 0 12px 16px; padding-left: max(12px, env(safe-area-inset-left)); padding-right: max(12px, env(safe-area-inset-right));
  }
  #m-sheet[data-state="peek"] #m-body { visibility: hidden; }
  .m-sec { padding: 16px 0 8px; border-bottom: 1px solid rgba(63,81,101,.6); }
  .m-sec:last-child { border-bottom: 0; }
  #m-date-sec { padding-top: 12px; }
  .m-sec-h { font-size: 14px; font-weight: 700; color: var(--m-accent); margin: 0 0 8px; }
  .m-sec-h small { font-weight: 500; color: var(--m-mute); font-size: 12px; margin-left: 8px; }
  .m-row { display: flex; gap: 8px; }
  html.m-on #map-title-sub { font-size: 13px; color: var(--m-mute); text-align: left; margin-bottom: 8px; }
  html.m-on select, html.m-on #share-url, html.m-on #m-sheet input[type=text] { font-size: 16px; }
  html.m-on #m-sheet select {
    height: 44px; padding: 0 8px; border-radius: 8px; background: var(--m-bg2); color: #eef7ff;
    border: 1px solid var(--m-edge); font-weight: 600;
  }
  html.m-on #sel-wy { flex: 1 1 0; min-width: 0; }
  html.m-on #snap-current-day {
    flex: 1 1 0; width: auto; height: 44px; font-size: 14px; border-radius: 8px; background: #2a5a8a; border-color: #4a8acb;
  }
  html.m-on #snap-current-day:disabled { background: transparent; border-color: var(--m-edge); opacity: .7; }
  html.m-on #top-controls { display: grid; grid-template-columns: 1fr; gap: 8px; justify-content: stretch; }
  html.m-on .ctl-group { display: grid; grid-template-columns: 84px 1fr; align-items: center; gap: 8px; }
  html.m-on .ctl-label { font-size: 13px; color: var(--m-mute); }
  html.m-on .ctl-group:last-child { grid-template-columns: 1fr; }
  html.m-on .var-btns { display: grid; grid-template-columns: 1fr 1fr; }
  html.m-on .var-btn { height: 44px; font-size: 14px; padding: 0 8px; }
  html.m-on .var-btn:first-child { border-radius: 8px 0 0 8px; }
  html.m-on .var-btn:last-child { border-radius: 0 8px 8px 0; }
  html.m-on #share-view { height: 44px; width: 100%; font-size: 14px; border-radius: 8px; border-color: var(--m-edge); background: var(--m-bg2); }
  html.m-on #share-url { width: 100%; height: 44px; }

  html.m-on #network-legend { background: none; border: 0; padding: 0; min-width: 0; font-size: 13px; overflow: visible; }
  html.m-on #network-legend > h3 { display: none; }
  html.m-on #network-legend-rows { display: grid; grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); gap: 8px; }
  html.m-on .nlrow { margin: 0; min-height: 44px; padding: 4px 8px; border: 1px solid var(--m-edge); border-radius: 8px; background: var(--m-bg2); }
  html.m-on .nlrow.net-off { opacity: .5; background: transparent; }
  html.m-on .nlrow .net-label { color: var(--m-ink); font-size: 13px; white-space: normal; line-height: 1.2; }
  html.m-on .nlrow .net-count { color: var(--m-mute); font-size: 12px; }
  html.m-on #network-legend .cam-note { color: var(--m-ink); font-size: 12px; border-top-color: var(--m-line); }

  #m-overlays .leaflet-control-layers { background: none; border: 0; box-shadow: none; padding: 0; margin: 0; color: var(--m-ink); font-size: 14px; }
  #m-overlays .leaflet-control-layers-expanded { padding: 0; }
  #m-overlays .leaflet-control-layers-separator, #m-overlays .leaflet-control-layers-base { display: none; }
  #m-overlays .leaflet-control-layers-overlays label { display: block; margin: 0 0 8px; }
  #m-overlays .leaflet-control-layers-overlays label > span, #m-overlays .leaflet-control-layers-overlays label > div {
    display: flex; align-items: center; gap: 12px; min-height: 52px; padding: 8px 12px;
    border: 1px solid var(--m-edge); border-radius: 8px; background: var(--m-bg2); line-height: 1.3;
  }
  #m-overlays .ov-long { display: none; }
  #m-overlays .ov-short { display: inline; }
  #m-overlays .ov-short small { display: block; font-size: 12px; color: var(--m-mute); }
  #m-overlays input[type=checkbox] { width: 22px; height: 22px; flex: 0 0 auto; margin: 0; accent-color: #4a9ae8; }

  html.m-on #legend { background: none; border: 0; padding: 0; min-width: 0; font-size: 13px; color: var(--m-ink); }
  html.m-on #legend > h3 { display: none; }
  html.m-on #legend .legend-row { margin: 4px 0; }
  html.m-on #clock-block { position: static; max-width: none; width: 100%; margin: 0; align-items: stretch; border: 0; background: none; padding: 0; gap: 4px; }
  html.m-on #clock-now, html.m-on #clock-utc, html.m-on #clock-pt { font-size: 12px; white-space: normal; }
  html.m-on #clock-note { font-size: 12px; text-align: left; color: var(--m-mute); }

  /* ── Station mode: header + slider stay dark, details below are light ── */
  #m-sheet.m-station #m-controls { display: none; }
  #m-sheet.m-station #m-body { visibility: visible; background: #f5f7fa; color: #222; border-top: 0; padding-left: 0; padding-right: 0; }
  html.m-on #station-panel { width: 100%; max-width: none; border-left: 0; padding: 12px 12px 16px; overflow: visible; background: transparent; }
  html.m-on #close-btn { display: none; }                 /* the station bar has the close button */
  /* Flatten #station-info so values and chart can come before the metadata. */
  html.m-on #station-info { display: contents; font-size: 14px; line-height: 1.5; }
  html.m-on #station-panel > *, html.m-on #station-info > * { order: 20; }
  html.m-on #station-info > h2 { display: none; }        /* name is in the station bar */
  html.m-on #station-info > .swe-line { order: 1; margin-top: 0; }
  html.m-on #station-info > .snwd-line { order: 2; }
  html.m-on #chart-controls { order: 3; }
  html.m-on #chart-loading { order: 4; }
  html.m-on #chart-div { order: 5; }
  html.m-on #chart-shading-legend { order: 6; margin-bottom: 12px !important; }
  html.m-on #station-photo-wrap { order: 10; }
  html.m-on #imagery-section { order: 30; }
  html.m-on #station-info .info-key { min-width: 112px; flex: 0 0 112px; }
  html.m-on #station-info .info-row { font-size: 13px; }
  html.m-on #station-info .info-row span { overflow-wrap: anywhere; }
  html.m-on #station-info [style*="font-size:11px"], html.m-on #station-photo-credit, html.m-on #chart-shading-legend { font-size: 12px !important; }
  html.m-on #station-info a { padding: 4px 0; }
  html.m-on #station-photo, html.m-on #station-camera-img { height: 180px; }
  html.m-on #chart-controls { gap: 8px; margin: 8px 0; }
  html.m-on .chart-btn { min-height: 44px; padding: 0 16px; font-size: 14px; border-radius: 8px; flex: 1 1 0; }
  html.m-on #chart-div { min-height: 260px; width: 100%; touch-action: pan-y; }
  html.m-on #chart-div .nsewdrag, html.m-on #chart-div .draglayer rect { touch-action: pan-y; }
  /* The pinned readout is dismissed by tapping it (its click bubbles to the app's unfreeze handler). */
  html.m-on #chart-frozen-tip { max-width: min(260px, calc(100% - 16px)); font-size: 13px; pointer-events: auto; cursor: pointer; padding-right: 26px; }
  html.m-on #chart-frozen-tip::after { content: "×"; position: absolute; top: 2px; right: 8px; font-size: 18px; color: #555; }
  html.m-on .imagery-controls select { height: 44px; font-size: 16px; }
  html.m-on .imagery-extent-ctl { min-height: 44px; }
  html.m-on .imagery-extent-ctl input[type=range] { height: 32px; width: 140px; }
  html.m-on .imagery-thumb { width: 96px; }
  html.m-on .imagery-thumb .th-date, html.m-on .imagery-thumb .th-cloud, html.m-on .imagery-credit,
  html.m-on .imagery-scalebar span, html.m-on #imagery-extent-val, html.m-on .imagery-note { font-size: 12px; }

  /* ── Floating map controls ───────────────────────────────────── */
  html.m-on .leaflet-top .leaflet-control { margin-top: max(12px, env(safe-area-inset-top)); }
  html.m-on .leaflet-left .leaflet-control { margin-left: max(12px, env(safe-area-inset-left)); }
  html.m-on .leaflet-right .leaflet-control { margin-right: max(12px, env(safe-area-inset-right)); }
  html.m-on .leaflet-bottom { bottom: calc(var(--m-vis) + 12px); transition: bottom 220ms var(--m-ease); }
  html.m-on .leaflet-bottom.leaflet-right { display: flex; flex-direction: column-reverse; align-items: flex-end; padding-right: max(6px, env(safe-area-inset-right)); }
  html.m-on .leaflet-control-attribution { display: none; margin: 0 !important; }
  html.m-on .leaflet-control-attribution.m-open {
    display: block; max-width: calc(100vw - 24px); font-size: 12px; line-height: 1.35; padding: 6px 8px;
    border-radius: 8px; background: rgba(255,255,255,.96); margin-bottom: 4px !important;
  }
  #m-attr-btn {
    pointer-events: auto; width: 44px; height: 44px; padding: 0; border: 0; background: transparent;
    display: grid; place-items: center; cursor: pointer;
  }
  #m-attr-btn span {
    width: 30px; height: 30px; border-radius: 50%; display: grid; place-items: center;
    background: rgba(255,255,255,.94); color: #1a2a3a; border: 1px solid rgba(0,0,0,.2);
    font: italic 700 16px/1 Georgia, serif; box-shadow: 0 1px 4px rgba(0,0,0,.25);
  }
}

/* Tablet portrait: a floating card, max 600px, centred. */
@media (min-width: 721px) and (max-width: 1023px) {
  html.m-on #m-sheet { left: 12px; right: 12px; bottom: 12px; max-width: 600px; margin: 0 auto; border-radius: 16px; }
}
@media (min-width: 721px) and (max-width: 1023px) and (pointer: coarse) and (max-height: 520px) and (orientation: landscape) {
  html.m-on #m-sheet { margin: 0; }
}

/* Landscape phones: docked on the left, full height; controls move right. */
@media (pointer: coarse) and (max-height: 520px) and (orientation: landscape) {
  html.m-on #m-sheet { left: 12px; right: auto; top: auto; bottom: 12px; width: min(380px, 50%); max-width: none; border-radius: 16px; box-shadow: 0 4px 16px rgba(0,0,0,.25); }
  html.m-on .m-grip { display: none; }
  html.m-on #m-hzone { padding-top: 10px; }
  html.m-on .leaflet-bottom { bottom: 12px; }
}

@media (prefers-reduced-motion: reduce) {
  #m-sheet, .m-chev, html.m-on .leaflet-bottom { transition: none !important; }
}

/* Very narrow phones: grey chips only in the full legend. */
@media (max-width: 359px) {
  #m-legend .m-chip { display: none; }
}
</style>
</head>
<body>
<div id="app">
  <div id="topbar">
    <div id="map-title-block">
      <div id="map-title-main">WY SWE % of Period of Record</div>
      <div id="map-title-sub">Loading date…</div>
      <div id="date-slider-wrap">
        <div id="date-slider-title">Select a date with the slider</div>
        <div id="date-slider-row">
          <div id="date-slider-track">
            <div id="day-ticks"></div>
            <input id="sel-date" type="range" min="1" max="366" step="1" value="1" list="date-ticks">
          </div>
          <select id="sel-wy" title="Water year shown on the slider"></select>
          <button id="snap-current-day" type="button" title="Jump to current day">Current day</button>
        </div>
        <datalist id="date-ticks"></datalist>
        <div id="date-tick-labels"></div>
      </div>
    </div>
      <div id="clock-block">
        <div id="clock-now">It is currently...</div>
        <div id="clock-utc" class="clock-tz-line"><span class="clock-tz-label">UTC:</span><span>--:--:--</span></div>
        <div id="clock-pt" class="clock-tz-line"><span class="clock-tz-label">PT:</span><span>Loading Pacific time...</span></div>
        <div id="clock-note">Values reflect the first measurement of the day. Values are often adjusted and revised for quality within a week or two.</div>
      </div>
    <div id="top-controls">
      <div class="ctl-group">
        <span class="ctl-label">Basemap:</span>
        <select id="sel-basemap">
          <option value="esri_light">Esri Light Gray</option>
          <option value="esri_sat">Esri WorldImagery</option>
          <option value="esri_topo">Esri Topo</option>
        </select>
      </div>
      <div class="ctl-group">
        <span class="ctl-label">Variable:</span>
        <div class="var-btns" role="group" aria-label="Map variable">
          <button type="button" class="var-btn active" data-var="WTEQ" aria-pressed="true">SWE</button>
          <button type="button" class="var-btn" data-var="SNWD" aria-pressed="false">Snow Depth</button>
        </div>
      </div>
      <div class="ctl-group">
        <span class="ctl-label">Reference:</span>
        <select id="sel-ref">
          <option value="por">Period of Record</option>
          <option value="n9120">1991-2020 Normal</option>
          <option value="n8110">1981-2010 Normal</option>
          <option value="n7100">1971-2000 Normal</option>
        </select>
      </div>
      <div class="ctl-group">
        <button id="share-view" type="button" title="Copy a link that reopens the map with this view">Share this view</button>
        <input id="share-url" type="text" readonly hidden aria-label="Link to this view">
      </div>
    </div>
  </div>
  <div id="main-area">
    <div id="map">
      <div id="legend-stack">
        <div id="network-legend">
          <h3>Network</h3>
          <div id="network-legend-rows"></div>
          <div class="cam-note" id="cam-legend-note" style="display:none"></div>
        </div>
      <div id="legend">
        <h3>% of Normal</h3>
        <div class="legend-row"><div class="legend-dot" style="background:#8B0000"></div>&lt;50% (Extreme low)</div>
        <div class="legend-row"><div class="legend-dot" style="background:#FF6600"></div>50–70% (Much below)</div>
        <div class="legend-row"><div class="legend-dot" style="background:#CCAA00"></div>70–90% (Below normal)</div>
        <div class="legend-row"><div class="legend-dot" style="background:#009900"></div>90–110% (Near normal)</div>
        <div class="legend-row"><div class="legend-dot" style="background:#00AAFF"></div>110–130% (Above normal)</div>
        <div class="legend-row"><div class="legend-dot" style="background:#0000CC"></div>130–150% (Much above)</div>
        <div class="legend-row"><div class="legend-dot" style="background:#9900CC"></div>&gt;150% (Extreme high)</div>
        <div class="legend-row"><div class="legend-dot" style="background:#555555"></div>Normal is 0 cm</div>
        <div class="legend-row"><div class="legend-dot" style="background:#888888"></div>Insufficient data</div>
      </div>
      </div>
    </div>
    <div id="station-panel">
      <button id="close-btn" title="Close">&#x2715;</button>
      <div id="station-info"></div>
      <div id="chart-controls" style="display:none">
        <button class="chart-btn active" id="chart-btn-wteq">SWE</button>
        <button class="chart-btn" id="chart-btn-snwd">Snow Depth</button>
      </div>
      <div id="chart-loading"></div>
      <div id="chart-div"></div>
      <div id="chart-shading-legend" style="display:block;margin:4px 0 0;font-size:11px;color:#444;line-height:1.6">
        <b>Shading (Period of Record):</b><br>
        Decile bands from min-10th, 10th-20th, ..., 90th-max (red = low, blue = high)
      </div>
      <div id="imagery-section" class="imagery-empty"></div>
    </div>
  </div>
</div>

<!-- ═══════════════════ DATA ═══════════════════ -->
<script>
const MAP_META = __MAP_META__;
const SD = __STATION_DATA__;
const PD = __PERIODIC_DATA__;  // periodic / non-daily point observations
</script>

<!-- ═══════════════════ APP LOGIC ═══════════════════ -->
<script>
"use strict";

// "Share this view" links point at the map's page on egagli.github.io, which
// iframes this app and forwards its own query string and hash to it.
const SHARE_BASE = "https://egagli.github.io/maps/global-snow-networks.html";
const SHARE_ORIGIN = "https://egagli.github.io";

// ─── State ────────────────────────────────────────────────────────────────────
const st = {
  variable: "WTEQ",
  ref: "por",
  wy: MAP_META.current_wy,
  dowy: MAP_META.today_dowy,
  basemap: "esri_light",
  selectedCode: null,
  chartVar: "WTEQ",
  visibleNetworks: new Set(MAP_META.available_networks),
  // Stations without daily data since MAP_META.recent_cutoff are drawn only
  // when the "historical" overlay is on.
  showHistorical: false,
};

const sliderColorCache = {};
let sliderDragFrame = null;

// The view is mirrored into the page URL ("Shareable view" below). While a
// shared link is being applied, nothing is written back or tracked.
let urlRestoring = false;
let urlUpdateTimer = null;

// Water years: st.wy is the northern water year on the slider.  The current
// one is embedded; past ones (MAP_META.past_wys) load from charts/wy_<WY>.json
// when chosen.  The slider always spans the whole water year; days after
// today cannot be selected.
const loadedWys = new Set([MAP_META.current_wy]);
function wyLength(wy) {
  return Math.round((new Date(wy, 9, 1) - new Date(wy - 1, 9, 1)) / 864e5);
}
function maxSelectableDowy(wy) {
  return wy === MAP_META.current_wy ? MAP_META.today_dowy : wyLength(wy);
}
function isCurrentDay() {
  return st.wy === MAP_META.current_wy && st.dowy === MAP_META.today_dowy;
}
function isShown(s) {
  return st.visibleNetworks.has(s.net) && (s.rec || st.showHistorical);
}

// ─── Helpers ──────────────────────────────────────────────────────────────────
const MONTHS = ["January","February","March","April","May","June",
                "July","August","September","October","November","December"];

const STATE_NAMES = {
  AL:"Alabama",AK:"Alaska",AZ:"Arizona",AR:"Arkansas",CA:"California",
  CO:"Colorado",CT:"Connecticut",DE:"Delaware",FL:"Florida",GA:"Georgia",
  HI:"Hawaii",ID:"Idaho",IL:"Illinois",IN:"Indiana",IA:"Iowa",KS:"Kansas",
  KY:"Kentucky",LA:"Louisiana",ME:"Maine",MD:"Maryland",MA:"Massachusetts",
  MI:"Michigan",MN:"Minnesota",MS:"Mississippi",MO:"Missouri",MT:"Montana",
  NE:"Nebraska",NV:"Nevada",NH:"New Hampshire",NJ:"New Jersey",
  NM:"New Mexico",NY:"New York",NC:"North Carolina",ND:"North Dakota",
  OH:"Ohio",OK:"Oklahoma",OR:"Oregon",PA:"Pennsylvania",RI:"Rhode Island",
  SC:"South Carolina",SD:"South Dakota",TN:"Tennessee",TX:"Texas",
  UT:"Utah",VT:"Vermont",VA:"Virginia",WA:"Washington",WV:"West Virginia",
  WI:"Wisconsin",WY:"Wyoming",
  // Canadian provinces and territories — BC and AB arrive via AWDB and
  // DataBC; YT via the Yukon AquaCache client. AWDB codes its Yukon
  // partner snow courses "YK" — kept verbatim per DESIGN.md §5.
  AB:"Alberta", BC:"British Columbia", NT:"Northwest Territories",
  NU:"Nunavut", YT:"Yukon", YK:"Yukon", QC:"Québec",
  CH:"Switzerland", AR:"Argentina", CL:"Chile", FI:"Finland", AQ:"Antarctica",
};

const NET_LABELS = {
  SNTL:"SNOTEL", SNTLT:"SNOTEL Lite", MSNT:"Manual SNOTEL",
  MPRC:"Manual", SNOW:"Manual",
  SCAN:"SCAN", COOP:"COOP",
  CCSS:"CCSS", BCSS:"BC Snow Survey",
  NVE:"NVE (Norway)",
  YSS:"Yukon Snow Survey", YKEC:"ECCC Yukon",
  HQ:"Hydro-Québec (CC BY-NC)",
  ARB:"Alberta River Basins",
  IMIS:"SLF IMIS", BEOB:"SLF study plot", GCOS:"SLF GCOS SWE",
  RHN:"SNIH Red Hidrológica Nacional", RMET:"SNIH Red Meteorológica",
  CEAZA:"CEAZA-Met",
  FMI_AWS:"FMI automatic weather station", FMI_CLIM:"FMI climate station",
  FMI_WS:"FMI weather station", FMI_PRCP:"FMI precipitation station",
  FMI_AIRP:"FMI airport weather station",
  USGS:"USGS (United States)",
};

// The network legend shows one row per group: toggling it toggles every
// member network, and members share the group's marker shape. Tooltips and
// the station panel keep the member network's own label.
const NET_GROUPS = {
  FMI: ["FMI_AWS", "FMI_CLIM", "FMI_WS", "FMI_PRCP", "FMI_AIRP"],
  SNIH: ["RHN", "RMET"],
};
const NET_GROUP_LABELS = {FMI: "FMI (Finland)", SNIH: "SNIH (Argentina)"};
const NET_GROUP_OF = {};
for (const [g, members] of Object.entries(NET_GROUPS)) {
  for (const n of members) NET_GROUP_OF[n] = g;
}

// SVG shape markup for each network code (12×12 viewBox)
const NET_SHAPES = {
  SNTL:'<circle cx="6" cy="6" r="5" fill="#666" stroke="#fff" stroke-width="0.5"/>',
  SNTLT:'<polygon points="6,1 11,11 1,11" fill="#666" stroke="#fff" stroke-width="0.5"/>',
  MSNT:'<polygon points="6,0.8 11.2,4.6 9.2,10.7 2.8,10.7 0.8,4.6" fill="#666" stroke="#fff" stroke-width="0.5"/>',
  SCAN:'<polygon points="6,0.8 10.5,3.4 10.5,8.6 6,11.2 1.5,8.6 1.5,3.4" fill="#666" stroke="#fff" stroke-width="0.5"/>',
  MPRC:'<rect x="1" y="1" width="10" height="10" fill="#666" stroke="#fff" stroke-width="0.5"/>',
  SNOW:'<polygon points="6,0.5 11.5,6 6,11.5 0.5,6" fill="#666" stroke="#fff" stroke-width="0.5"/>',
  COOP:'<rect x="4.2" y="1" width="3.6" height="10" fill="#666" stroke="#fff" stroke-width="0.5"/><rect x="1" y="4.2" width="10" height="3.6" fill="#666" stroke="#fff" stroke-width="0.5"/>',
  CCSS:'<polygon points="1,1 11,1 6,11" fill="#666" stroke="#fff" stroke-width="0.5"/>',
  BCSS:'<polygon points="6,0.5 10.9,3.6 10.9,8.4 6,11.5 1.1,8.4 1.1,3.6" fill="#666" stroke="#fff" stroke-width="0.5"/>',
  NVE:'<polygon points="6,1 11,6 6,11 1,6" fill="#666" stroke="#fff" stroke-width="0.5"/>',
  YSS:'<polygon points="6,1 9.54,2.46 11,6 9.54,9.54 6,11 2.46,9.54 1,6 2.46,2.46" fill="#666" stroke="#fff" stroke-width="0.5"/>',
  YKEC:'<polygon points="11,6 3.5,10.33 3.5,1.67" fill="#666" stroke="#fff" stroke-width="0.5"/>',
  ARB:'<polygon points="6.00,1.00 9.21,2.17 10.92,5.13 10.33,8.50 7.71,10.70 4.29,10.70 1.67,8.50 1.08,5.13 2.79,2.17" fill="#666" stroke="#fff" stroke-width="0.5"/>',
  IMIS:'<polygon points="11.00,6.00 8.50,10.33 3.50,10.33 1.00,6.00 3.50,1.67 8.50,1.67" fill="#666" stroke="#fff" stroke-width="0.5"/>',
  BEOB:'<polygon points="6.00,1.00 8.94,1.95 10.76,4.45 10.76,7.55 8.94,10.05 6.00,11.00 3.06,10.05 1.24,7.55 1.24,4.45 3.06,1.95" fill="#666" stroke="#fff" stroke-width="0.5"/>',
  SNIH:'<polygon points="6.00,11.00 1.24,7.55 3.06,1.95 8.94,1.95 10.76,7.55" fill="#666" stroke="#fff" stroke-width="0.5"/>',
  CEAZA:'<polygon points="1.00,6.00 8.50,1.67 8.50,10.33" fill="#666" stroke="#fff" stroke-width="0.5"/>',
  HQ:'<polygon points="6.00,1.00 9.91,2.88 10.87,7.11 8.17,10.50 3.83,10.50 1.13,7.11 2.09,2.88" fill="#666" stroke="#fff" stroke-width="0.5"/>',
  USGS:'<polygon points="6.00,0.50 7.45,4.00 11.23,4.30 8.35,6.76 9.23,10.45 6.00,8.47 2.77,10.45 3.65,6.76 0.77,4.30 4.55,4.00" fill="#666" stroke="#fff" stroke-width="0.5"/>',
  FMI:'<polygon points="6.00,1.00 8.70,1.79 10.55,3.92 10.95,6.71 9.78,9.27 7.41,10.80 4.59,10.80 2.22,9.27 1.05,6.71 1.45,3.92 3.30,1.79" fill="#666" stroke="#fff" stroke-width="0.5"/>',
};

function pctColor(pct) {
  if (pct === null || pct === undefined) return "#888888";
  if (pct <  50) return "#8B0000";
  if (pct <  70) return "#FF6600";
  if (pct <  90) return "#CCAA00";
  if (pct <= 110) return "#009900";
  if (pct <= 130) return "#00AAFF";
  if (pct <= 150) return "#0000CC";
  return "#9900CC";
}

// ─── Water years, by hemisphere ───────────────────────────────────────────────
// Mirrors easysnowdata.processing.wateryear: a northern water year starts
// 1 October and is named for the year it ends; a southern one starts 1 April
// and is named for the year it starts.  st.wy / st.dowy hold the *selected
// calendar date* in northern coordinates (the date control runs from the
// northern 1 October to today); each station converts that date to its own
// hemisphere (stationWyDowy) before reading its DOWY-indexed arrays.
const WY_START_MONTH = {N: 10, S: 4};

function dowyToDate(dowy, wy, hem = "N") {
  const startYear = hem === "S" ? wy : wy - 1;
  const start = new Date(startYear, WY_START_MONTH[hem] - 1, 1);
  start.setDate(start.getDate() + dowy - 1);
  return start;
}

function stationHem(code) {
  const s = SD[code];
  return s && s.hem === "S" ? "S" : "N";
}

// (wy, dowy) of the calendar date given in northern coordinates, in the
// station's own hemisphere.
function stationWyDowy(code, dowy, wy) {
  const hem = stationHem(code);
  if (hem === "N") return {wy, dowy, hem};
  return Object.assign(dateToDowyWy(dowyToDate(dowy, wy, "N"), "S"), {hem});
}

function wyRangeLabel(wy, hem) {
  const a = dowyToDate(1, wy, hem);
  const b = dowyToDate(1, wy + 1, hem);
  b.setDate(b.getDate() - 1);
  const m = d => `${MONTHS[d.getMonth()].slice(0, 3)} ${d.getFullYear()}`;
  return `${m(a)}–${m(b)}`;
}

function formatDate(d) {
  return `${d.getFullYear()} ${MONTHS[d.getMonth()]} ${d.getDate()}`;
}

function ordinalDay(n) {
  const mod100 = n % 100;
  if (mod100 >= 11 && mod100 <= 13) return `${n}th`;
  const mod10 = n % 10;
  if (mod10 === 1) return `${n}st`;
  if (mod10 === 2) return `${n}nd`;
  if (mod10 === 3) return `${n}rd`;
  return `${n}th`;
}

function updateClockPanel() {
  const nowUtc = new Date();
  const utcYear = nowUtc.getUTCFullYear();
  const utcMonth = MONTHS[nowUtc.getUTCMonth()];
  const utcDay = nowUtc.getUTCDate();
  const utcDate = new Date(Date.UTC(utcYear, nowUtc.getUTCMonth(), utcDay));
  const utcDowy = `${dateToDowyWy(utcDate).dowy} N, ${dateToDowyWy(utcDate, "S").dowy} S`;
  const utcTime = nowUtc.toLocaleTimeString("en-US", {
    hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false, timeZone: "UTC",
  });

  const nowPt = new Date(nowUtc.toLocaleString("en-US", {timeZone: "America/Los_Angeles"}));
  const ptYear = nowPt.getFullYear();
  const ptMonth = MONTHS[nowPt.getMonth()];
  const ptDay = nowPt.getDate();
  const ptDate = new Date(ptYear, nowPt.getMonth(), ptDay);
  const ptDow = `${dateToDowyWy(ptDate).dowy} N, ${dateToDowyWy(ptDate, "S").dowy} S`;
  const ptTime = nowPt.toLocaleTimeString("en-US", {hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: true});
  const utcDay2 = String(utcDay).padStart(2, "0");
  const ptDay2 = String(ptDay).padStart(2, "0");

  const nowEl = document.getElementById("clock-now");
  const utcEl = document.getElementById("clock-utc");
  const ptEl = document.getElementById("clock-pt");
  if (nowEl) {
    nowEl.textContent = "It is currently...";
  }
  if (utcEl) {
    utcEl.innerHTML = `<span class="clock-tz-label">UTC:</span><span>${utcYear} ${utcMonth} ${utcDay2} (DOWY ${utcDowy}) ${utcTime}</span>`;
  }
  if (ptEl) {
    ptEl.innerHTML = `<span class="clock-tz-label">PT:</span><span>${ptYear} ${ptMonth} ${ptDay2} (DOWY ${ptDow}) ${ptTime}</span>`;
  }
}

function dateToDowyWy(dateObj, hem = "N") {
  const startMonth = WY_START_MONTH[hem];
  const m = dateObj.getMonth() + 1;
  const y = dateObj.getFullYear();
  const startYear = m < startMonth ? y - 1 : y;
  const wy = hem === "S" ? startYear : startYear + 1;
  const day = new Date(y, dateObj.getMonth(), dateObj.getDate());
  const wyStart = new Date(startYear, startMonth - 1, 1);
  const dowy = Math.round((day - wyStart) / 864e5) + 1;
  return {wy, dowy};
}

// ─── Get pct-normal for arbitrary station + dowy + wy ─────────────────────────
// dowy / wy: the selected calendar date in northern coordinates.  Returned
// curDowy / curWy / hem are in the station's own water year.
function getStationPct(code, dowy, wy, variable, ref) {
  const s = SD[code];
  if (!s) return {pct: null, n: 0, cur: null, curDowy: null, curWy: null, hem: "N", med_mm: 0};
  const loc = stationWyDowy(code, dowy, wy);
  dowy = loc.dowy;
  wy = loc.wy;

  const vk = variable.toLowerCase();
  const dowyIdx = dowy - 1;

  // n_years at this DOWY
  const nKey = `pn_${ref}_${vk}`;
  const n = s[nKey] ? (s[nKey][dowyIdx] || 0) : 0;

  // Get current value for the selected WY + DOWY.
  // Fall back up to 3 days earlier to handle stations whose data arrives late
  // (e.g. Alaska stations are typically 1 day behind UTC at the update time).
  const wyStr = String(wy);
  let cur = null;
  let curDowy = null;  // actual DOWY the value came from
  if (s.wy && s.wy[wyStr]) {
    const wyEntry = s.wy[wyStr][vk];
    if (wyEntry) {
      for (let lag = 0; lag <= 3; lag++) {
        const di = wyEntry.d.indexOf(dowy - lag);
        if (di >= 0) { cur = wyEntry.v[di]; curDowy = dowy - lag; break; }
      }
    }
  }

  // Historical median (stored in mm)
  const mKey = `pm_${ref}_${vk}`;
  const med_mm = s[mKey] ? (s[mKey][dowyIdx] || 0) : 0;

  let pct = null;
  if (n >= MAP_META.min_years && cur !== null && med_mm > 0) {
    pct = Math.round((cur * 10 / med_mm) * 1000) / 10;  // one decimal place
  }
  return {pct, n, cur, curDowy, curWy: wy, hem: loc.hem, med_mm};
}

function formatObsSummary(code, variable) {
  const obs = getStationPct(code, st.dowy, st.wy, variable, st.ref);
  const varLabel = variable === "WTEQ" ? "SWE" : "Snow Depth";
  if (obs.cur === null) {
    return `${varLabel}: No recent data`;
  }
  const valStr = `${(obs.cur).toFixed(1)} cm`;
  if (obs.n < MAP_META.min_years) {
    return `${varLabel}: ${valStr}, insufficient history (${obs.n} years)`;
  }
  if (obs.med_mm <= 0) {
    return `${varLabel}: ${valStr}, normal is 0 cm`;
  }
  if (obs.med_mm <= 0 || obs.pct === null) {
    return `${varLabel}: ${valStr}, no normal available`;
  }
  return `${varLabel}: ${valStr}, ${obs.pct}% of normal`;
}

function markerColorForObs(obs) {
  if (obs.cur === null || obs.n < MAP_META.min_years) return "#888888";
  if (obs.med_mm <= 0) return "#555555";
  if (obs.pct === null) return "#888888";
  return pctColor(obs.pct);
}

function computeSliderAverages(variable, ref) {
  const maxDowy = maxSelectableDowy(st.wy);
  const key = `${variable}_${ref}_${st.wy}_${maxDowy}`;
  if (sliderColorCache[key]) return sliderColorCache[key];

  const avgPct = [];
  const validCount = [];
  const codes = Object.keys(SD);
  for (let dowy = 1; dowy <= maxDowy; dowy++) {
    let sum = 0;
    let n = 0;
    for (const code of codes) {
      const obs = getStationPct(code, dowy, st.wy, variable, ref);
      if (obs.cur !== null && obs.n >= MAP_META.min_years && obs.med_mm > 0 && obs.pct !== null) {
        sum += obs.pct;
        n += 1;
      }
    }
    validCount.push(n);
    avgPct.push(n >= 100 ? (sum / n) : null);
  }
  const out = {avgPct, validCount};
  sliderColorCache[key] = out;
  return out;
}

function updateSliderTrackColor() {
  const slider = document.getElementById("sel-date");
  const {avgPct} = computeSliderAverages(st.variable, st.ref);
  if (!avgPct.length) {
    slider.style.background = "#5d6773";
    return;
  }

  // The track spans the whole water year; days after today are dark.
  const stops = [];
  const len = avgPct.length;
  const total = wyLength(st.wy);
  const pos = i => (total > 1 ? (i / (total - 1)) * 100 : 0);
  const step = Math.max(1, Math.floor(len / 80));
  for (let i = 0; i < len; i += step) {
    const color = avgPct[i] === null ? "#6a737e" : pctColor(avgPct[i]);
    stops.push(`${color} ${pos(i).toFixed(2)}%`);
  }
  if ((len - 1) % step !== 0) {
    const color = avgPct[len - 1] === null ? "#6a737e" : pctColor(avgPct[len - 1]);
    stops.push(`${color} ${pos(len - 1).toFixed(2)}%`);
  }
  if (len < total) {
    stops.push(`#2b333c ${pos(len - 1).toFixed(2)}%`, "#2b333c 100%");
  }
  slider.style.background = `linear-gradient(90deg, ${stops.join(",")})`;
}

// ─── Map setup ────────────────────────────────────────────────────────────────
// The light basemap used to be CARTO Positron. CARTO now requires an API key
// for its basemap tiles and stamps "API KEY REQUIRED" across any tile fetched
// without one, so the light option is Esri's key-free canvas instead: a grey
// base with its labels as a separate layer, grouped so the switcher below can
// add and remove the pair as a single basemap.
//
// That canvas is only tiled to z16; past it Esri serves a grey "Map data not
// yet available" tile, so maxNativeZoom pins the request at 16 and lets
// Leaflet upscale the rest of the way.
const ESRI_CANVAS = "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas";
// The canvas is drawn from OpenStreetMap among other sources, so it carries
// Esri's full copyright line rather than Esri alone.
const ESRI_CANVAS_ATTR =
  "Tiles &copy; Esri &mdash; Esri, HERE, Garmin, " +
  "&copy; <a href='https://www.openstreetmap.org/copyright'>OpenStreetMap</a> contributors, " +
  "and the GIS user community";
// Both taken from the copyrightText each MapServer publishes for itself; topo
// is OpenStreetMap-derived too and had been crediting only Esri.
const ESRI_IMAGERY_ATTR =
  "Tiles &copy; Esri &mdash; Source: Esri, Vantor, Earthstar Geographics, " +
  "and the GIS User Community";
const ESRI_TOPO_ATTR =
  "Tiles &copy; Esri &mdash; Esri, HERE, Garmin, Intermap, USGS, NPS, NRCAN, " +
  "&copy; <a href='https://www.openstreetmap.org/copyright'>OpenStreetMap</a> contributors, " +
  "and the GIS User Community";
const BASEMAPS = {
  esri_light: L.layerGroup([
    L.tileLayer(
      `${ESRI_CANVAS}/World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}`,
      {attribution:ESRI_CANVAS_ATTR,maxZoom:19,maxNativeZoom:16}
    ),
    L.tileLayer(
      `${ESRI_CANVAS}/World_Light_Gray_Reference/MapServer/tile/{z}/{y}/{x}`,
      {attribution:ESRI_CANVAS_ATTR,maxZoom:19,maxNativeZoom:16}
    ),
  ]),
  esri_sat: L.tileLayer(
    "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
    {attribution:ESRI_IMAGERY_ATTR,maxZoom:19}
  ),
  esri_topo: L.tileLayer(
    "https://server.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{z}/{y}/{x}",
    {attribution:ESRI_TOPO_ATTR,maxZoom:19}
  ),
};

// zoomSnap is a quarter level rather than a whole one, and one mouse notch
// moves one level rather than the two Leaflet gives by default — the wheel had
// been jumping the map two zoom levels at a time. A quarter, not zero: these
// basemaps are raster, so any fractional zoom leaves the tiles scaled, and
// quarter steps keep that softness slight while still feeling continuous.
//
// The bounds are stated on the map, not left to be inferred from whichever
// layers happen to be attached: the switcher swaps basemaps at runtime, and a
// map with no explicit maxZoom reports Infinity whenever nothing attached
// declares one.
const DEFAULT_CENTER = [43, -112];
const DEFAULT_ZOOM = 5;
const map = L.map("map", {
  center: DEFAULT_CENTER, zoom: DEFAULT_ZOOM,
  layers: [BASEMAPS.esri_light],
  zoomControl: false,  // no +/- buttons: pinch, wheel, double-click and keys zoom
  minZoom: 2,
  maxZoom: 19,
  zoomSnap: 0.25,
  zoomDelta: 0.5,
  wheelPxPerZoomLevel: 120,
});

// ─── Station symbols (canvas) ─────────────────────────────────────────────────
// Every station symbol is painted onto one shared <canvas> rather than being
// its own DOM element. Thousands of divIcon markers made pan and zoom stutter:
// the browser had to lay out, reposition and composite each one on every
// frame. A canvas repaints them as a single image. `tolerance` widens the
// hit area a little, since the symbols are only ~10 px across.
//
// Daily and periodic markers share this one renderer on purpose. Stacked
// canvases each swallow the mouse events meant for the ones beneath, so a
// second renderer for the periodic overlay would make whichever sits lower
// unclickable. Draw order on a canvas is insertion order, which is why the
// daily markers are raised whenever the periodic overlay is switched on.
const stationRenderer = L.canvas({padding: 0.5, tolerance: 3});
const markerLayer = L.layerGroup().addTo(map);
const leafletMarkers = {};

// Tiny camera glyph pinned to a marker's top-right for live-camera sites.
// The SVG string feeds the legend; the Path2D draws the same body on the map.
const CAM_GLYPH = '<svg viewBox="0 0 12 10" xmlns="http://www.w3.org/2000/svg">'
  + '<path d="M1 2.5h2.4L4.4 1h3.2l1 1.5H11v6.5H1z" fill="#fff" stroke="#1a2a3a" stroke-width="1" stroke-linejoin="round"/>'
  + '<circle cx="6" cy="5.6" r="1.9" fill="#1a2a3a"/></svg>';
const CAM_BODY = new Path2D("M1 2.5h2.4L4.4 1h3.2l1 1.5H11v6.5H1z");

function drawCamBadge(ctx, p, half, isSelected) {
  // Glyph box (12x10 viewBox) sits just past the symbol's top-right corner.
  const w = isSelected ? 12 : 10;
  const x0 = p.x + half - (isSelected ? 4 : 3);
  const y0 = p.y - half - (isSelected ? 5 : 6);
  ctx.save();
  ctx.translate(x0, y0);
  ctx.scale(w / 12, w / 12);
  ctx.globalAlpha = 1;
  if (ctx.setLineDash) ctx.setLineDash([]);
  ctx.fillStyle = "#fff";
  ctx.strokeStyle = "#1a2a3a";
  ctx.lineWidth = 1;
  ctx.lineJoin = "round";
  ctx.fill(CAM_BODY);
  ctx.stroke(CAM_BODY);
  ctx.beginPath();
  ctx.arc(6, 5.6, 1.9, 0, Math.PI * 2);
  ctx.fillStyle = "#1a2a3a";
  ctx.fill();
  ctx.restore();
}

// Network -> [sides, rotation in degrees] for the regular-polygon symbols.
// The legend's NET_SHAPES draws the same shapes as SVG.
const NET_POLYGONS = {
  SNTLT: [3, -90], CCSS: [3, 90], BCSS: [6, -90], SNOW: [4, -45],
  MSNT: [5, -90], SCAN: [6, -90], NVE: [4, 0], YSS: [8, -90], YKEC: [3, 0],
  HQ: [7, -90], ARB: [9, -90], IMIS: [6, 0], BEOB: [10, -90],
  SNIH: [5, 90], CEAZA: [3, 180], FMI: [11, -90],
};

function stationShape(network, measurementType) {
  network = NET_GROUP_OF[network] || network;
  if (NET_POLYGONS[network] || network === "MPRC" || network === "COOP" || network === "USGS") return network;
  if (network === "SNTL") return "circle";
  return measurementType === "manual" ? "MPRC" : "circle";
}

// Adds the outline of `shape` (centre x,y, radius r) to the current path.
function traceShape(ctx, shape, x, y, r) {
  const poly = NET_POLYGONS[shape];
  if (poly) {
    const [sides, rot] = poly;
    for (let i = 0; i < sides; i++) {
      const a = ((rot + (360 * i) / sides) * Math.PI) / 180;
      const px = x + r * Math.cos(a), py = y + r * Math.sin(a);
      if (i === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
    }
    ctx.closePath();
  } else if (shape === "USGS") {
    // Five-pointed star: outer points at r, inner at 0.45 r, point up.
    for (let i = 0; i < 10; i++) {
      const rr = i % 2 ? r * 0.45 : r;
      const a = ((-90 + 36 * i) * Math.PI) / 180;
      const px = x + rr * Math.cos(a), py = y + rr * Math.sin(a);
      if (i === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
    }
    ctx.closePath();
  } else if (shape === "MPRC") {
    ctx.rect(x - r, y - r, 2 * r, 2 * r);
  } else if (shape === "COOP") {
    // Plus sign, traced as one outline so the arms don't double-stroke.
    const b = Math.max(0.6, r * 0.24);
    const pts = [[-b,-r],[b,-r],[b,-b],[r,-b],[r,b],[b,b],[b,r],[-b,r],[-b,b],[-r,b],[-r,-b],[-b,-b]];
    pts.forEach(([dx, dy], i) => i ? ctx.lineTo(x + dx, y + dy) : ctx.moveTo(x + dx, y + dy));
    ctx.closePath();
  } else {
    ctx.arc(x, y, r, 0, Math.PI * 2);
  }
}

// A CircleMarker (so Leaflet's canvas hit-testing, tooltips and popups all
// work unchanged) that paints a network shape instead of a circle. Only ever
// used with stationRenderer: _updatePath writes straight to its context.
const StationMarker = L.CircleMarker.extend({
  options: {shape: "circle", cam: false, selected: false},

  _updateBounds() {
    L.CircleMarker.prototype._updateBounds.call(this);
    // The camera badge overhangs the symbol; widen the dirty rectangle so a
    // partial repaint doesn't clip it. Hit-testing still uses the radius.
    if (this.options.cam) {
      const pad = L.point(9, 9);
      this._pxBounds = L.bounds(this._pxBounds.min.subtract(pad), this._pxBounds.max.add(pad));
    }
  },

  _updatePath() {
    const R = this._renderer;
    if (!R._drawing || this._empty()) return;
    const ctx = R._ctx, p = this._point, o = this.options;
    const half = this._radius;
    if (o.selected) {
      // White halo so the selected station reads on any basemap.
      ctx.beginPath();
      ctx.arc(p.x, p.y, half - 0.8, 0, Math.PI * 2);
      if (ctx.setLineDash) ctx.setLineDash([]);
      ctx.globalAlpha = 1;
      ctx.lineWidth = 1.6;
      ctx.strokeStyle = "#fff";
      ctx.stroke();
    }
    ctx.beginPath();
    traceShape(ctx, o.shape, p.x, p.y, half - (o.stroke ? o.weight / 2 : 0));
    R._fillStroke(ctx, this);
    if (o.cam) drawCamBadge(ctx, p, half, o.selected);
  },
});

// Size and stroke of a daily station's symbol; colour comes from the data.
function dailyStyle(color, isSelected) {
  return {
    radius: isSelected ? 9 : 5,
    weight: isSelected ? 2.2 : 0.8,
    color: isSelected ? "#000" : "rgba(0,0,0,0.35)",
    opacity: 1,
    fillColor: color,
    fillOpacity: 1,
    selected: isSelected,
  };
}

// Keeps daily markers (and the selected one above them) drawn over the
// periodic overlay, which is added to the same canvas later.
function raiseDailyMarkers() {
  markerLayer.eachLayer(m => m.bringToFront());
  const sel = st.selectedCode && leafletMarkers[st.selectedCode];
  if (sel && markerLayer.hasLayer(sel)) sel.bringToFront();
}

// ─── Periodic / non-daily point observations (toggle overlay) ────────────────
const periodicMarkers = {};  // "client|code" -> marker
const periodicLayer = L.layerGroup();
periodicLayer.on("add", raiseDailyMarkers);

// An empty layer whose checkbox in the layer control switches the
// historical daily stations on and off.
const historicalLayer = L.layerGroup();
historicalLayer.on("add", () => {
  st.showHistorical = true;
  track("historical_toggle", {on: true});
  recolorAll();
});
historicalLayer.on("remove", () => {
  st.showHistorical = false;
  recolorAll();
});

function periodicPopupHtml(s) {
  const rows = [];
  rows.push(`<b>${s.name}</b>`);
  rows.push(`Code: ${s.code} · ${NET_LABELS[s.net] || s.net}`);
  if (s.op) rows.push(`Operator: ${s.op}`);
  if (s.dp) rows.push(`Data provider: ${s.dp}`);
  if (s.gone) rows.push(`<i>No longer listed by its source since ${s.gone}; kept in the inventory</i>`);
  for (const v of s.vars || []) {
    rows.push(`<span style="font-size:11px">${v[0]} variables: ${v[1]}</span>`);
  }
  rows.push("Periodic / non-daily point observations — no daily chart");
  if (s.url) rows.push(`<a href="${s.url}" target="_blank" rel="noopener noreferrer">Station page</a>`);
  if (s.cam) rows.push(`<a href="${s.cam}" target="_blank" rel="noopener noreferrer">🛰 Live satellite camera</a>`);
  const dupHtml = duplicatesHtml(s.dups);
  if (dupHtml) rows.push(dupHtml);
  return rows.join("<br>");
}

function initPeriodicMarkers() {
  for (const s of PD) {
    const m = new StationMarker([s.lat, s.lon], {
      renderer: stationRenderer, shape: "circle", cam: !!s.cam,
      radius: 5.5, fill: false, color: "#555", weight: 1.6, dashArray: "2.5,1.8",
    });
    m.bindPopup(periodicPopupHtml(s), {maxWidth: 300});
    m.on("popupopen", () => track("station_open", {network: s.net, kind: "periodic"}));
    m.bindTooltip(
      `<b>${s.name}</b><br>Code: ${s.code}<br>`
      + `${NET_LABELS[s.net] || s.net} — periodic`
      + (s.cam ? "<br>🛰 live satellite camera" : ""),
      {direction: "top", offset: [0, -6]}
    );
    m.addTo(periodicLayer);
    periodicMarkers[`${s.cli}|${s.code}`] = m;
  }
  const nHist = Object.values(SD).filter(s => !s.rec).length;
  L.control.layers(null, {
    [`<span class="ov-long">Historical daily stations (${nHist.toLocaleString()}, no daily data since ${MAP_META.recent_cutoff})</span>`
      + `<span class="ov-short">Historical stations (${nHist.toLocaleString()})<small>no daily data since ${MAP_META.recent_cutoff}</small></span>`]: historicalLayer,
    [`<span class="ov-long">All point observations (${PD.length.toLocaleString()} periodic / non-daily sites)</span>`
      + `<span class="ov-short">Non-daily sites (${PD.length.toLocaleString()})<small>snow courses and other periodic points</small></span>`]: periodicLayer,
  }, {position: "topright", collapsed: false}).addTo(map);
}

// ─── Potentially duplicated stations (DESIGN.md §5) ──────────────────────────
function duplicatesHtml(dups) {
  if (!dups || !dups.length) return "";
  const links = dups.map(d =>
    `<a href="#" onclick="panToStation('${d.client}','${d.code}');return false;">`
    + `${d.code} (${d.client}, ${d.distance_m} m)</a>`
  );
  return `<span style="color:#a60">⚠ Potentially duplicated station — `
    + `also reachable as:</span> ${links.join(", ")}`;
}

function panToStation(client, code) {
  // daily marker first (SD is keyed by code; verify the client matches)
  const s = SD[code];
  if (s && s.cli === client && leafletMarkers[code]) {
    if (!s.rec && !st.showHistorical) map.addLayer(historicalLayer);
    map.setView([s.lat, s.lon], Math.max(map.getZoom(), 11));
    onMarkerClick(code);
    return;
  }
  const pm = periodicMarkers[`${client}|${code}`];
  if (pm) {
    if (!map.hasLayer(periodicLayer)) map.addLayer(periodicLayer);
    map.setView(pm.getLatLng(), Math.max(map.getZoom(), 11));
    pm.openPopup();
  }
}

// ─── Initialise markers ───────────────────────────────────────────────────────
function initMarkers() {
  markerLayer.clearLayers();
  for (const code of Object.keys(SD)) {
    const s = SD[code];
    const obs = getStationPct(code, st.dowy, st.wy, st.variable, st.ref);
    const color = markerColorForObs(obs);
    const m = new StationMarker([s.lat, s.lon], {
      renderer: stationRenderer, shape: stationShape(s.net, s.mtype), cam: !!s.cam,
      ...dailyStyle(color, false),
    });
    if (isShown(s)) m.addTo(markerLayer);
    m._stationCode = code;

    const varSummary = formatObsSummary(code, st.variable);
    m.bindTooltip(
      `<b>${s.name}</b><br>Code: ${code}<br>Network: ${NET_LABELS[s.net]||s.net}<br>${varSummary}${s.cam ? "<br>🛰 live satellite camera" : ""}`,
      {direction: "top", offset: [0, -6]}
    );
    m.on("click", () => {
      if (st.selectedCode !== code) track("station_open", {network: s.net, kind: "daily"});
      onMarkerClick(code);
    });
    leafletMarkers[code] = m;
  }
}

// ─── Recolour all markers ─────────────────────────────────────────────────────
function recolorAll() {
  for (const [code, m] of Object.entries(leafletMarkers)) {
    const s = SD[code];
    // Show/hide: network filter, and historical stations only on request
    if (isShown(s)) {
      markerLayer.addLayer(m);
    } else {
      markerLayer.removeLayer(m);
      continue;
    }
    const obs = getStationPct(code, st.dowy, st.wy, st.variable, st.ref);
    const isSelected = code === st.selectedCode;
    const color = markerColorForObs(obs);
    m.setStyle(dailyStyle(color, isSelected));  // CircleMarker.setStyle applies radius too

    const varSummary = formatObsSummary(code, st.variable);
    m.setTooltipContent(
      `<b>${s.name}</b><br>Code: ${code}<br>Network: ${NET_LABELS[s.net]||s.net}<br>${varSummary}${s.cam ? "<br>🛰 live satellite camera" : ""}`
    );

    if (isSelected) m.bringToFront();
  }
  // Every view change that repaints the markers ends here, so this one call
  // keeps the URL in step with them (see "Shareable view").
  scheduleUrlUpdate();
}

// ─── Title bar ────────────────────────────────────────────────────────────────
function updateTitle() {
  const varLabel = st.variable === "WTEQ" ? "SWE" : "Snow Depth";
  const refLabel = {
    por: "Period of Record", n9120: "1991-2020 Normal",
    n8110: "1981-2010 Normal", n7100: "1971-2000 Normal",
  }[st.ref];
  const mainEl = document.getElementById("map-title-main");
  const subEl = document.getElementById("map-title-sub");
  if (mainEl) mainEl.textContent = `${varLabel} % of ${refLabel}`;
  if (subEl) subEl.textContent = selectedDateLabel(st.dowy);
  sheetUI.syncTitle();
}

// The selected date with its DOWY and water year in both hemispheres.
function selectedDateLabel(dowy) {
  const dateObj = dowyToDate(dowy, st.wy);
  const south = dateToDowyWy(dateObj, "S");
  const curTag = st.wy === MAP_META.current_wy && dowy === MAP_META.today_dowy
    ? " (Current)" : "";
  return `${formatDate(dateObj)}${curTag}: DOWY ${dowy} of WY${st.wy} (n. hemisphere), `
       + `DOWY ${south.dowy} of WY${south.wy} (s. hemisphere)`;
}

function updateDatePreviewLabel(dowy) {
  const dateLabel = selectedDateLabel(dowy);
  const dateLabelEl = document.getElementById("map-title-sub");
  if (dateLabelEl) dateLabelEl.textContent = dateLabel;
  updateSnapToCurrentButton();
  sheetUI.syncTitle();
}

function updateSnapToCurrentButton() {
  const snapBtn = document.getElementById("snap-current-day");
  if (!snapBtn) return;
  const atCurrent = isCurrentDay();
  snapBtn.disabled = atCurrent;
  snapBtn.textContent = atCurrent ? "Current day" : "Go to current day";
}

// ─── Date slider and water-year menu ─────────────────────────────────────────
// The slider always spans the whole selected water year (1 October to 30
// September); days after today cannot be selected.
let renderDateTicks = () => {};

function initDateSlider() {
  const slider = document.getElementById("sel-date");
  const total = wyLength(st.wy);
  const maxSel = maxSelectableDowy(st.wy);
  slider.min = 1;
  slider.max = total;
  st.dowy = Math.min(st.dowy, maxSel);
  slider.value = st.dowy;

  const ticks = document.getElementById("date-ticks");
  const dayTicks = document.getElementById("day-ticks");
  const tickLabels = document.getElementById("date-tick-labels");
  ticks.innerHTML = "";

  const tickLabelByDowy = new Map();
  for (let m = 10; m <= 21; m++) {
    const dt = new Date(st.wy - 1, m - 1, 1);  // months 13-21 roll into the next year
    const dwy = dateToDowyWy(dt);
    if (dwy.wy === st.wy && dwy.dowy >= 1 && dwy.dowy <= total) {
      tickLabelByDowy.set(dwy.dowy, `${MONTHS[dt.getMonth()].slice(0, 3)} 1`);
    }
  }
  const monthTickSet = new Set(tickLabelByDowy.keys());
  for (let v = 1; v <= maxSel; v++) {
    const opt = document.createElement("option");
    opt.value = String(v);
    ticks.appendChild(opt);
  }

  renderDateTicks = () => {
    dayTicks.innerHTML = "";
    tickLabels.innerHTML = "";
    const trackStyles = getComputedStyle(document.getElementById("date-slider-track"));
    const thumbW = parseFloat(trackStyles.getPropertyValue("--thumb-w")) || 9;
    const usableWidth = Math.max(0, (slider.clientWidth || 0) - thumbW);
    const xForDowy = v => (thumbW / 2) + ((v - 1) / Math.max(1, total - 1)) * usableWidth;
    for (let v = 1; v <= maxSel; v++) {
      const tick = document.createElement("span");
      tick.className = "day-tick" + (monthTickSet.has(v) ? " month-tick" : "");
      tick.style.left = `${xForDowy(v)}px`;
      dayTicks.appendChild(tick);
    }
    for (const [v, label] of tickLabelByDowy.entries()) {
      const lbl = document.createElement("span");
      lbl.className = "date-tick-label";
      // "Oct 1" -> "Oct" in the narrow phone sheet (which also shows every other month)
      lbl.textContent = sheetUI.on ? label.split(" ")[0] : label;
      lbl.style.left = `${xForDowy(v)}px`;
      tickLabels.appendChild(lbl);
    }
  };
  renderDateTicks();
  updateSliderTrackColor();
  updateSnapToCurrentButton();
}
window.addEventListener("resize", () => renderDateTicks());

function initWyMenu() {
  const sel = document.getElementById("sel-wy");
  sel.innerHTML = "";
  for (const wy of [MAP_META.current_wy, ...(MAP_META.past_wys || [])]) {
    const opt = document.createElement("option");
    opt.value = String(wy);
    opt.textContent = wy === MAP_META.current_wy ? `WY${wy} (current)` : `WY${wy}`;
    sel.appendChild(opt);
  }
  sel.value = String(st.wy);
  sel.addEventListener("change", () => selectWaterYear(parseInt(sel.value)));
}

// Past water years' daily values are merged into SD the first time they
// are chosen (one request of a few MB).
async function loadWaterYear(wy) {
  if (loadedWys.has(wy)) return;
  const resp = await fetch(`./charts/wy_${wy}.json`);
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  const data = await resp.json();
  for (const [code, block] of Object.entries(data)) {
    if (SD[code]) SD[code].wy = Object.assign(SD[code].wy || {}, block);
  }
  loadedWys.add(wy);
}

async function selectWaterYear(wy) {
  const sel = document.getElementById("sel-wy");
  const subEl = document.getElementById("map-title-sub");
  if (!loadedWys.has(wy)) {
    sel.disabled = true;
    if (subEl) subEl.textContent = `Loading WY${wy}…`;
    try {
      await loadWaterYear(wy);
    } catch (err) {
      sel.disabled = false;
      sel.value = String(st.wy);
      if (subEl) subEl.textContent = `Could not load WY${wy} (${err.message}). Showing WY${st.wy}.`;
      return;
    }
    sel.disabled = false;
  }
  st.wy = wy;
  sel.value = String(wy);
  track("map_time_change", {control: "water_year", wy});
  // Same day of the water year; for the current year, no later than today.
  initDateSlider();
  updateTitle();
  recolorAll();
  if (st.selectedCode) onMarkerClick(st.selectedCode);
}

function goToCurrentDay() {
  st.dowy = MAP_META.today_dowy;
  track("map_time_change", {control: "current_day"});
  if (st.wy !== MAP_META.current_wy) {
    selectWaterYear(MAP_META.current_wy);
    return;
  }
  document.getElementById("sel-date").value = String(st.dowy);
  updateDatePreviewLabel(st.dowy);
  updateTitle();
  recolorAll();
  if (st.selectedCode) onMarkerClick(st.selectedCode);
}
document.getElementById("snap-current-day").addEventListener("click", () => {
  if (!isCurrentDay()) goToCurrentDay();
});

// A value past the last selectable day snaps back to it.
function clampedSliderValue(el) {
  const val = Math.min(Math.round(parseInt(el.value)), maxSelectableDowy(st.wy));
  el.value = String(val);
  return val;
}

// ─── Usage analytics (GA4 tag in <head>) ─────────────────────────────────────
// Low-cardinality params only; never throws if the tag is blocked or absent.
function track(name, params) {
  if (urlRestoring) return;  // restoring a shared link is not a user action
  try { if (window.gtag) window.gtag("event", name, params || {}); } catch (e) {}
}

// ─── Station popup ───────────────────────────────────────────────────────────
// opts.keepChartVar: keep st.chartVar (a shared link's chart=) instead of
// opening the chart on the map's variable.
function onMarkerClick(code, opts = {}) {
  const isNewStation = st.selectedCode !== code;
  if (isNewStation && !opts.keepChartVar) st.chartVar = st.variable;
  st.selectedCode = code;
  recolorAll();  // highlight selected
  if (isNewStation) imgClear();

  const s = SD[code];
  const panel = document.getElementById("station-panel");
  panel.classList.add("visible");

  const stateName = STATE_NAMES[s.st] || s.st || "—";
  const elevStr = s.elev_m != null ? `${s.elev_m} m` : "—";
  const netLabel = NET_LABELS[s.net] || s.net || "—";
  const updStr = s.upd ? s.upd.replace("T", " ").replace("Z", " UTC") : "—";
  const stationUrl = s.url || "";

  // Static site photo first; a live camera (if any) always goes below it,
  // never in its place.
  const cameraLinkHtml = s.cam
    ? `<div id="station-camera-link"><a href="${s.cam}" target="_blank" rel="noopener noreferrer">🛰 View live satellite camera</a></div>`
    : "";
  const cameraHtml = s.cam
    ? `<div id="station-camera-wrap">`
      + `<div id="station-camera-title">Live camera — latest frame</div>`
      + (s.camimg
        ? `<a href="${s.cam}" target="_blank" rel="noopener noreferrer">`
          + `<img id="station-camera-img" src="${s.camimg}" alt="${s.name} live camera, latest frame" loading="lazy" referrerpolicy="no-referrer"></a>`
        : "")
      + cameraLinkHtml
      + `</div>`
    : "";
  let stationPhotoHtml = "";
  if (s.img) {
    const operator = s.op || "Station Operator";
    stationPhotoHtml = `<div id="station-photo-wrap">`
      + `<img id="station-photo" src="${s.img}" alt="${s.name} station photo" loading="lazy" referrerpolicy="no-referrer">`
      + `<div id="station-photo-credit">Photo credit: <a href="${s.img}" target="_blank" rel="noopener noreferrer">${operator}</a></div>`
      + cameraHtml
      + `</div>`;
  } else {
    stationPhotoHtml = `<div id="station-photo-wrap"><div id="station-photo-no-img">No station image available</div>${cameraHtml}</div>`;
  }

  // SWE + snow depth lines
  function buildVarLine(varName, cssClass) {
    const vk = varName.toLowerCase();
    const ref = st.ref;
    const refLabel = {
      por: "POR", n9120: "1991-2020",
      n8110: "1981-2010", n7100: "1971-2000",
    }[ref];
    const obs = getStationPct(code, st.dowy, st.wy, varName, ref);
    const label = varName === "WTEQ" ? "SWE" : "Snow Depth";
    if (obs.cur == null) {
      return `<div class="${cssClass} na-line">${label}: No recent data</div>`;
    }
    const valCm = (obs.cur).toFixed(1);
    const dataDate = obs.curDowy != null
      ? formatDate(dowyToDate(obs.curDowy, obs.curWy, obs.hem))
      : "—";
    if (obs.n >= MAP_META.min_years && obs.pct != null && obs.med_mm > 0) {
      const medCm = (obs.med_mm / 10).toFixed(2);
      return `<div class="${cssClass}"><b>${label}:</b> ${valCm} cm `
           + `(${obs.pct}% of ${refLabel} median ${medCm} cm)<br>`
           + `<span style="font-size:11px;color:#555">data date: ${dataDate}</span></div>`;
    }
    if (obs.n < MAP_META.min_years) {
      return `<div class="${cssClass}"><b>${label}:</b> ${valCm} cm`
           + `<br><span style="font-size:11px;color:#555">data date: ${dataDate} (insufficient history: ${obs.n} years)</span></div>`;
    }
    return `<div class="${cssClass}"><b>${label}:</b> ${valCm} cm`
         + `<br><span style="font-size:11px;color:#555">data date: ${dataDate} (no normal available)</span></div>`;
  }

  const operatorStr = s.op || "—";
  const clientStr = s.cli || "—";
  const info = document.getElementById("station-info");
  info.innerHTML = `
    <h2>${s.name}</h2>
    ${stationPhotoHtml}
    <div class="info-row"><span class="info-key">Code:</span><span>${code}</span></div>
    <div class="info-row"><span class="info-key">Network:</span><span>${netLabel}</span></div>
    <div class="info-row"><span class="info-key">Operator:</span><span>${operatorStr}</span></div>
    <div class="info-row"><span class="info-key">Data provider:</span><span>${s.dp || "—"} (client: ${clientStr})</span></div>
    ${s.gone ? `<div class="info-row"><span class="info-key">Upstream:</span><span>no longer listed by its source since ${s.gone}; archived record kept, no longer refreshed</span></div>` : ""}
    <div class="info-row"><span class="info-key">State:</span><span>${stateName}</span></div>
    <div class="info-row"><span class="info-key">Elevation:</span><span>${elevStr}</span></div>
    ${(s.vars && s.vars.length)
      ? s.vars.map(v => `<div class="info-row"><span class="info-key">${v[0]} variables:</span><span style="font-size:11px">${v[1]}</span></div>`).join("")
      : `<div class="info-row"><span class="info-key">Variables:</span><span>—</span></div>`}
    <div class="info-row"><span class="info-key">Earliest record:</span><span>${s.bdate||"—"}</span></div>
    <div class="info-row"><span class="info-key">Latest record:</span><span>${s.edate||"—"}</span></div>
    <div class="info-row"><span class="info-key">Last updated:</span><span>${updStr}</span></div>
    <div class="info-row"><span class="info-key">Station page:</span><span>${stationUrl ? `<a href="${stationUrl}" target="_blank" rel="noopener noreferrer">${stationUrl}</a>` : "—"}</span></div>
    ${s.prov === "resampled_hourly" ? `<div class="info-row"><span class="info-key">Daily series:</span><span>resampled from sub-daily data</span></div>` : ""}
    ${duplicatesHtml(s.dups) ? `<div class="info-row" style="font-size:11px">${duplicatesHtml(s.dups)}</div>` : ""}
    ${buildVarLine("WTEQ", "swe-line")}
    ${buildVarLine("SNWD", "snwd-line")}
  `;

  // Chart controls
  document.getElementById("chart-controls").style.display = "flex";
  updateChartButtons(chartCache[code] || null);

  // Keep explanatory legend visible for all stations when panel is open.
  document.getElementById("chart-shading-legend").style.display = "block";

  sheetUI.stationChanged();

  // Trigger chart load
  loadChart(code, st.chartVar);

  // Context imagery is fire-and-forget — the panel above is already complete.
  loadImagery(code);
}

// ─── Chart rendering (payload fetched lazily from charts/*.json) ─────────────
const chartCache = {};  // code -> chart payload

const CHART_VARS = {
  WTEQ: {key: "wteq", label: "SWE", btn: "chart-btn-wteq"},
  SNWD: {key: "snwd", label: "Snow Depth", btn: "chart-btn-snwd"},
};

function chartHasData(stats) {
  return !!stats && (stats.maxs || []).some(v => v !== null);
}

// Highlight the chart variable; once the station's payload is known, hatch
// a variable it has no record of and, when the selected one is the missing
// one, pulse the other.
function updateChartButtons(payload) {
  const has = v => !payload || chartHasData(payload[CHART_VARS[v].key]);
  for (const [v, c] of Object.entries(CHART_VARS)) {
    const other = v === "WTEQ" ? "SNWD" : "WTEQ";
    const btn = document.getElementById(c.btn);
    btn.classList.toggle("active", v === st.chartVar);
    btn.classList.toggle("unavail", !has(v));
    btn.classList.toggle("suggest", v !== st.chartVar && has(v) && !has(other));
    btn.title = has(v) ? "" : `No ${c.label} record at this station`;
  }
}

async function loadChart(code, variable) {
  document.getElementById("chart-loading").textContent =
    "Loading chart data…";
  document.getElementById("chart-div").innerHTML = "";
  updateChartButtons(chartCache[code] || null);

  let payload = chartCache[code];
  if (!payload) {
    try {
      const resp = await fetch(`./charts/${code}.json`);
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      payload = await resp.json();
      chartCache[code] = payload;
    } catch (e) {
      document.getElementById("chart-loading").textContent =
        `Could not load chart data: ${e.message}`;
      return;
    }
  }

  // A slower fetch for a station or variable since replaced is dropped.
  if (code !== st.selectedCode || variable !== st.chartVar) return;
  updateChartButtons(payload);

  const stats = payload[CHART_VARS[variable].key] || null;
  if (!chartHasData(stats)) {
    const label = CHART_VARS[variable].label;
    const other = CHART_VARS[variable === "WTEQ" ? "SNWD" : "WTEQ"];
    document.getElementById("chart-loading").textContent = chartHasData(payload[other.key])
      ? `No ${label} record at this station. ${other.label} is available: `
        + `select it above.`
      : "No chart data available.";
    return;
  }

  document.getElementById("chart-loading").textContent = "";
  renderChart(code, variable, stats);
}

function renderChart(code, variable, stats) {
  if (!stats) {
    document.getElementById("chart-loading").textContent = "No chart data available.";
    return;
  }
  const s = SD[code];
  const scale = 1;  // values are already in cm
  const varLabel = variable === "WTEQ" ? "SWE (cm)" : "Snow Depth (cm)";
  const dowyArr = Array.from({length:366}, (_,i) => i+1);

  // Dots: the station's water year containing the selected date, in its
  // own hemisphere (a southern chart runs 1 April to 31 March).
  const vk = variable.toLowerCase();
  const sel = stationWyDowy(code, st.dowy, st.wy);
  const hem = sel.hem;
  const selDowy = sel.dowy;
  const dotWY = sel.wy;
  const dotWYStr = String(dotWY);
  const curDots = {d:[], v:[]};
  if (s.wy && s.wy[dotWYStr] && s.wy[dotWYStr][vk]) {
    curDots.d = s.wy[dotWYStr][vk].d;
    curDots.v = s.wy[dotWYStr][vk].v.map(x => x * scale);
  }

  function isoDate(d) {
    return `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,"0")}-${String(d.getDate()).padStart(2,"0")}`;
  }

  // A southern water year is named for the year it starts, so spell out
  // its months rather than leave "WY2026" to be read the northern way.
  const wyName = hem === "S"
    ? `WY${dotWY} (${wyRangeLabel(dotWY, "S")})`
    : `WY${dotWY}`;

  const wyByDowy = new Map();
  for (let i = 0; i < curDots.d.length; i++) {
    wyByDowy.set(curDots.d[i], curDots.v[i]);
  }

  const crosshairHover = dowyArr.map((dowy, i) => {
    const dateObj = dowyToDate(dowy, dotWY, hem);
    const minCm = stats.mins[i] !== null ? `${(stats.mins[i] * scale).toFixed(1)} cm` : "n/a";
    const maxCm = stats.maxs[i] !== null ? `${(stats.maxs[i] * scale).toFixed(1)} cm` : "n/a";
    const medCm = stats.p50[i] !== null ? `${(stats.p50[i] * scale).toFixed(1)} cm` : "n/a";
    const wyVal = wyByDowy.get(dowy);
    const wyCm = wyVal != null ? `${wyVal.toFixed(1)} cm` : "n/a";
    const minDate = stats.minYrs[i]
      ? isoDate(dowyToDate(dowy, stats.minYrs[i], hem))
      : "n/a";
    const maxDate = stats.maxYrs[i]
      ? isoDate(dowyToDate(dowy, stats.maxYrs[i], hem))
      : "n/a";
    return `<b style="color:#111">${formatDate(dateObj)}</b>`
      + `<br><span style="color:#A10000"><b>Min:</b> ${minCm} <b>@</b> ${minDate}</span>`
      + `<br><span style="color:#0A2F99"><b>Max:</b> ${maxCm} <b>@</b> ${maxDate}</span>`
      + `<br><span style="color:#0B6A0B"><b>Median:</b> ${medCm}</span>`
      + `<br><span style="color:#111111"><b>${wyName}:</b> ${wyCm}</span>`;
  });

  const yVals = [];
  for (const arr of [stats.mins, stats.maxs, stats.p50]) {
    for (const v of arr) {
      if (v !== null) yVals.push(v * scale);
    }
  }
  for (const v of curDots.v) {
    if (Number.isFinite(v)) yVals.push(v);
  }

  let yAxisRange = null;
  if (yVals.length > 0) {
    const yMin = Math.min(...yVals);
    const yMax = Math.max(...yVals);
    const pad = Math.max(1, (yMax - yMin) * 0.08);
    yAxisRange = [Math.max(0, yMin - pad), yMax + pad];
  }
  const selectedDowyText = isCurrentDay()
    ? "<b>selected DOWY (current)</b>"
    : "<b>selected DOWY</b>";

  function fillArr(a, b) {
    // Build polygon path: a going forward, b going backward
    const ax = [...dowyArr, ...dowyArr.slice().reverse()];
    const ay = [...a.map(v => v!==null ? v*scale : null),
                ...b.slice().reverse().map(v => v!==null ? v*scale : null)];
    return {x: ax, y: ay};
  }

  const decileBands = [
    {low: stats.mins, high: stats.p10, color: "rgba(125,0,0,0.46)", name: "Min-10th"},
    {low: stats.p10, high: stats.p20, color: "rgba(160,20,20,0.44)", name: "10th-20th"},
    {low: stats.p20, high: stats.p30, color: "rgba(190,45,45,0.42)", name: "20th-30th"},
    {low: stats.p30, high: stats.p40, color: "rgba(220,72,72,0.40)", name: "30th-40th"},
    {low: stats.p40, high: stats.p50, color: "rgba(240,105,105,0.38)", name: "40th-50th"},
    {low: stats.p50, high: stats.p60, color: "rgba(120,175,255,0.38)", name: "50th-60th"},
    {low: stats.p60, high: stats.p70, color: "rgba(90,150,245,0.40)", name: "60th-70th"},
    {low: stats.p70, high: stats.p80, color: "rgba(60,125,235,0.42)", name: "70th-80th"},
    {low: stats.p80, high: stats.p90, color: "rgba(30,100,225,0.44)", name: "80th-90th"},
    {low: stats.p90, high: stats.maxs, color: "rgba(0,75,205,0.46)", name: "90th-Max"},
  ];

  const bandSeparatorLines = [stats.p10, stats.p20, stats.p30, stats.p40, stats.p50,
                              stats.p60, stats.p70, stats.p80, stats.p90].map((arr) => ({
    x: dowyArr,
    y: arr.map(v => v !== null ? v * scale : null),
    mode: "lines",
    line: {color: "rgba(35,35,35,0.30)", width: 0.45},
    showlegend: false,
    hoverinfo: "skip",
    type: "scatter",
  }));

  const currentIdx = curDots.d.indexOf(selDowy);
  const currentStarX = currentIdx >= 0 ? [curDots.d[currentIdx]] : [];
  const currentStarY = currentIdx >= 0 ? [curDots.v[currentIdx]] : [];
  const circleX = [];
  const circleY = [];
  for (let i = 0; i < curDots.d.length; i++) {
    if (curDots.d[i] !== selDowy) {
      circleX.push(curDots.d[i]);
      circleY.push(curDots.v[i]);
    }
  }

  const baseTraces = decileBands.map((band) => Object.assign(fillArr(band.low, band.high), {
    fill:"toself", fillcolor:band.color, line:{width:0},
    name:band.name, showlegend:false, hoverinfo:"skip", type:"scatter"
  })).concat(bandSeparatorLines).concat([
    // Min line (red)
    {
      x: dowyArr, y: stats.mins.map(v => v!==null ? v*scale : null),
      mode:"lines", line:{color:"#CC0000",width:1.5}, name:"Min (POR)",
      hoverinfo:"skip", type:"scatter"
    },
    // Max line (blue)
    {
      x: dowyArr, y: stats.maxs.map(v => v!==null ? v*scale : null),
      mode:"lines", line:{color:"#0000CC",width:1.5}, name:"Max (POR)",
      hoverinfo:"skip", type:"scatter"
    },
    // Median line (green)
    {
      x: dowyArr, y: stats.p50.map(v => v!==null ? v*scale : null),
      mode:"lines", line:{color:"#009900",width:2}, name:"Median (POR)",
      hoverinfo:"skip", type:"scatter"
    },
    // Current WY dots (black)
    {
      x: circleX, y: circleY,
      mode:"markers", marker:{color:"black",size:7},
      name: wyName,
      hoverinfo:"skip", type:"scatter"
    },
    {
      x: currentStarX, y: currentStarY,
      mode:"markers", marker:{color:"black",size:12,symbol:"star"},
      showlegend:false,
      hoverinfo:"skip", type:"scatter"
    },
  ]);

  // Crosshair-following highlight markers.
  const minFocusIdx = baseTraces.length;
  const maxFocusIdx = minFocusIdx + 1;
  const medFocusIdx = minFocusIdx + 2;
  const wyFocusCircleIdx = minFocusIdx + 3;
  const wyFocusStarIdx = minFocusIdx + 4;

  const traces = baseTraces.concat([
    {
      x: [], y: [],
      mode:"markers",
      marker:{color:"#CC0000",size:9,line:{color:"#ffffff",width:1}},
      showlegend:false,
      hoverinfo:"skip",
      type:"scatter"
    },
    {
      x: [], y: [],
      mode:"markers",
      marker:{color:"#0000CC",size:9,line:{color:"#ffffff",width:1}},
      showlegend:false,
      hoverinfo:"skip",
      type:"scatter"
    },
    {
      x: [], y: [],
      mode:"markers",
      marker:{color:"#009900",size:9,line:{color:"#ffffff",width:1}},
      showlegend:false,
      hoverinfo:"skip",
      type:"scatter"
    },
    {
      x: [], y: [],
      mode:"markers",
      marker:{color:"#000000",size:9,line:{color:"#ffffff",width:1}},
      showlegend:false,
      hoverinfo:"skip",
      type:"scatter"
    },
    {
      x: [], y: [],
      mode:"markers",
      marker:{color:"#000000",size:13,symbol:"star",line:{color:"#ffffff",width:1}},
      showlegend:false,
      hoverinfo:"skip",
      type:"scatter"
    },
    // Invisible helper trace for single unified tooltip at each date.
    {
      x: dowyArr,
      y: stats.p50.map(v => v!==null ? v*scale : null),
      mode:"lines",
      line:{color:"rgba(0,0,0,0)", width:1},
      name:"",
      showlegend:false,
      text: crosshairHover,
      hovertemplate:"%{text}<extra></extra>",
      type:"scatter"
    },
  ]);

  const layout = {
    title: {
      text: `${s.name}<br>${varLabel}<br>Reference period: Period of Record`,
      font: {size: 13},
    },
    xaxis: {
      title: {
        text: hem === "S"
          ? "Day of Water Year (DOWY; southern, 1 = 1 April)"
          : "Day of Water Year (DOWY; 1 = 1 October)",
        standoff: 28,
      },
      range:[1,366],
      showspikes:true,
      spikemode:"across",
      spikesnap:"hovered data",
      spikethickness:2,
      spikecolor:"rgb(0,0,0)",
    },
    yaxis: {
      title: varLabel,
      showspikes:false,
      autorange: yAxisRange === null,
      range: yAxisRange,
    },
    legend: {orientation:"h", y:-0.34, font:{size:11}},
    shapes: [{
      type: "line",
      x0: selDowy, x1: selDowy,
      y0: 0, y1: 1,
      yref: "paper",
      line: {color: "rgba(0,0,0,0.60)", width: 1, dash: "dot"},
    }, {
      type: "line",
      x0: selDowy, x1: selDowy,
      y0: 0, y1: 1,
      yref: "paper",
      visible: false,
      line: {color: "rgb(0,0,0)", width: 1.2},
    }],
    annotations: [{
      x: selDowy + 0.08,
      y: 0.985,
      yref: "paper",
      text: selectedDowyText,
      showarrow: false,
      textangle: -90,
      yanchor: "top",
      xanchor: "left",
      xshift: 0,
      font: {color: "#444", size: 13, family: "Segoe UI, Arial, sans-serif"},
      align: "left",
      opacity: 1,
    }],
    margin: {l:50, r:10, t:70, b:95},
    height: 430,
    hovermode: "x",
    hoverdistance: -1,
    spikedistance: -1,
    uirevision: "station-chart-fixed",
    hoverlabel: {
      font: {size: 12, color: "#111"},
      bgcolor: "rgba(255,255,255,1)",
      bordercolor: "rgba(0,0,0,0.45)",
      align: "left",
    },
    paper_bgcolor:"#f5f7fa",
    plot_bgcolor:"#fff",
  };

  const chartDiv = document.getElementById("chart-div");
  if (!document.getElementById("chart-frozen-tip")) {
    const tip = document.createElement("div");
    tip.id = "chart-frozen-tip";
    chartDiv.appendChild(tip);
  }
  const frozenTip = document.getElementById("chart-frozen-tip");
  let hoverFrozen = false;
  let frozenDowy = null;
  let freezeSetAtMs = 0;

  function _setFrozenTip(dowy, clickEvent) {
    const i = Math.max(0, Math.min(365, Math.round(dowy) - 1));
    frozenTip.innerHTML = crosshairHover[i];
    frozenTip.style.left = "8px";
    frozenTip.style.right = "auto";
    frozenTip.style.top = "8px";
    if (clickEvent && typeof clickEvent.clientX === "number" && typeof clickEvent.clientY === "number") {
      const rect = chartDiv.getBoundingClientRect();
      const maxLeft = Math.max(8, chartDiv.clientWidth - 268);
      const maxTop = Math.max(8, chartDiv.clientHeight - 130);
      const left = Math.max(8, Math.min(maxLeft, (clickEvent.clientX - rect.left) + 16));
      const top = Math.max(8, Math.min(maxTop, (clickEvent.clientY - rect.top) - 24));
      frozenTip.style.left = `${left}px`;
      frozenTip.style.top = `${top}px`;
    }
    frozenTip.style.display = "block";
  }

  function _clearFrozenTip() {
    frozenTip.style.display = "none";
    frozenTip.innerHTML = "";
  }

  function _setFreezeVisuals(dowy, clickEvent) {
    Plotly.Fx.unhover(chartDiv);
    Plotly.relayout(chartDiv, {
      "xaxis.showspikes": false,
      hovermode: false,
      "shapes[1].visible": true,
      "shapes[1].x0": dowy,
      "shapes[1].x1": dowy,
    });
    _setFocusMarkers(dowy);
    _setFrozenTip(dowy, clickEvent);
  }

  function _clearFreezeVisuals() {
    Plotly.relayout(chartDiv, {
      "xaxis.showspikes": true,
      hovermode: "x",
      "shapes[1].visible": false,
    });
    _clearFocusMarkers();
    _clearFrozenTip();
  }

  if (sheetUI.on) sheetUI.chartLayout(layout);
  Plotly.newPlot(chartDiv, traces, layout, {responsive:true, displayModeBar:false,
                                            ...(sheetUI.on ? sheetUI.chartConfig : {})});
  if (sheetUI.on) sheetUI.attachChart(chartDiv);

  function _focusPoint(value, dowy) {
    return value != null ? {x:[dowy], y:[value]} : {x:[], y:[]};
  }

  function _clearFocusMarkers() {
    Plotly.restyle(
      chartDiv,
      {x:[[[]],[[]],[[]],[[]],[[]]], y:[[[]],[[]],[[]],[[]],[[]]]},
      [minFocusIdx, maxFocusIdx, medFocusIdx, wyFocusCircleIdx, wyFocusStarIdx]
    );
  }

  function _setFocusMarkers(dowy) {
    const i = Math.max(0, Math.min(365, Math.round(dowy) - 1));
    const minV = stats.mins[i] != null ? stats.mins[i] * scale : null;
    const maxV = stats.maxs[i] != null ? stats.maxs[i] * scale : null;
    const medV = stats.p50[i] != null ? stats.p50[i] * scale : null;
    const wyV = wyByDowy.has(i + 1) ? wyByDowy.get(i + 1) : null;

    const minPt = _focusPoint(minV, i + 1);
    const maxPt = _focusPoint(maxV, i + 1);
    const medPt = _focusPoint(medV, i + 1);
    const wyPt = _focusPoint(wyV, i + 1);
    const useStar = (i + 1) === selDowy;
    const wyCirclePt = useStar ? {x:[], y:[]} : wyPt;
    const wyStarPt = useStar ? wyPt : {x:[], y:[]};

    Plotly.restyle(
      chartDiv,
      {
        x:[minPt.x, maxPt.x, medPt.x, wyCirclePt.x, wyStarPt.x],
        y:[minPt.y, maxPt.y, medPt.y, wyCirclePt.y, wyStarPt.y],
      },
      [minFocusIdx, maxFocusIdx, medFocusIdx, wyFocusCircleIdx, wyFocusStarIdx]
    );
  }

  chartDiv.on("plotly_hover", (ev) => {
    if (hoverFrozen) return;
    if (!ev || !ev.points || ev.points.length === 0) return;
    const p = ev.points[0];
    if (p && p.x != null) _setFocusMarkers(Number(p.x));
    
    // Offset tooltip text only (not the spike line)
    setTimeout(() => {
      const textElems = chartDiv.querySelectorAll(".hoverlayer text");
      textElems.forEach(el => {
        const rawX = el.getAttribute("data-orig-x") || el.getAttribute("x") || "0";
        const rawY = el.getAttribute("data-orig-y") || el.getAttribute("y") || "0";
        const x = parseFloat(rawX) || 0;
        const y = parseFloat(rawY) || 0;
        el.setAttribute("data-orig-x", String(x));
        el.setAttribute("data-orig-y", String(y));
        el.setAttribute("x", String(x + 16));
        el.setAttribute("y", String(y - 22));
      });
    }, 0);
  });

  chartDiv.on("plotly_unhover", () => {
    if (hoverFrozen) return;
    _clearFocusMarkers();
  });

  chartDiv.on("plotly_click", (ev) => {
    if (hoverFrozen) {
      hoverFrozen = false;
      frozenDowy = null;
      _clearFreezeVisuals();
      return;
    }
    if (!ev || !ev.points || ev.points.length === 0) return;
    const p = ev.points[0];
    if (!p || p.x == null) return;
    hoverFrozen = true;
    frozenDowy = Math.round(Number(p.x));
    freezeSetAtMs = Date.now();
    _setFreezeVisuals(frozenDowy, ev.event);
  });

  // Ensure a second click unfreezes even if Plotly does not emit plotly_click
  // (e.g., clicking non-point whitespace while frozen).
  chartDiv.addEventListener("click", () => {
    if (!hoverFrozen) return;
    if (Date.now() - freezeSetAtMs < 220) return;
    hoverFrozen = false;
    frozenDowy = null;
    _clearFreezeVisuals();
  });

  document.getElementById("chart-shading-legend").style.display = "block";
}

// ─── Context imagery (Sentinel-2 chips, fetched live from MPC) ───────────────
// Best-effort decoration only: the station's numbers, marker color, and chart
// come from the committed archive and never wait on this (DESIGN.md §8).
const IMG_CFG = MAP_META.imagery || {enabled: false};

const img = {
  code: null,
  mode: "recent",                              // "recent" | "clearest"
  render: IMG_CFG.default_render,
  extentKm: IMG_CFG.default_extent_km,
  scenes: [],
  selected: 0,
  token: 0,
};
const imgSearchCache = {};   // `${code}|${endDay}|${windowDays}` -> scene list

function imgIsoDay(d) {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`
       + `-${String(d.getDate()).padStart(2, "0")}`;
}

// Imagery follows the date slider, but never searches into the future.
function imgEndDate() {
  const sel = dowyToDate(st.dowy, st.wy);
  const now = new Date();
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  return sel > today ? today : sel;
}

// Chip bbox: a ground rectangle `km` wide with the station at dead centre, so
// the ring overlay marks the station without any pixel maths.
function imgChipBbox(lat, lon, km, aspect) {
  const halfW = (km / 2) / (111.320 * Math.cos(lat * Math.PI / 180));
  const halfH = (km / 2 / aspect) / 110.574;
  return [lon - halfW, lat - halfH, lon + halfW, lat + halfH];
}

function imgRender() {
  return IMG_CFG.renders[img.render] || IMG_CFG.renders[IMG_CFG.default_render];
}

function imgBboxStr(bbox) {
  return bbox.map(v => v.toFixed(6)).join(",");
}

function imgChipUrl(itemId, bbox, maxSize, rescale) {
  const r = imgRender();
  const p = new URLSearchParams();
  p.append("collection", IMG_CFG.collection);
  p.append("item", itemId);
  for (const band of r.bands) p.append("assets", band);
  for (const [lo, hi] of rescale) p.append("rescale", `${Math.round(lo)},${Math.round(hi)}`);
  p.append("color_formula", r.color_formula);
  p.append("nodata", "0");
  // Without dst_crs the crop comes back in plate carrée and everything is
  // vertically squashed by 1/cos(lat) — badly so at Norwegian latitudes.
  p.append("dst_crs", "EPSG:3857");
  p.append("max_size", String(maxSize));
  return `${IMG_CFG.render_url}/${imgBboxStr(bbox)}.png?${p.toString()}`;
}

// ── Per-chip contrast stretch ───────────────────────────────────────────────
const imgStretchCache = {};   // `${item}|${bbox}|${render}` -> [[lo,hi] x3]

function imgWidenSpan(lo, hi) {
  const span = hi - lo;
  if (span >= IMG_CFG.stats_min_span) return [Math.max(0, lo), hi];
  const mid = (lo + hi) / 2;
  const half = IMG_CFG.stats_min_span / 2;
  return [Math.max(0, mid - half), mid + half];
}

// The strip shares the selected scene's stretch instead of firing six more
// stats calls. Widening it keeps the other dates — which may be far brighter
// or darker — from clipping to flat white or black in the thumbnails.
function imgLoosenStretch(rescale, factor) {
  return rescale.map(([lo, hi]) => {
    const mid = (lo + hi) / 2;
    const half = ((hi - lo) / 2) * factor;
    return [Math.max(0, mid - half), mid + half];
  });
}

async function imgStretchFor(itemId, bbox) {
  const r = imgRender();
  const key = `${itemId}|${imgBboxStr(bbox)}|${img.render}`;
  if (imgStretchCache[key]) return imgStretchCache[key];

  const [w, s, e, n] = bbox;
  const p = new URLSearchParams();
  p.append("collection", IMG_CFG.collection);
  p.append("item", itemId);
  for (const band of r.bands) p.append("assets", band);
  for (const pct of IMG_CFG.stats_percentiles) p.append("p", String(pct));
  p.append("max_size", String(IMG_CFG.stats_max_size));

  let rescale = r.fallback_rescale;
  try {
    const resp = await fetch(`${IMG_CFG.stats_url}?${p.toString()}`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        type: "Feature", properties: {},
        geometry: {type: "Polygon",
                   coordinates: [[[w, s], [e, s], [e, n], [w, n], [w, s]]]},
      }),
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    const stats = (data.properties || data).statistics || {};
    const [pLo, pHi] = IMG_CFG.stats_percentiles;
    const bands = r.bands.map(b => {
      const st = stats[`${b}_b1`] || stats[b];
      if (!st) return null;
      const lo = st[`percentile_${pLo}`];
      const hi = st[`percentile_${pHi}`];
      return (lo == null || hi == null || hi <= lo) ? null : [lo, hi];
    });
    if (bands.every(Boolean)) {
      rescale = r.stretch === "common"
        // One stretch for all three bands: the SWIR render's snow-vs-cloud
        // reading lives in the ratio between them.
        ? (() => {
            const [lo, hi] = imgWidenSpan(Math.min(...bands.map(b => b[0])),
                                          Math.max(...bands.map(b => b[1])));
            return [[lo, hi], [lo, hi], [lo, hi]];
          })()
        : bands.map(([lo, hi]) => imgWidenSpan(lo, hi));
    }
  } catch (e) {
    // Contrast is an enhancement; a failed stats call just means the chip
    // renders with the render's fixed fallback stretch.
  }
  imgStretchCache[key] = rescale;
  return rescale;
}

// ── Granule footprint tests: skip scenes that only clip the chip ────────────
function imgPointInRing(x, y, ring) {
  let inside = false;
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const xi = ring[i][0], yi = ring[i][1], xj = ring[j][0], yj = ring[j][1];
    if (((yi > y) !== (yj > y)) &&
        (x < ((xj - xi) * (y - yi)) / (yj - yi) + xi)) {
      inside = !inside;
    }
  }
  return inside;
}

function imgGeomContains(geom, x, y) {
  if (!geom) return false;
  const polys = geom.type === "Polygon" ? [geom.coordinates]
              : geom.type === "MultiPolygon" ? geom.coordinates
              : [];
  for (const poly of polys) {
    if (!poly.length || !imgPointInRing(x, y, poly[0])) continue;
    let inHole = false;
    for (let h = 1; h < poly.length; h++) {
      if (imgPointInRing(x, y, poly[h])) { inHole = true; break; }
    }
    if (!inHole) return true;
  }
  return false;
}

function imgCoversChip(geom, bbox) {
  const [w, s, e, n] = bbox;
  return [[w, s], [w, n], [e, s], [e, n]]
    .every(([x, y]) => imgGeomContains(geom, x, y));
}

async function imgSearchScenes(lat, lon, endDate, windowDays) {
  const start = new Date(endDate.getTime() - windowDays * 864e5);
  const body = {
    collections: [IMG_CFG.collection],
    intersects: {type: "Point", coordinates: [lon, lat]},
    datetime: `${imgIsoDay(start)}T00:00:00Z/${imgIsoDay(endDate)}T23:59:59Z`,
    limit: IMG_CFG.search_limit,
    sortby: [{field: "properties.datetime", direction: "desc"}],
    fields: IMG_CFG.search_fields,
  };
  const resp = await fetch(IMG_CFG.search_url, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body),
  });
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  const data = await resp.json();
  return (data.features || []).map(f => ({
    id: f.id,
    date: String(f.properties.datetime || "").slice(0, 10),
    cloud: f.properties["eo:cloud_cover"],
    platform: f.properties.platform || "",
    geom: f.geometry,
  }));
}

// Scene-level cloud cover describes the whole 110 km granule, not this
// station, so it ranks the strip — it never hides a scene.
function imgPickScenes(all, bbox) {
  const full = all.filter(s => imgCoversChip(s.geom, bbox));
  const clipped = full.length === 0 && all.length > 0;
  const pool = full.length ? full : all;
  const ranked = img.mode === "clearest"
    ? pool.slice().sort((a, b) => (a.cloud == null ? 101 : a.cloud)
                               - (b.cloud == null ? 101 : b.cloud))
    : pool;   // the search already returns newest-first
  return {scenes: ranked.slice(0, IMG_CFG.max_scenes), clipped};
}

function imgScaleBarKm(extentKm) {
  const steps = [0.1, 0.2, 0.25, 0.5, 1, 2, 2.5, 5, 10];
  let best = steps[0];
  for (const v of steps) if (v <= extentKm / 3) best = v;
  return best;
}

function imgFormatDate(iso) {
  const parts = String(iso).split("-").map(Number);
  if (parts.length !== 3 || parts.some(Number.isNaN)) return iso || "—";
  return `${parts[0]} ${MONTHS[parts[1] - 1]} ${parts[2]}`;
}

function imgCloudLabel(cloud) {
  return cloud == null ? "cloud n/a" : `${Math.round(cloud)}% cloud`;
}

function imgControlsHtml() {
  const renderOpts = Object.entries(IMG_CFG.renders)
    .map(([k, v]) => `<option value="${k}"${k === img.render ? " selected" : ""}>`
                   + `${v.label}</option>`).join("");
  const extentCtl = `<span class="imagery-extent-ctl" `
    + `title="Chip width on the ground">`
    + `<input id="imagery-extent" type="range" min="${IMG_CFG.extent_min_km}" `
    + `max="${IMG_CFG.extent_max_km}" step="${IMG_CFG.extent_step_km}" `
    + `value="${img.extentKm}" aria-label="Chip width in km">`
    + `<span id="imagery-extent-val">${img.extentKm} km</span></span>`;
  const modeOpts = [
    ["recent", `${IMG_CFG.max_scenes} most recent`],
    ["clearest", `${IMG_CFG.max_scenes} least cloudy`],
  ].map(([k, label]) => `<option value="${k}"${k === img.mode ? " selected" : ""}>`
                      + `${label}</option>`).join("");
  return `<div class="imagery-controls">`
    + `<select id="imagery-mode" title="Which scenes to show">${modeOpts}</select>`
    + `<select id="imagery-render" title="Band combination">${renderOpts}</select>`
    + extentCtl
    + `</div>`;
}

function imgShellHtml(bodyHtml) {
  const label = IMG_CFG.collection_label || "Satellite";
  return `<div class="imagery-head">`
    + `<span class="imagery-title">Context imagery — ${label}</span>`
    + imgControlsHtml()
    + `</div>${bodyHtml}`
    + `<div class="imagery-credit">`
    + `<a href="${IMG_CFG.credit_url}" target="_blank" rel="noopener noreferrer">`
    + `${IMG_CFG.credit}</a></div>`;
}

function imgRenderStatus(message) {
  const sec = document.getElementById("imagery-section");
  sec.classList.remove("imagery-empty");
  sec.innerHTML = imgShellHtml(
    `<div class="imagery-frame" style="height:120px">`
    + `<div class="imagery-status">${message}</div></div>`
  );
  imgBindControls();
}

function imgRenderScenes(pick, note) {
  const sec = document.getElementById("imagery-section");
  const s = SD[img.code];
  if (!s) return;
  sec.classList.remove("imagery-empty");

  if (!pick.scenes.length) {
    sec.innerHTML = imgShellHtml(
      `<div class="imagery-frame" style="height:110px"><div class="imagery-status">`
      + `No ${IMG_CFG.collection_label} acquisitions found for this location `
      + `on or before ${imgFormatDate(imgIsoDay(imgEndDate()))}.`
      + `</div></div>`
    );
    imgBindControls();
    return;
  }

  const bbox = imgChipBbox(s.lat, s.lon, img.extentKm, IMG_CFG.chip_aspect);
  const idx = Math.min(img.selected, pick.scenes.length - 1);
  const scene = pick.scenes[idx];
  const barKm = imgScaleBarKm(img.extentKm);
  const barPct = (barKm / img.extentKm) * 100;
  const barLabel = barKm < 1 ? `${barKm * 1000} m` : `${barKm} km`;

  // In date order the newest scene is often the cloudiest; flag the clearest
  // one in the strip so a usable image is one click away.
  let clearestIdx = -1;
  pick.scenes.forEach((sc, i) => {
    if (sc.cloud == null) return;
    if (clearestIdx < 0 || sc.cloud < pick.scenes[clearestIdx].cloud) clearestIdx = i;
  });
  const flagClearest = img.mode === "recent" && clearestIdx >= 0
    && pick.scenes.length > 1
    && (pick.scenes[clearestIdx].cloud ?? 100) < (pick.scenes[0].cloud ?? 0);

  const strip = pick.scenes.map((sc, i) => {
    const mark = (flagClearest && i === clearestIdx) ? " ★" : "";
    return `<button class="imagery-thumb${i === idx ? " active" : ""}" `
      + `data-idx="${i}" title="${sc.date} · ${sc.platform} · ${imgCloudLabel(sc.cloud)}`
      + `${mark ? " · clearest of these scenes" : ""}">`
      + `<img data-item="${sc.id}" alt="${sc.date} scene" loading="lazy">`
      + `<span class="th-date">${sc.date.slice(5)}${mark}</span>`
      + `<span class="th-cloud">${imgCloudLabel(sc.cloud)}</span></button>`;
  }).join("");

  const daysBack = Math.round(
    (imgEndDate() - new Date(`${scene.date}T00:00:00`)) / 864e5
  );
  const ageStr = Number.isFinite(daysBack) && daysBack > 0
    ? ` (${daysBack} day${daysBack === 1 ? "" : "s"} before the selected date)`
    : "";

  sec.innerHTML = imgShellHtml(
    // aspect-ratio reserves the right space while the chip loads, so the
    // caption below it does not jump when the image lands.
    `<div class="imagery-frame is-loading" id="imagery-frame" `
    + `style="aspect-ratio:${IMG_CFG.chip_aspect}">`
    + `<img id="imagery-chip" `
    + `alt="${IMG_CFG.collection_label} chip for ${s.name} on ${scene.date}">`
    + `<div class="imagery-status" id="imagery-chip-status">Loading imagery…</div>`
    + `<div class="imagery-marker"></div>`
    + `<div class="imagery-scalebar" style="width:${barPct.toFixed(1)}%">`
    + `<span>${barLabel}</span></div>`
    + `</div>`
    + `<div class="imagery-caption"><b>${imgFormatDate(scene.date)}</b>${ageStr}`
    + ` · ${scene.platform || IMG_CFG.collection_label} · ${imgCloudLabel(scene.cloud)}`
    + ` · <a id="imagery-hires" href="#" `
    + `target="_blank" rel="noopener noreferrer">larger ↗</a>`
    + ` · <a href="${IMG_CFG.item_url}/${encodeURIComponent(scene.id)}" `
    + `target="_blank" rel="noopener noreferrer">scene metadata ↗</a>`
    + `<br><span style="font-size:11px;color:#555">Ring marks the station; `
    + `chip is ${img.extentKm} km across. Cloud % is for the whole scene, `
    + `not this chip.${flagClearest ? " ★ marks the clearest scene below." : ""}`
    + `</span></div>`
    + (note ? `<div class="imagery-note">${note}</div>` : "")
    + `<div class="imagery-strip">${strip}</div>`
  );

  const chip = document.getElementById("imagery-chip");
  const frame = document.getElementById("imagery-frame");
  const status = document.getElementById("imagery-chip-status");
  chip.addEventListener("load", () => {
    frame.classList.remove("is-loading");
    if (status) status.remove();
    frame.style.aspectRatio = "auto";   // let the real chip set the height
    // A 1 km chip is only ~100 px of real data. Smooth upscaling turns that
    // into mush; nearest-neighbour keeps the 10 m pixels legible.
    chip.style.imageRendering =
      chip.naturalWidth && chip.naturalWidth < chip.clientWidth ? "pixelated" : "auto";
  });
  chip.addEventListener("error", () => {
    frame.classList.remove("is-loading");
    chip.style.display = "none";
    if (status) status.textContent = "This scene could not be rendered.";
  });

  // Stretch first, then paint: the chip URL carries the rescale, so the
  // sources cannot be set until the chip's own percentiles come back. The
  // strip shares the selected scene's stretch rather than firing six more
  // stats calls.
  const token = img.token;
  imgStretchFor(scene.id, bbox).then(rescale => {
    if (token !== img.token || !document.body.contains(chip)) return;
    chip.src = imgChipUrl(scene.id, bbox, IMG_CFG.chip_max_size, rescale);
    const hires = document.getElementById("imagery-hires");
    if (hires) {
      hires.href = imgChipUrl(scene.id, bbox, IMG_CFG.chip_hires_max_size, rescale);
    }
    const stripRescale = imgLoosenStretch(rescale, IMG_CFG.thumb_stretch_factor);
    sec.querySelectorAll(".imagery-thumb img").forEach(el => {
      el.src = imgChipUrl(el.dataset.item, bbox, IMG_CFG.thumb_max_size,
                          el.dataset.item === scene.id ? rescale : stripRescale);
    });
  });

  sec.querySelectorAll(".imagery-thumb").forEach(btn => {
    btn.addEventListener("click", () => {
      img.selected = Number(btn.dataset.idx);
      imgRenderScenes(pick, note);
    });
  });
  imgBindControls();
}

function imgBindControls() {
  const modeSel = document.getElementById("imagery-mode");
  const renderSel = document.getElementById("imagery-render");
  const extentSel = document.getElementById("imagery-extent");
  if (modeSel) modeSel.addEventListener("change", e => {
    img.mode = e.target.value;
    img.selected = 0;
    loadImagery(img.code);
  });
  if (renderSel) renderSel.addEventListener("change", e => {
    img.render = e.target.value;
    loadImagery(img.code);
  });
  const extentVal = document.getElementById("imagery-extent-val");
  if (extentSel) {
    // Live label while dragging, but only re-render on release — otherwise
    // every pixel of slider travel would fire a stats call and seven renders.
    extentSel.addEventListener("input", e => {
      if (extentVal) extentVal.textContent = `${Number(e.target.value)} km`;
    });
    extentSel.addEventListener("change", e => {
      const km = Number(e.target.value);
      if (km === img.extentKm) return;
      img.extentKm = km;
      img.selected = 0;
      loadImagery(img.code);
    });
  }
}

function imgClear() {
  img.token += 1;         // orphan any search still in flight
  img.code = null;
  img.sig = null;
  img.selected = 0;
  const sec = document.getElementById("imagery-section");
  sec.classList.add("imagery-empty");
  sec.innerHTML = "";
}

async function loadImagery(code) {
  if (!IMG_CFG.enabled || !SD[code]) return;
  const s = SD[code];
  const endDate = imgEndDate();

  // onMarkerClick re-runs on every variable/reference change too; only redraw
  // when something imagery actually depends on moved.
  const sig = `${code}|${imgIsoDay(endDate)}|${img.mode}|${img.render}`
            + `|${img.extentKm}`;
  if (sig === img.sig && document.getElementById("imagery-chip")) return;
  img.sig = sig;

  const token = ++img.token;
  img.code = code;

  const windowDays = img.mode === "clearest"
    ? IMG_CFG.clearest_window_days
    : IMG_CFG.recent_window_days;
  const key = `${code}|${imgIsoDay(endDate)}|${windowDays}`;

  let entry = imgSearchCache[key];
  if (!entry) {
    imgRenderStatus(`Searching ${IMG_CFG.collection_label} scenes…`);
    try {
      let all = await imgSearchScenes(s.lat, s.lon, endDate, windowDays);
      let widenedDays = 0;
      if (!all.length) {
        widenedDays = IMG_CFG.empty_window_days;
        all = await imgSearchScenes(s.lat, s.lon, endDate, widenedDays);
      }
      entry = {all, windowDays, widenedDays};
      imgSearchCache[key] = entry;
    } catch (e) {
      if (token !== img.token) return;
      imgRenderStatus(
        `Context imagery is unavailable right now (${e.message}). `
        + `Everything else on this panel is unaffected.`
      );
      return;
    }
  }
  if (token !== img.token) return;

  const bbox = imgChipBbox(s.lat, s.lon, img.extentKm, IMG_CFG.chip_aspect);
  const pick = imgPickScenes(entry.all, bbox);
  const notes = [];
  if (entry.widenedDays) {
    notes.push(
      `No acquisitions in the ${entry.windowDays} days before the selected `
      + `date — searched back ${entry.widenedDays} days instead `
      + `(polar night and long cloudy spells both do this).`
    );
  }
  if (pick.clipped) {
    notes.push(
      `No single granule covers a ${img.extentKm} km chip here, so part of `
      + `the image may be blank — a narrower chip usually fills in.`
    );
  }
  imgRenderScenes(pick, notes.join(" "));
}

// ─── Control event handlers ────────────────────────────────────────────────────
document.getElementById("sel-basemap").addEventListener("change", e => {
  Object.values(BASEMAPS).forEach(l => map.removeLayer(l));
  BASEMAPS[e.target.value].addTo(map);
  st.basemap = e.target.value;
  track("map_basemap_change", {basemap: e.target.value});
  scheduleUrlUpdate();
});

function syncVarButtons() {
  for (const b of document.querySelectorAll(".var-btn")) {
    const on = b.dataset.var === st.variable;
    b.classList.toggle("active", on);
    b.setAttribute("aria-pressed", String(on));
  }
}

for (const b of document.querySelectorAll(".var-btn")) {
  b.addEventListener("click", () => {
    if (b.dataset.var === st.variable) return;
    st.variable = b.dataset.var;
    // An open station's chart follows the map variable.
    st.chartVar = st.variable;
    track("map_layer_change", {layer: st.variable});
    syncVarButtons();
    updateTitle();
    updateSliderTrackColor();
    recolorAll();
    // Also update popup stats if open
    if (st.selectedCode) onMarkerClick(st.selectedCode);
  });
}

document.getElementById("sel-ref").addEventListener("change", e => {
  st.ref = e.target.value;
  track("map_reference_change", {reference: e.target.value});
  updateTitle();
  updateSliderTrackColor();
  recolorAll();
  if (st.selectedCode) onMarkerClick(st.selectedCode);
});

document.getElementById("sel-date").addEventListener("change", e => {
  st.dowy = clampedSliderValue(e.target);
  track("map_time_change", {control: "slider"});
  updateTitle();
  updateSnapToCurrentButton();
  recolorAll();
  if (st.selectedCode) onMarkerClick(st.selectedCode);
});

document.getElementById("sel-date").addEventListener("input", e => {
  const val = clampedSliderValue(e.target);
  updateDatePreviewLabel(val);
  st.dowy = val;
  updateSnapToCurrentButton();
  if (sliderDragFrame) cancelAnimationFrame(sliderDragFrame);
  sliderDragFrame = requestAnimationFrame(() => {
    updateTitle();
    recolorAll();
  });
});

document.getElementById("close-btn").addEventListener("click", () => {
  document.getElementById("station-panel").classList.remove("visible");
  st.selectedCode = null;
  imgClear();
  recolorAll();
  sheetUI.stationChanged();
});

for (const [id, v] of [["chart-btn-wteq", "WTEQ"], ["chart-btn-snwd", "SNWD"]]) {
  document.getElementById(id).addEventListener("click", () => {
    st.chartVar = v;
    track("chart_variable_change", {variable: v});
    if (st.selectedCode) loadChart(st.selectedCode, v);
    else updateChartButtons(null);
    scheduleUrlUpdate();
  });
}

// ─── Network legend (interactive filter) ─────────────────────────────────────
function initNetworkFilter() {
  const container = document.getElementById("network-legend-rows");
  const netOrder = [
    "SNTL","SNTLT","MSNT","MPRC","SNOW","SCAN","COOP","CCSS","BCSS",
    "NVE","YSS","YKEC"
  ];
  const available = MAP_META.available_networks;

  // One legend row per network, or per group (NET_GROUPS) of networks.
  const members = {};
  for (const net of available) {
    const key = NET_GROUP_OF[net] || net;
    (members[key] = members[key] || []).push(net);
  }

  // Count stations per legend row from SD
  const netCounts = {};
  // Stations drawn by default: historical ones are counted on their toggle.
  for (const s of Object.values(SD)) {
    const key = NET_GROUP_OF[s.net] || s.net;
    if (s.rec) netCounts[key] = (netCounts[key] || 0) + 1;
  }

  // Sort by netOrder first, then alphabetically
  const sorted = Object.keys(members).sort((a, b) => {
    const ia = netOrder.indexOf(a), ib = netOrder.indexOf(b);
    if (ia !== -1 && ib !== -1) return ia - ib;
    if (ia !== -1) return -1;
    if (ib !== -1) return 1;
    return a.localeCompare(b);
  });

  for (const net of sorted) {
    const shapeSvg = NET_SHAPES[net]
      || '<circle cx="6" cy="6" r="5" fill="#666" stroke="#fff" stroke-width="0.5"/>';
    const label = NET_GROUP_LABELS[net] || NET_LABELS[net] || net;
    const count = netCounts[net] || 0;
    const nets = members[net];
    const isOn = () => nets.some(n => st.visibleNetworks.has(n));

    const row = document.createElement("div");
    row.className = "nlrow" + (isOn() ? "" : " net-off");
    row.dataset.net = net;
    row.innerHTML = `<div class="nshape"><svg width="12" height="12">${shapeSvg}</svg></div>`
      + `<span class="net-label">${label}</span>`
      + `<span class="net-count">(${count})</span>`;
    row.addEventListener("click", () => {
      const on = isOn();
      for (const n of nets) {
        if (on) st.visibleNetworks.delete(n);
        else st.visibleNetworks.add(n);
      }
      row.classList.toggle("net-off", on);
      track("network_filter", {network: net, visible: !on});
      recolorAll();
    });
    container.appendChild(row);
  }

  // The legends sit inside the map container: without this, two quick
  // clicks on a row reach the map as a double-click and zoom it in, and the
  // wheel over a scrolling legend zooms the map.
  const stack = document.getElementById("legend-stack");
  L.DomEvent.disableClickPropagation(stack);
  L.DomEvent.disableScrollPropagation(stack);
}

function initCameraLegendNote() {
  const nCam = Object.values(SD).filter(s => s.cam).length
    + PD.filter(s => s.cam).length;
  if (!nCam) return;
  const el = document.getElementById("cam-legend-note");
  el.innerHTML = `<span style="display:inline-block;width:12px;height:10px">${CAM_GLYPH}</span>`
    + `<span>Live camera (${nCam})</span>`;
  el.style.display = "flex";
}

// ─── Shareable view (URL state) ───────────────────────────────────────────────
// The view lives in the URL hash, so a link reopens the same map:
//   ll=<lat>,<lon>  z=<zoom>     map centre and zoom (omitted at the default)
//   bm=esri_sat|esri_topo        basemap (omitted for esri_light)
//   var=SNWD                     map variable (omitted for WTEQ)
//   ref=n9120|n8110|n7100        reference period (omitted for por)
//   date=YYYY-MM-DD              selected date (omitted on the current day,
//                                so a link without it follows today)
//   hide=NET,NET                 networks switched off in the legend
//   hist=1  pobs=1               historical / periodic overlays switched on
//   station=<code>  chart=SNWD   open station panel and its chart variable
//                                (chart= only when it differs from var)
// Missing or invalid values fall back to the defaults, so a bare URL is the
// default map. Unknown parameters are left in place.
//
// The hash, not the query string: GA4's enhanced measurement logs a page_view
// for every history.replaceState that changes the query, but not for a
// hash-only change, so every map move would otherwise count as a page view
// (here and on the wrapper page, which mirrors this URL). Links made before
// the move carried these keys in the query string; they are still read, and
// moved into the hash on load (migrateLegacyQuery).
const URL_KEYS = ["ll", "z", "bm", "var", "ref", "date", "hide", "hist", "pobs", "station", "chart"];

function isoDate(d) {
  const pad = n => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

function hasViewKeys(params) {
  return URL_KEYS.some(k => params.has(k));
}

function hashParams() {
  return new URLSearchParams(location.hash.replace(/^#/, ""));
}

// Commas are legal in a query string and a fragment; keep ll= and hide= readable.
function paramString(params) {
  return params.toString().replace(/%2C/gi, ",");
}

function urlWith(search, hash) {
  return location.pathname + (search ? `?${search}` : "") + (hash ? `#${hash}` : "");
}

// The view keys from the hash or, for an older link, from the query string.
function viewParams() {
  const h = hashParams();
  if (hasViewKeys(h)) return h;
  return new URLSearchParams(location.search);
}

// An older link's view keys move from the query string into the hash, in one
// replaceState; other query parameters (utm_* and the like) stay where they are.
function migrateLegacyQuery() {
  const q = new URLSearchParams(location.search);
  if (!hasViewKeys(q)) return;
  const h = hashParams();
  if (!hasViewKeys(h)) URL_KEYS.forEach(k => { if (q.has(k)) h.set(k, q.get(k)); });
  URL_KEYS.forEach(k => q.delete(k));
  history.replaceState(history.state, "", urlWith(paramString(q), paramString(h)));
}

function readUrlState() {
  const p = viewParams();
  const u = {};
  const ll = (p.get("ll") || "").split(",").map(Number);
  if (ll.length === 2 && ll.every(Number.isFinite) && Math.abs(ll[0]) <= 90) u.center = ll;
  const z = parseFloat(p.get("z"));
  if (Number.isFinite(z)) u.zoom = Math.min(map.getMaxZoom(), Math.max(map.getMinZoom(), z));
  if (BASEMAPS[p.get("bm")]) u.basemap = p.get("bm");
  if (["WTEQ", "SNWD"].includes(p.get("var"))) u.variable = p.get("var");
  if (["WTEQ", "SNWD"].includes(p.get("chart"))) u.chartVar = p.get("chart");
  const refs = Array.from(document.getElementById("sel-ref").options, o => o.value);
  if (refs.includes(p.get("ref"))) u.ref = p.get("ref");
  const m = /^([0-9]{4})-([0-9]{2})-([0-9]{2})$/.exec(p.get("date") || "");
  if (m) {
    const {wy, dowy} = dateToDowyWy(new Date(+m[1], +m[2] - 1, +m[3]));
    const offered = [MAP_META.current_wy, ...(MAP_META.past_wys || [])];
    if (offered.includes(wy) && dowy >= 1 && dowy <= maxSelectableDowy(wy)) {
      u.wy = wy;
      u.dowy = dowy;
    }
  }
  if (p.has("hide")) u.hide = p.get("hide").split(",").filter(Boolean);
  u.hist = p.get("hist") === "1";
  u.pobs = p.get("pobs") === "1";
  if (SD[p.get("station")]) u.station = p.get("station");
  return u;
}

// Before the controls and markers are built: plain settings only.
function applyUrlStateEarly(u) {
  if (u.variable) st.variable = u.variable;
  if (u.ref) st.ref = u.ref;
  st.chartVar = u.chartVar || st.variable;
  syncVarButtons();
  document.getElementById("sel-ref").value = st.ref;
  if (u.basemap) {
    Object.values(BASEMAPS).forEach(l => map.removeLayer(l));
    BASEMAPS[u.basemap].addTo(map);
    st.basemap = u.basemap;
    document.getElementById("sel-basemap").value = u.basemap;
  }
  for (const net of u.hide || []) st.visibleNetworks.delete(net);
  if (u.wy === MAP_META.current_wy) st.dowy = u.dowy;
  if (u.center) map.setView(u.center, u.zoom ?? map.getZoom(), {animate: false});
  else if (u.zoom !== undefined) map.setZoom(u.zoom, {animate: false});
}

// After the markers and layer control exist: overlays, a past water year
// (fetched), then the station panel.
async function applyUrlStateLate(u) {
  if (u.hist) map.addLayer(historicalLayer);
  if (u.pobs) map.addLayer(periodicLayer);
  if (u.wy && u.wy !== MAP_META.current_wy) {
    const dowyBefore = st.dowy;
    st.dowy = u.dowy;
    await selectWaterYear(u.wy);
    if (st.wy !== u.wy) st.dowy = dowyBefore;  // that year failed to load
  }
  if (u.station) onMarkerClick(u.station, {keepChartVar: true});
}

function postMapState() {
  if (window.parent === window) return;
  try {
    window.parent.postMessage(
      {type: "egagli-map-state", search: location.search, hash: location.hash},
      SHARE_ORIGIN
    );
  } catch (e) {}
}

function writeUrlNow() {
  clearTimeout(urlUpdateTimer);
  if (urlRestoring) return;
  const p = hashParams();
  URL_KEYS.forEach(k => p.delete(k));
  const c = map.getCenter().wrap();
  const z = Math.round(map.getZoom() * 100) / 100;
  const ll = `${c.lat.toFixed(4)},${c.lng.toFixed(4)}`;
  const llDefault = `${DEFAULT_CENTER[0].toFixed(4)},${DEFAULT_CENTER[1].toFixed(4)}`;
  if (ll !== llDefault || z !== DEFAULT_ZOOM) {
    p.set("ll", ll);
    p.set("z", String(z));
  }
  if (st.basemap !== "esri_light") p.set("bm", st.basemap);
  if (st.variable !== "WTEQ") p.set("var", st.variable);
  if (st.ref !== "por") p.set("ref", st.ref);
  if (!isCurrentDay()) p.set("date", isoDate(dowyToDate(st.dowy, st.wy)));
  const hidden = MAP_META.available_networks.filter(n => !st.visibleNetworks.has(n));
  if (hidden.length) p.set("hide", hidden.join(","));
  if (st.showHistorical) p.set("hist", "1");
  if (map.hasLayer(periodicLayer)) p.set("pobs", "1");
  if (st.selectedCode) {
    p.set("station", st.selectedCode);
    if (st.chartVar !== st.variable) p.set("chart", st.chartVar);
  }
  // Only the hash changes here (see "Shareable view" for why).
  const next = urlWith(location.search.slice(1), paramString(p));
  if (next !== location.pathname + location.search + location.hash) {
    history.replaceState(history.state, "", next);
    document.getElementById("share-url").hidden = true;  // a shown link is now stale
  }
  postMapState();
}

// Debounced: map moves and slider drags fire many times a second.
function scheduleUrlUpdate() {
  if (urlRestoring) return;
  clearTimeout(urlUpdateTimer);
  urlUpdateTimer = setTimeout(writeUrlNow, 300);
}

let shareResetTimer = null;
document.getElementById("share-view").addEventListener("click", async () => {
  writeUrlNow();  // flush a pending update so the link matches the screen
  const url = SHARE_BASE + location.search + location.hash;
  const btn = document.getElementById("share-view");
  const field = document.getElementById("share-url");
  try {
    await navigator.clipboard.writeText(url);
    field.hidden = true;
    btn.textContent = "Link copied";
    clearTimeout(shareResetTimer);
    shareResetTimer = setTimeout(() => { btn.textContent = "Share this view"; }, 2000);
    track("share_view", {result: "copied"});
  } catch (e) {
    // No clipboard access (permissions, insecure context, old browser):
    // show the link selected so it can be copied by hand.
    field.value = url;
    field.hidden = false;
    field.focus();
    field.select();
    track("share_view", {result: "manual"});
  }
});
document.getElementById("share-url").addEventListener("focus", e => e.target.select());

// ─── Phone / tablet sheet ────────────────────────────────────────────────────
// Below 1024 px, or on a short touch screen, the top bar, legends, overlay
// toggles and station panel move into one sheet over a full-bleed map, with
// three heights: peek (title, date, slider, compact legend), half and full.
// A phone gets a sheet on the bottom edge (moved with transform); a tablet a
// floating card at most 600 px wide; a landscape phone a card docked on the
// left. Everything moves back when the query stops matching, so desktop
// keeps its own layout. Sheet state is transient UI and stays out of the URL.
const sheetUI = (() => {
  const MQ = matchMedia("(max-width: 1023px), (pointer: coarse) and (max-height: 520px)");
  const DOCK = matchMedia("(pointer: coarse) and (max-height: 520px) and (orientation: landscape)");
  const WIDE = matchMedia("(min-width: 721px)");
  const ORDER = ["peek", "half", "full"];
  const $ = id => document.getElementById(id);
  const root = document.documentElement;
  const moved = [];
  const api = {on: false};
  let sheet, top, body, header, state = "peek", stationMode = false, visible = 0;
  let pad = {left: 0, bottom: 0};

  // Remember where each moved node came from, so teardown can put it back.
  function move(el, dest, before) {
    if (!el || el.parentNode === dest) return;
    moved.push([el, el.parentNode, el.nextSibling]);
    dest.insertBefore(el, before || null);
  }

  // ── Geometry ──
  const docked = () => DOCK.matches;
  const gap = () => (docked() || WIDE.matches ? 12 : 0);  // cards float 12 px clear
  const cardMode = () => gap() > 0;
  const area = () => $("main-area").clientHeight;
  const fullH = () => (docked() ? area() - 24 : Math.round(area() * 0.88) - gap());
  const peekH = () => Math.min(140, Math.ceil(top.offsetHeight));
  function stateH(s) {
    if (s === "peek") return peekH();
    if (docked() || s === "full") return fullH();
    return Math.max(peekH(), Math.round(area() * 0.5) - gap());
  }
  // A card changes height (keeps its bottom gap and corners); the edge sheet
  // keeps its full height and slides, which is cheaper to animate.
  function apply(px, animate) {
    sheet.classList.toggle("m-dragging", !animate);
    sheet.classList.toggle("m-card", cardMode());
    if (cardMode()) {
      sheet.style.height = px + "px";
      sheet.style.transform = "";
    } else {
      sheet.style.height = fullH() + "px";
      sheet.style.transform = `translateY(${Math.max(0, fullH() - px)}px)`;
    }
    visible = px;
    root.style.setProperty("--m-vis", (docked() ? 0 : px + gap()) + "px");
  }
  function settle() {
    // What is below the visible part of a slid sheet must stay scrollable-to.
    body.style.paddingBottom = (cardMode() ? 16 : fullH() - visible + 16) + "px";
    updateMapPadding();
    resizeChart();
  }
  function labels() {
    const collapse = state === "full" || (docked() && state !== "peek");
    const t = stationMode ? $("m-st-name").textContent : $("map-title-main").textContent;
    header.setAttribute("aria-expanded", String(state !== "peek"));
    header.setAttribute("aria-label", `${t}. ${collapse ? "Collapse" : "Expand"} panel`);
    header.dataset.dir = collapse ? "down" : "up";
  }
  let settleTimer = null;
  function setState(s, animate = true) {
    state = s;
    sheet.dataset.state = s;
    labels();
    apply(stateH(s), animate);
    clearTimeout(settleTimer);
    settleTimer = setTimeout(() => {
      settle();
      if (stationMode) revealSelected();
    }, animate ? 240 : 0);
  }
  function cycle() {
    if (docked()) setState(state === "peek" ? "full" : "peek");
    else setState(ORDER[(ORDER.indexOf(state) + 1) % 3]);
  }

  // ── Map padding: Leaflet has none, so popups autopan clear of the sheet and
  // an opened station is panned into the part of the map that shows. ──
  function updateMapPadding() {
    pad = docked() && state !== "peek"
      ? {left: sheet.offsetWidth + 12, bottom: 0}
      : {left: 0, bottom: visible + gap()};
    const P = L.Popup.prototype.options;
    P.autoPanPaddingTopLeft = L.point(pad.left + 12, 12);
    P.autoPanPaddingBottomRight = L.point(12, pad.bottom + 12);
    map.invalidateSize({pan: false});
  }
  function revealSelected() {
    const m = leafletMarkers[st.selectedCode];
    if (!m) return;
    m.closeTooltip();  // a tap leaves the hover tooltip open
    const sz = map.getSize(), p = map.latLngToContainerPoint(m.getLatLng());
    const x0 = pad.left, y1 = sz.y - pad.bottom;
    if (p.x > x0 + 24 && p.x < sz.x - 24 && p.y > 60 && p.y < y1 - 24) return;
    map.panBy([p.x - (x0 + (sz.x - x0) / 2), p.y - Math.max(70, y1 * 0.45)]);
  }

  // ── Compact legend, built from the full legend's rows ──
  function buildLegendRow() {
    const rows = [...document.querySelectorAll("#legend .legend-row")];
    const short = ["<50", "50+", "70+", "90+", "110+", "130+", ">150"];
    const wrap = document.createElement("div");
    wrap.id = "m-legend";
    wrap.setAttribute("role", "img");
    wrap.setAttribute("aria-label",
      "Colour: percent of normal. " + rows.map(r => r.textContent.trim()).join("; "));
    const dot = r => r.querySelector(".legend-dot").style.background;
    const bar = rows.slice(0, 7).map((r, i) =>
      `<span style="background:${dot(r)};color:${luminance(dot(r)) > 0.4 ? "#111" : "#fff"}">${short[i]}</span>`
    ).join("");
    const chips = rows.slice(7).map(r =>
      `<span class="m-chip"><i style="background:${dot(r)}"></i>${r.textContent.includes("0 cm") ? "0 cm" : "no data"}</span>`
    ).join("");
    wrap.innerHTML = `<span class="m-unit" aria-hidden="true">%</span>`
      + `<div class="m-bar" aria-hidden="true">${bar}</div><span aria-hidden="true">${chips}</span>`;
    return wrap;
  }
  function luminance(css) {
    const c = (css.match(/[0-9]+/g) || [0, 0, 0]).slice(0, 3).map(v => {
      v /= 255;
      return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
  }
  function section(title, id) {
    const s = document.createElement("section");
    s.className = "m-sec";
    if (id) s.id = id;
    if (title) s.innerHTML = `<h3 class="m-sec-h">${title}</h3>`;
    return s;
  }

  // ── Station chart on touch ──
  // 400 px, or less on a short landscape screen so the plot fits the sheet.
  const chartH = () => Math.max(260, Math.min(400, (docked() ? fullH() : Math.round(area() * 0.88)) - 130));
  function resizeChart() {
    const cd = $("chart-div");
    if (!cd || !cd._fullLayout || !cd.offsetWidth) return;
    // Explicit width: Plotly's autosize keeps the old width once height is relaid.
    if (cd._fullLayout.width !== cd.clientWidth || cd._fullLayout.height !== chartH()) {
      Plotly.relayout(cd, {width: cd.clientWidth, height: chartH()});
    }
  }
  // No zoom box (a drag scrubs or scrolls), fixed axes, fonts of 12 px and up,
  // and a title cut to the reference line: the station name is in the sheet
  // header and the variable on the buttons.
  api.chartLayout = layout => Object.assign(layout, {
    dragmode: false,
    xaxis: Object.assign({}, layout.xaxis, {fixedrange: true, tickfont: {size: 12}}),
    yaxis: Object.assign({}, layout.yaxis, {fixedrange: true, tickfont: {size: 12}}),
    legend: Object.assign({}, layout.legend, {font: {size: 12}}),
    hoverlabel: Object.assign({}, layout.hoverlabel, {font: {size: 13, color: "#111"}}),
    title: {text: String(layout.title.text).split("<br>").pop(), font: {size: 12, color: "#444"}},
    margin: Object.assign({}, layout.margin, {l: 46, r: 12, t: 34}),
    height: chartH(),
  });
  api.chartConfig = {scrollZoom: false, doubleClick: false};
  // A horizontal drag scrubs the hover line; a vertical one scrolls the sheet
  // (touch-action: pan-y). A tap keeps the chart's own tap-to-pin readout.
  api.attachChart = cd => {
    // Keep Plotly's label (anchored at the median) and the pinned readout
    // inside the visible part of the sheet. Plotly redraws labels after a
    // restyle, so watch the layers rather than the hover event.
    const visibleBox = () => {
      const c = cd.getBoundingClientRect(), b = body.getBoundingClientRect();
      return {top: Math.max(c.top, b.top) + 4, bottom: Math.min(c.bottom, b.bottom, innerHeight) - 4};
    };
    const hl = cd.querySelector(".hoverlayer");
    if (hl) new MutationObserver(() => {
      const v = visibleBox();
      hl.querySelectorAll(".hovertext").forEach(g => {
        const r = g.getBoundingClientRect();
        const xy = (g.getAttribute("transform") || "").match(/translate[(]([-0-9.e]+)[ ,]+([-0-9.e]+)[)]/);
        if (r.bottom <= v.bottom || !xy) return;
        const dy = Math.max(v.bottom - r.bottom, v.top - r.top);
        g.setAttribute("transform", `translate(${xy[1]},${+xy[2] + dy})`);
      });
    }).observe(hl, {childList: true});
    const tip = $("chart-frozen-tip");
    if (tip) new MutationObserver(() => {
      if (tip.style.display !== "block") return;
      const r = tip.getBoundingClientRect(), v = visibleBox();
      if (r.bottom <= v.bottom + 1) return;
      const next = `${Math.round(parseFloat(tip.style.top || 0) + Math.max(v.bottom - r.bottom, v.top - r.top))}px`;
      if (next !== tip.style.top) tip.style.top = next;
    }).observe(tip, {attributes: true, attributeFilter: ["style"]});

    if (cd.dataset.touch) return;  // the div outlives each plot; listeners once
    cd.dataset.touch = "1";
    let t0 = null, scrubbing = false, lastT = 0, pending = null, timer = null;
    const xval = clientX => {
      const xa = cd._fullLayout && cd._fullLayout.xaxis;
      if (!xa) return null;
      const x = Math.max(0, Math.min(xa._length, clientX - cd.getBoundingClientRect().left - xa._offset));
      return Math.max(1, Math.min(366, Math.round(xa.p2l(x))));
    };
    // Plotly throttles hover to one call per 50 ms and the chart's hover
    // handler restyles, which drops queued calls: pace them, last one wins.
    const hover = v => {
      lastT = Date.now();
      if (cd._fullLayout && cd._fullLayout.hovermode !== false) Plotly.Fx.hover(cd, {xval: v}, "xy");
    };
    const hoverAt = v => {
      pending = v;
      const wait = 70 - (Date.now() - lastT);
      if (wait <= 0) { clearTimeout(timer); timer = null; hover(v); }
      else if (!timer) timer = setTimeout(() => { timer = null; hover(pending); }, wait);
    };
    // Captured here and kept from Plotly: its own touch handling turns a tap
    // into a click on the previous hover point, so a tap after a scrub would
    // pin and unpin at once. A tap still reaches it as mouse events.
    cd.addEventListener("touchstart", e => {
      e.stopPropagation();
      t0 = e.touches.length === 1 ? {x: e.touches[0].clientX, y: e.touches[0].clientY} : null;
      scrubbing = false;
    }, {passive: true, capture: true});
    cd.addEventListener("touchmove", e => {
      if (!t0 || e.touches.length !== 1) return;
      const dx = e.touches[0].clientX - t0.x, dy = e.touches[0].clientY - t0.y;
      if (!scrubbing && Math.abs(dx) > 8 && Math.abs(dx) > Math.abs(dy) * 1.2) scrubbing = true;
      const v = scrubbing ? xval(e.touches[0].clientX) : null;
      if (v != null) hoverAt(v);
    }, {passive: true, capture: true});
    cd.addEventListener("touchend", () => { t0 = null; scrubbing = false; }, {passive: true, capture: true});
  };
  function clearChartHover() {
    const cd = $("chart-div");
    if (cd && cd._fullLayout) Plotly.Fx.unhover(cd);
  }

  // ── Hooks called by the rest of the page ──
  // Peek line: the date, "today", and the water-year day.
  api.syncTitle = () => {
    if (!api.on) return;
    $("m-date-short").textContent = /^Loading|^Could not/.test($("map-title-sub").textContent)
      ? $("map-title-sub").textContent
      : `${formatDate(dowyToDate(st.dowy, st.wy))}${isCurrentDay() ? " · today" : ""} · WY${st.wy} day ${st.dowy}`;
    labels();
  };
  api.stationChanged = () => {
    if (!api.on) return;
    const on = $("station-panel").classList.contains("visible");
    if (on) {
      $("m-st-name").textContent = SD[st.selectedCode] ? SD[st.selectedCode].name : "Station";
      const m = leafletMarkers[st.selectedCode];
      $("m-st-dot").style.background = (m && m.options.fillColor) || "#888";
    }
    if (on === stationMode) { if (on) revealSelected(); return; }
    stationMode = on;
    sheet.classList.toggle("m-station", on);
    $("m-st-title").hidden = !on;
    $("m-st-close").hidden = !on;
    $("m-legend").hidden = on;
    body.scrollTop = 0;
    clearChartHover();
    setState(on ? (state === "full" ? "full" : "half") : "peek");
  };

  function build() {
    api.on = true;
    root.classList.add("m-on");
    sheet = document.createElement("section");
    sheet.id = "m-sheet";
    sheet.setAttribute("aria-label", "Map panel");
    sheet.innerHTML = `
      <div id="m-top">
        <div id="m-header">
          <div id="m-hzone" role="button" tabindex="0" aria-controls="m-body" aria-expanded="false">
            <span class="m-grip" aria-hidden="true"></span>
            <div id="m-titles">
              <div id="m-st-title" hidden><span id="m-st-dot" aria-hidden="true"></span><span id="m-st-name"></span></div>
              <div id="m-date-short"></div>
            </div>
            <svg class="m-chev" viewBox="0 0 24 24" width="22" height="22" aria-hidden="true"><path d="M6 15l6-6 6 6" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/></svg>
          </div>
          <button id="m-st-close" type="button" hidden aria-label="Close station details"><svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/></svg></button>
        </div>
        <div id="m-peekctl"></div>
      </div>
      <div id="m-body"><div id="m-controls"></div></div>`;
    $("main-area").appendChild(sheet);
    top = $("m-top"); body = $("m-body"); header = $("m-hzone");
    const ctl = $("m-controls");

    move($("map-title-main"), $("m-titles"), $("m-st-title"));
    move($("date-slider-wrap"), $("m-peekctl"));
    $("m-peekctl").appendChild(buildLegendRow());

    const dateSec = section(null, "m-date-sec");
    ctl.appendChild(dateSec);
    move($("map-title-sub"), dateSec);
    const dateRow = document.createElement("div");
    dateRow.className = "m-row";
    dateSec.appendChild(dateRow);
    move($("sel-wy"), dateRow);
    move($("snap-current-day"), dateRow);

    const viewSec = section("Map");
    ctl.appendChild(viewSec);
    move($("top-controls"), viewSec);
    const netSec = section("Networks <small>tap to show or hide</small>");
    ctl.appendChild(netSec);
    move($("network-legend"), netSec);
    const ovSec = section("More stations", "m-overlays");
    ctl.appendChild(ovSec);
    move(document.querySelector(".leaflet-control-layers"), ovSec);
    const legSec = section("Colour legend");
    ctl.appendChild(legSec);
    move($("legend"), legSec);
    const aboutSec = section("About the data");
    ctl.appendChild(aboutSec);
    move($("clock-block"), aboutSec);
    move($("station-panel"), body);

    // Attribution behind an (i) toggle that rides on the sheet.
    const attr = document.querySelector(".leaflet-control-attribution");
    const ib = document.createElement("button");
    ib.id = "m-attr-btn";
    ib.type = "button";
    ib.innerHTML = '<span aria-hidden="true">i</span>';
    ib.setAttribute("aria-label", "Map data attribution");
    ib.setAttribute("aria-expanded", "false");
    attr.parentNode.insertBefore(ib, attr);
    L.DomEvent.disableClickPropagation(ib);
    ib.addEventListener("click", () => ib.setAttribute("aria-expanded", String(attr.classList.toggle("m-open"))));

    $("m-st-close").addEventListener("click", () => $("close-btn").click());
    header.addEventListener("keydown", e => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); cycle(); }
    });
    sheet.addEventListener("keydown", e => {
      if (e.key === "Escape" && state !== "peek") { setState("peek"); header.focus(); }
    });
    // Tap the header to cycle; drag it to resize, snapping (a flick moves one step).
    let drag = null;
    header.addEventListener("pointerdown", e => {
      drag = {y: e.clientY, v: visible, moved: false};
      header.setPointerCapture(e.pointerId);
    });
    header.addEventListener("pointermove", e => {
      if (!drag) return;
      const dy = drag.y - e.clientY;
      if (Math.abs(dy) > 6) drag.moved = true;
      if (drag.moved) apply(Math.max(peekH(), Math.min(stateH("full"), drag.v + dy)), false);
    });
    const end = e => {
      if (!drag) return;
      const d = drag;
      drag = null;
      if (!d.moved) return cycle();
      const opts = docked() ? ["peek", "full"] : ORDER;
      let best = opts.reduce((a, s) => (Math.abs(stateH(s) - visible) < Math.abs(stateH(a) - visible) ? s : a));
      const fling = d.y - e.clientY;
      if (Math.abs(fling) > 40 && best === state) {
        best = opts[Math.max(0, Math.min(opts.length - 1, opts.indexOf(state) + (fling > 0 ? 1 : -1)))];
      }
      setState(best);
    };
    header.addEventListener("pointerup", end);
    header.addEventListener("pointercancel", end);

    api.syncTitle();
    renderDateTicks();
    api.stationChanged();
    if (st.selectedCode && $("chart-div")._fullLayout) loadChart(st.selectedCode, st.chartVar);  // phone chart
    requestAnimationFrame(() => setState(stationMode ? "half" : "peek", false));
  }

  function teardown() {
    api.on = false;
    for (let i = moved.length - 1; i >= 0; i--) {
      const [el, parent, next] = moved[i];
      parent.insertBefore(el, next && next.parentNode === parent ? next : null);
    }
    moved.length = 0;
    $("m-attr-btn").remove();
    document.querySelector(".leaflet-control-attribution").classList.remove("m-open");
    sheet.remove();
    stationMode = false;
    state = "peek";
    root.classList.remove("m-on");
    root.style.removeProperty("--m-vis");
    const P = L.Popup.prototype.options;
    P.autoPanPaddingTopLeft = P.autoPanPaddingBottomRight = null;
    renderDateTicks();
    map.invalidateSize();
    const cd = $("chart-div");
    if (cd && cd._fullLayout && st.selectedCode) loadChart(st.selectedCode, st.chartVar);  // back to the desktop chart
  }

  api.init = () => {
    const sync = () => (MQ.matches ? (api.on || build()) : (api.on && teardown()));
    MQ.addEventListener("change", sync);
    DOCK.addEventListener("change", () => api.on && setState(state === "half" ? "full" : state, false));
    window.addEventListener("resize", () => api.on && setState(state, false));
    new ResizeObserver(resizeChart).observe($("station-panel"));  // chart follows the sheet's width
    map.on("click", () => {
      document.querySelector(".leaflet-control-attribution").classList.remove("m-open");
      if (api.on) clearChartHover();
    });
    sync();
  };
  return api;
})();

// ─── Initialise ───────────────────────────────────────────────────────────────
const urlState = readUrlState();
migrateLegacyQuery();
urlRestoring = true;
applyUrlStateEarly(urlState);
initWyMenu();
initDateSlider();
initCameraLegendNote();
initNetworkFilter();
initMarkers();
initPeriodicMarkers();
updateClockPanel();
setInterval(updateClockPanel, 1000);
updateTitle();
sheetUI.init();
applyUrlStateLate(urlState).finally(() => {
  urlRestoring = false;
  map.on("moveend", scheduleUrlUpdate);
  periodicLayer.on("add remove", scheduleUrlUpdate);
  writeUrlNow();  // normalise the URL and tell an embedding page
});
</script>
</body>
</html>
"""


def build_html(
    map_meta: dict,
    station_data: dict,
    periodic_data: list,
) -> str:
    """Substitute the data payloads and inlined assets into the template.

    The template is authoritative — no post-hoc string surgery on its
    JS (the old metres-era unit patches silently broke when the target
    strings drifted).
    """
    asset_tags = _build_frontend_asset_tags()
    html = _HTML_TEMPLATE.replace(
        "__MAP_META__", json.dumps(map_meta, separators=(",", ":"))
    )
    html = html.replace(
        "__STATION_DATA__",
        json.dumps(station_data, separators=(",", ":")),
    )
    html = html.replace(
        "__PERIODIC_DATA__",
        json.dumps(periodic_data, separators=(",", ":")),
    )
    html = html.replace(
        (
            '<link rel="stylesheet" '
            'href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"/>'
        ),
        asset_tags["leaflet_css"],
    )
    html = html.replace(
        (
            '<script '
            'src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>'
        ),
        asset_tags["leaflet_js"],
    )
    html = html.replace(
        (
            '<script '
            'src="https://cdn.plot.ly/plotly-basic-2.30.0.min.js"></script>'
        ),
        asset_tags["plotly_js"],
    )
    return html


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Generate live SWE map from station CSVs"
    )
    ap.add_argument("--geojson", default=str(GEOJSON_PATH))
    ap.add_argument("--csv-dir", default=str(CSV_DIR))
    ap.add_argument("--charts-dir", default=str(CHARTS_DIR))
    ap.add_argument("--output", default=str(OUTPUT_HTML))
    args = ap.parse_args()

    geojson_path = Path(args.geojson)
    csv_dir = Path(args.csv_dir)
    charts_dir = Path(args.charts_dir)
    output_path = Path(args.output)

    if not geojson_path.exists():
        logger.error(f"GeoJSON not found: {geojson_path}")
        sys.exit(1)
    if not csv_dir.exists():
        logger.error(f"CSV dir not found: {csv_dir}")
        sys.exit(1)

    charts_dir.mkdir(parents=True, exist_ok=True)
    for p in charts_dir.glob("*.json"):
        p.unlink()

    with geojson_path.open(encoding="utf-8") as f:
        inventory = json.load(f)
    features = inventory.get("features", [])
    logger.info(f"Loaded {len(features)} stations from GeoJSON")

    # The map charts exactly the probe-verified daily-or-better stations;
    # every other point observation goes on the periodic toggle layer
    # (DESIGN.md §8).
    meta_by_code: dict = {}
    periodic_data: list = []
    for feat in features:
        props = feat.get("properties", {})
        code = str(props.get("code") or "")
        lat, lon = props.get("latitude"), props.get("longitude")
        if not code or lat is None or lon is None:
            continue
        if props.get("daily_or_better"):
            meta_by_code[code] = {
                "lat": float(lat),
                "lon": float(lon),
                "name": _clean_meta_text(props.get("name")) or code,
                "network_code": _clean_meta_text(props.get("network_code")),
                "state": _clean_meta_text(props.get("state")),
                "elevation": props.get("elevation_m"),
                "operator": _clean_meta_text(props.get("operator")),
                "client": _clean_meta_text(props.get("client")),
                "data_provider": _clean_meta_text(
                    props.get("data_provider")
                ),
                "data_variables": props.get("data_variables") or [],
                "station_url": _clean_meta_text(props.get("station_url")),
                "station_image_url": _clean_meta_text(
                    props.get("station_image_url")
                ),
                "station_camera_url": _clean_meta_text(
                    props.get("station_camera_url")
                ),
                "daily_provenance": _clean_meta_text(
                    props.get("daily_provenance")
                ),
                "possible_duplicates": props.get("possible_duplicates"),
                "latest_record_date": _clean_meta_text(
                    props.get("latest_record_date")
                ),
                "csv_refreshed_at_utc": _clean_meta_text(
                    props.get("csv_refreshed_at_utc")
                ),
                "metadata_fetched_at": _clean_meta_text(
                    props.get("metadata_fetched_at")
                ),
                "missing_upstream_since": _clean_meta_text(
                    props.get("missing_upstream_since")
                ),
            }
        else:
            periodic_data.append({
                "code": code,
                "lat": round(float(lat), 5),
                "lon": round(float(lon), 5),
                "name": _clean_meta_text(props.get("name")) or code,
                "net": _clean_meta_text(props.get("network_code")),
                "cli": _clean_meta_text(props.get("client")),
                "op": _clean_meta_text(props.get("operator")),
                "dp": _clean_meta_text(props.get("data_provider")),
                "gone": _clean_meta_text(props.get("missing_upstream_since")),
                "url": _clean_meta_text(props.get("station_url")),
                "cam": _clean_meta_text(props.get("station_camera_url")),
                "vars": _vars_by_interval(props.get("data_variables")),
                "dups": props.get("possible_duplicates") or [],
            })
    logger.info(
        f"{len(meta_by_code)} daily-or-better stations, "
        f"{len(periodic_data)} periodic/non-daily sites"
    )

    now = datetime.now(timezone.utc)
    today_ts = pd.Timestamp(now.date())
    # MAP_META carries the northern water year: the page's date control
    # runs from its 1 October to today, and each station converts the
    # chosen calendar date to its own hemisphere's water year.
    today_dowy = int(day_of_water_year(today_ts))
    current_wy = int(water_year(today_ts))

    logger.info(
        f"Today: {today_ts.date()}, DOWY {today_dowy}, WY{current_wy} (n. hemisphere); "
        f"DOWY {int(day_of_water_year(today_ts, 'southern'))}, "
        f"WY{int(water_year(today_ts, 'southern'))} (s. hemisphere)"
    )

    # A station is drawn by default only with daily data since the start of
    # the earliest water year the page offers (1 October, N_PAST_WYS years
    # before the current one: at least two years back).
    recent_cutoff = water_year_start(today_ts) - pd.DateOffset(years=N_PAST_WYS)
    past_files: dict[str, dict] = {}

    station_codes = sorted(meta_by_code.keys())
    logger.info(f"Processing {len(station_codes)} stations...")

    station_data: dict = {}
    processed = 0
    failed = 0

    for i, code in enumerate(station_codes, 1):
        meta = meta_by_code[code]
        csv_path = csv_dir / f"{code}.csv"
        result = process_station_from_csv(
            code=code,
            csv_path=csv_path,
            meta=meta,
            today=today_ts,
            recent_cutoff=recent_cutoff,
        )
        if result is not None:
            for nwy, block in result.pop("_past", {}).items():
                past_files.setdefault(nwy, {})[code] = block
            chart_payload = result.pop("_chart", None)
            if chart_payload is not None:
                (charts_dir / f"{code}.json").write_text(
                    json.dumps(chart_payload, separators=(",", ":")),
                    encoding="utf-8",
                )
            station_data[code] = result
            processed += 1
        else:
            failed += 1

        if i % 50 == 0:
            logger.info(
                (
                    f"  {i}/{len(station_codes)} processed "
                    f"({processed} ok, {failed} failed)"
                )
            )

    logger.info(f"Done: {processed} stations, {failed} failed/empty")
    if processed == 0 and station_codes:
        raise RuntimeError(
            "No station CSVs were usable. Run fetch-data before live-map."
        )

    # Keep only duplicate links whose twin is actually charted — a
    # daily-or-better candidate without a usable CSV is on neither map
    # layer, so its pan-to link would go nowhere.  The inventory keeps
    # the full daily<->daily links; this filter is display-only.
    charted = {(s.get("cli"), c) for c, s in station_data.items()}
    dropped_links = 0
    for s in station_data.values():
        if s.get("dups"):
            kept = [
                d for d in s["dups"]
                if (d.get("client"), d.get("code")) in charted
            ]
            dropped_links += len(s["dups"]) - len(kept)
            s["dups"] = kept
    if dropped_links:
        logger.info(
            f"Dropped {dropped_links} duplicate links to unchartable "
            f"stations from popups"
        )

    for nwy, payload in past_files.items():
        (charts_dir / f"wy_{nwy}.json").write_text(
            json.dumps(payload, separators=(",", ":")), encoding="utf-8"
        )
    n_recent = sum(1 for v in station_data.values() if v.get("rec"))
    logger.info(
        f"{n_recent} stations with daily data since {recent_cutoff.date()}, "
        f"{len(station_data) - n_recent} historical; past water years "
        f"written: {sorted(past_files)}"
    )

    available_networks = sorted({v["net"] for v in station_data.values()})
    map_meta = {
        "generated": now.isoformat(),
        "today_date": str(today_ts.date()),
        "today_dowy": today_dowy,
        "current_wy": current_wy,
        "past_wys": [current_wy - k for k in range(1, N_PAST_WYS + 1)],
        "recent_cutoff": str(recent_cutoff.date()),
        "min_years": MIN_YEARS,
        "n_stations": len(station_data),
        "available_networks": available_networks,
        "imagery": IMAGERY_CONFIG,
    }

    logger.info(
        f"Building HTML for {len(station_data)} daily stations "
        f"+ {len(periodic_data)} periodic sites"
    )
    html = build_html(map_meta, station_data, periodic_data)
    output_path.write_text(html, encoding="utf-8")
    size_mb = output_path.stat().st_size / 1e6
    logger.info(f"Written: {output_path} ({size_mb:.1f} MB)")


if __name__ == "__main__":
    main()
