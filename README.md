# global_snow_networks

A documented inventory and daily archive of snow point observations (SWE and
snow depth) from networks around the world — automated pillows, manual snow
courses, aerial markers, and mirrored climate stations.

**The data-access layer is not here.** The network clients live in
[easysnowdata](https://github.com/egagli/easysnowdata) as
`easysnowdata.stations.clients`, and this repo imports them to build what it
publishes. DESIGN.md §3 is still their contract. If you want to *query* a
network, reach for easysnowdata; if you want the inventory, the daily CSVs or
the map, you are in the right place.

The normative design contract lives in [DESIGN.md](DESIGN.md); the
storage strategy is CSV-first:

- a combined station inventory in GeoJSON (`all_snow_stations.geojson`)
  covering **every** known station, periodic sites included, with
  `daily_or_better` marking the probe-verified daily subset
- one CSV time-series file per daily-or-better station
  (`data/stations/*.csv`)
- the same observations as chunked Zarr stores on the GitHub Pages site,
  for partial reads over HTTP (§5.4)
- a compressed bundle of the CSVs on each snapshot release, with a Zenodo
  DOI (§5.3)

This design favors transparency, interoperability, and easy downstream use in
Python, R, GIS tools, and command-line workflows.

---

## Table of Contents

1. [Project Structure](#1-project-structure)
2. [Installation](#2-installation)
3. [Pipeline Overview](#3-pipeline-overview)
4. [Live Map](#4-live-map)
5. [Data Model](#5-data-model)
6. [Networks](#6-networks)
7. [Data Access Methods and Design Philosophy](#7-data-access-methods-and-design-philosophy)
8. [Usage Examples](#8-usage-examples)
9. [Known Caveats](#9-known-caveats)
10. [Provenance and Lineage](#10-provenance-and-lineage)
11. [License and Citation](#11-license-and-citation)

---

## 1. Project Structure

No `clients/` or `utils/` below: both moved to easysnowdata
(`easysnowdata.stations.clients`, `easysnowdata.processing.wateryear`) — see
[docs/EASYSNOWDATA_MIGRATION.md](docs/EASYSNOWDATA_MIGRATION.md).

```text
global_snow_networks/
├── DESIGN.md                              # Normative contract (schema, units, semantics)
├── README.md                              # This file
├── CITATION.cff                           # How to cite this archive
├── pixi.toml                              # Environment + task definitions
├── all_snow_stations.geojson              # Combined inventory of ALL stations
├── docs/
│   ├── SOURCES.md                         # Authoritative per-network references
│   ├── STORAGE.md                         # How the archive is stored, and a proposal
│   ├── EASYSNOWDATA_MIGRATION.md          # Where the clients went
│   ├── pull_all_daily_data_into_xarray.md # Reading the whole archive into xarray
│   └── UNIFICATION_PLAN.md                # July 2026 unification plan (historical)
├── scripts/
│   ├── create_all_stations_geojson.py     # Build station GeoJSONs from all clients
│   ├── get_all_stations_data.py           # Refresh CSVs + probe verification + archive
│   ├── build_zarr_archive.py              # Chunked (Zarr) form of the archive, for Pages
│   └── generate_live_map.py               # Build map HTML + chart JSON payloads
│
├── data/
│   ├── inventories/*_stations.geojson     # Per-client full inventories (generated)
│   ├── revisions/YYYY-MM.csv              # Log of upstream revisions to archived values
│   └── stations/*.csv                     # One CSV per daily-or-better station
│
├── tests/                                 # Offline unit + contract tests (the live ones moved with the clients)
└── .github/workflows/
     ├── daily_station_update.yml           # Nightly refresh pipeline
     ├── ci.yml                             # Tests — one offline suite, on push and from the pipeline
     ├── deploy-pages.yml                   # GitHub Pages: map + chunked archive
     └── release-snapshot.yml               # Citable snapshot on a version tag (GitHub Release → Zenodo)
```

---

## 2. Installation

This project uses [pixi](https://prefix.dev/docs/pixi/overview) for reproducible
environments.

```bash
# install dependencies
pixi install

# optional interactive shell
pixi shell
```

That resolves [easysnowdata](https://github.com/egagli/easysnowdata) `>=0.3.3`
from conda-forge along with everything else — it is where the network clients
and the water-year helpers live, so the pipeline does not run without it.

### NVE API key

The NVE HydAPI (Norway) requires a free API key.  Register at
<https://hydapi.nve.no/> and set it before running the pipeline:

```bash
export NVE_API_KEY="your-key"
```

In GitHub Actions the key is provided via the `NVE_API_KEY` repository
secret.  Without a key the pipeline skips NVE with one counted message and
carries on: easysnowdata's `nve` auth provider raises before any request goes
out, so there is no round of HTTP 401s (other clients are unaffected).

---

## 3. Pipeline Overview

The pipeline is split into explicit stages:

```bash
# Stage 1: Build station GeoJSON inventories for all clients
#   Writes per-client GeoJSONs (data/inventories/*_stations.geojson)
#   and the combined all_snow_stations.geojson
pixi run fetch-stations

# Stage 2: Fetch/update station CSVs and update GeoJSON record dates
pixi run fetch-data

# Stage 3: Build the interactive live map and per-station chart payloads
pixi run live-map

# Pages only: the chunked (Zarr) form of the archive, built from the
# committed CSVs into _site/archive/ — never committed (see §5.4)
pixi run zarr-archive

# Convenience task for all stages
pixi run update-all
```

Individual clients can also be skipped during station fetching:

```bash
python -m scripts.create_all_stations_geojson --skip-cdec --skip-databc
```

### 3.1 Stage 1: Create Station GeoJSONs

Script: `scripts/create_all_stations_geojson.py`

What it does:

1. Fetches the NRCS air temperature bias correction table (live JSON endpoint).
2. Queries each configured client for station locations and metadata.
3. For each client, writes a per-client GeoJSON with **all stations and all
   available metadata** (including periodic snow course sites).
4. Writes `all_snow_stations.geojson` — the combined inventory of every
   station from every client on the universal schema (DESIGN.md §6.1),
   cross-linking `possible_duplicates`, carrying forward probe-verified
   fields, and marking daily-or-better candidates.

### 3.2 Stage 2: Refresh Per-Station CSV Data

Script: `scripts/get_all_stations_data.py`

What it does:

1. Reads daily-or-better candidates from `all_snow_stations.geojson`.
2. Routes each station to the appropriate client based on its `client` field.
   Stations retained after vanishing upstream (`upstream_status: "missing"`)
   are skipped.
3. Writes/replaces station CSVs atomically on successful fetch — unless
   the new record is much shorter than the archived one (the **shrink
   guard**: either column — SWE or snow depth — loses more than
   max(30, 5 %) of its values, or starts more than 30 days later). Such a replacement is refused, the old CSV
   kept and the refusal logged; `--allow-shrink CODE[,CODE…]` (or `all`)
   accepts it once the loss is confirmed real (DESIGN.md §6.3).
4. Logs every archived value the replacement changed to
   `data/revisions/YYYY-MM.csv` (§5.5).
5. **Verifies** each station against the fetched data: a cadence check
   (≥ 30 observations and a dense 90-day window) sets `daily_or_better`,
   `daily_verified`, and the record-date fields — sporadic manual
   readings never masquerade as daily stations (DESIGN.md §4).
   Inactive stations with a regular historical record stay archived.
6. Bundles the CSVs into `_site/all_station_csvs.tar.xz` (not committed;
   the snapshot release attaches the same bundle, see §5.3).

For stations with **no native daily series**, `--resample-probe` fetches
their sub-daily record and resamples to daily means over the
station-local day (currently wired for NVE; run explicitly, not
nightly).

---

## 4. Live Map

The project includes an interactive map experience driven by per-station CSV data.

Generator script: `scripts/generate_live_map.py`

Primary outputs:
- `live_swe_map.html`
- `charts/*.json` (per-station chart payloads loaded by the popup chart panel)

Features:
- Interactive station markers and popups (photo, operator, data
  provider, live satellite camera link where available)
- **Context imagery**: recent Sentinel-2 chips centred on the selected
  station (see below)
- SWE / Snow Depth buttons choose the map variable. Opening a station
  opens its chart on the same variable; a variable the station has no
  record of is hatched in the panel, and when that is the one selected,
  the other variable's button pulses
- A network legend that switches networks on and off (FMI's five station
  types and SNIH's two networks each share one row and one marker shape)
- Period-of-record and normal-period comparisons
- A water-year menu (the current water year and the two before it) and a
  date slider spanning the whole selected water year, 1 October to
  30 September; days after today cannot be selected. A past year's values
  load from `charts/wy_<WY>.json` when it is chosen.
- Stations with no daily data since the start of the earliest water year
  in the menu are hidden behind a "Historical daily stations" toggle; they
  stay in the inventory, the CSVs and the Zarr archive (DESIGN.md §4).
  **Water years follow each station's hemisphere**: north of the equator
  1 October–30 September, named for the year it ends; south of it
  (SNIH, CEAZA) 1 April–31 March, named for the year it starts
  (easysnowdata's `processing.wateryear`). The slider picks a calendar
  date, and each station converts it to its own water year, so medians,
  percent of normal and chart curves for a southern station run 1 April to
  31 March and are not split mid-season. The slider's date label gives
  the day of water year in both hemispheres, e.g. "DOWY 47 of WY2027
  (n. hemisphere), DOWY 230 of WY2026 (s. hemisphere)". Southern charts
  label their water year with its months, e.g. "WY2026 (Apr 2026–Mar 2027)".
- A toggleable overlay of **all other point observations** (snow
  courses, aerial markers, non-daily sites) with metadata-only popups
- "Potentially duplicated station" links that pan to the same physical
  site's other access paths
- No zoom buttons: pinch, the scroll wheel, double-click and the keyboard
  (+/−) zoom the map
- **Phones and tablets** (below 1024 px wide, or a touch screen under
  520 px tall) get the map full-bleed with everything else in one sheet:
  a peek (title, date, date slider, compact colour legend), half and full
  heights, cycled by tapping the sheet's header or dragged. The station
  panel opens in the same sheet under the title and slider, with today's
  values and the chart first; a horizontal drag on the chart moves its
  readout, a vertical one scrolls the sheet. Tablets get a floating card
  up to 600 px wide, landscape phones a card docked on the left. Map
  credits sit behind an (i) button

### Context imagery

Selecting a station adds a **Context imagery** block below the chart in the
side panel: a Sentinel-2 chip centred on the station, with a ring marking the
exact station location, a scale bar, and a filmstrip of nearby acquisitions.

| Control | Options | Notes |
| --- | --- | --- |
| Scene set | `6 most recent` / `6 least cloudy` | Recent searches the 45 days before the selected date; least-cloudy searches 90 days and ranks by scene cloud cover. In recent order, ★ flags the clearest scene in the strip. |
| Render | `True color` / `SWIR false color` | True color is raw B4/B3/B2 (the stock TCI asset blows out on snowpack). SWIR is B11/B8/B4: snow reads cyan, cloud reads white/grey — the view for telling a snowy station from a cloudy one. |
| Extent | slider, 1–30 km in 1 km steps | Chip width on the ground; re-renders on release, not while dragging. Wide chips near a granule edge may be partly blank, and the panel says so when that happens. |

**Contrast is computed per chip.** A fixed rescale spends the output range on
brightness a given chip does not contain — a 1 km forest chip spans roughly
1100–1800 reflectance out of 0–10000 and renders as near-black mud. Each chip
instead gets 2nd/98th-percentile statistics for its own footprint from the
same API, and those become the stretch:

- **True color** stretches each band independently, which white-balances the
  chip and reads far more naturally than one shared stretch.
- **SWIR** stretches all three bands together on purpose. Snow-vs-cloud lives
  in the *ratio* between the bands, and stretching per band re-brightens SWIR,
  turns bare ground red, and destroys the distinction the render exists for.
- A minimum span keeps a uniform chip (solid cloud, solid snow) from having
  its sensor noise stretched to full range, and a failed statistics call falls
  back to the render's fixed rescale.

Below about 5 km a chip is fewer pixels of real data than the panel is wide
(10 m pixels: a 1 km chip is ~100 px), so it is upscaled with
nearest-neighbour rather than smoothed — you see the actual Sentinel-2 pixels
instead of mush.

Behavior worth knowing:

- **Imagery follows the date slider.** Move it to February and you get the
  scenes around that date, not today's — the imagery matches the SWE values
  beside it. Scene age relative to the selected date is spelled out in the
  caption.
- **Cloud percentages are whole-scene**, covering the full ~110 km granule,
  not the chip. Judge the chip by eye; the numbers only rank the strip.
- **Scenes that only clip the chip are skipped** using the granule footprint,
  falling back to partial coverage (with a note) when nothing better exists.
- **Polar night and long cloudy spells** widen the search to 400 days rather
  than reporting nothing, and say so.
- Clicking `larger ↗` opens a higher-resolution render of the same chip;
  `scene metadata ↗` opens the STAC item.

Source: Copernicus Sentinel-2 L2A served through the
[Microsoft Planetary Computer](https://planetarycomputer.microsoft.com/dataset/sentinel-2-l2a)
STAC API and its bbox renderer — keyless, CORS-enabled, and queried by the
browser only when a panel opens. Nothing is fetched at build time and no
imagery is committed. If the service is unreachable the block says so and the
rest of the panel is unaffected (DESIGN.md §8.1). Configuration lives in
`IMAGERY_CONFIG` in `scripts/generate_live_map.py`.

### View on GitHub Pages

Map URL: `https://egagli.github.io/global_snow_networks/`

### Shareable links

The map keeps its view in the URL hash as you use it, so reloading or sending
the address reopens the same view. **Share this view** (next to the
Reference menu) copies a link to the map's page on egagli.github.io,
`https://egagli.github.io/maps/global-snow-networks.html` plus the same query
string and hash; if the browser blocks clipboard access it shows the link
selected instead, to copy by hand.

The view is in the hash rather than the query string because GA4's enhanced
measurement records a page view whenever `history.replaceState` changes the
query string, but not when only the hash changes; with the query string,
every pan or zoom would count as a page view. Links that carry these keys in
the query string still work: the keys are read from there and moved into the
hash on load, and any other query parameters are kept.

| Hash key | Meaning | Omitted means |
| --- | --- | --- |
| `ll=<lat>,<lon>`, `z=<zoom>` | map centre and zoom | the default view |
| `bm=esri_sat` / `esri_topo` | basemap | Esri Light Gray |
| `var=SNWD` | map variable | SWE |
| `ref=n9120` / `n8110` / `n7100` | reference period | period of record |
| `date=YYYY-MM-DD` | selected date (any day in the water years on the menu) | the current day, so the link follows today |
| `hide=SNTL,CCSS,…` | networks switched off in the legend | all on |
| `hist=1`, `pobs=1` | historical stations / all point observations overlays | off |
| `station=<code>`, `chart=SNWD` | open station panel and its chart variable | no panel; chart on the map variable |

Example:
`https://egagli.github.io/maps/global-snow-networks.html#ll=47.5123,-121.4567&z=8.25&var=SNWD&date=2026-02-07&station=1000_OR_SNTL`

Invalid or out-of-range values fall back to the default, and parameters the
map does not know are left alone. When the map is iframed it posts
`{type: "egagli-map-state", search, hash}` to `https://egagli.github.io`
after each URL change (and once after load), so the wrapper page can keep its
own address bar in step (DESIGN.md §8).

---

## 5. Data Model

### 5.1 Station Inventory: `all_snow_stations.geojson`

`all_snow_stations.geojson` is the **combined** inventory: every station
from every client, including periodic snow courses and other manual
sites.  The daily archive and map cover exactly the features with
`daily_or_better: true`.

**Universal fields (present on every feature; `null` when unavailable —
DESIGN.md §6.1):**

| Field | Description |
| --- | --- |
| `code` | Native station identifier (e.g. `303_CO_SNTL`, `QUA`, `1A01P`) |
| `name` | Station name |
| `latitude`, `longitude` | WGS-84 coordinates |
| `elevation_m` | Elevation in metres |
| `state` | State / province / country code |
| `network_code` | Network label, verbatim from the source (SNTL, MSNT, CCSS, BCSS, NVE, YSS, …) |
| `operator` | Agency maintaining the physical site — only when certain, else `null` (DESIGN.md §5) |
| `client` | Access-path module: `"awdb"`, `"cdec"`, `"databc"`, `"nve"`, `"yukon"`, `"hydroquebec"`, `"alberta"`, `"slf"`, `"snih"`, `"ceaza"`, `"fmi"`, `"usgs"` |
| `data_provider` | Human-readable organization/portal behind that access path |
| `status`, `is_active` | Active status as reported/derived |
| `begin_date`, `end_date` | Period of record from source metadata |
| `earliest_record_date`, `latest_record_date` | Actual archived CSV record span |
| `station_url` | Station information page |
| `station_image_url` | Station photo (where published) |
| `station_camera_url` | Live/satellite camera (e.g. BC snow-station cameras) |
| `notes` | Caveats (bias-correction status, coordinate overrides, probe results, …) |
| `data_variables` | `{name, type, interval, units, description, notes, begin_date, end_date, n_obs}` per variable |
| `has_daily_swe`, `has_daily_snwd` | **Advertised** daily-or-better candidates from source metadata |
| `daily_or_better` | **Probe-verified** daily-or-better status (drives archive + map) |
| `daily_verified` | Whether the data probe has confirmed `daily_or_better` |
| `daily_provenance` | `native`, `resampled_hourly`, or `none` |
| `possible_duplicates` | `{code, client, distance_m}` links to the same physical site via other clients |
| `metadata_fetched_at` | Date the metadata was fetched |
| `upstream_status` | `listed`, or `missing` once the source stops listing the station |
| `missing_upstream_since` | First rebuild that missed the station; `null` while listed |

Client-specific extras ride along when present (e.g. AWDB
`awdb_station_triplet`/`county`/`huc`, CDEC `is_snow_course`/`sensors`/
`april1_avg_swe_cm`, DataBC/Yukon `station_type`, Yukon `network_name`,
NVE `drainage_basin_key`).  There is deliberately no bare `network`
property: the program is `network_code` and the access path is `client`.
Yukon's display name ("Yukon Snow Survey Network") was published as
`network` until 2026-09-22; easysnowdata reads `network` as the access
path, so it was renamed to say what it is.

#### Stations that vanish upstream

A station its source stops listing is **kept** (DESIGN.md §6.4): it stays
in the inventory, on the map and in the Zarr store with its archived CSV,
marked `upstream_status: "missing"` with the date it was first missed and
a note, and is no longer refreshed. If the source lists it again, it is
refreshed again as normal.

#### Duplicate stations

The same physical station may appear once per access path — some BC and
California stations arrive via both AWDB (`MSNT`/`SNOW`) and their
native clients.  This is intentional (each entry is a distinct access
path with potentially different variables, QC, or metadata); the
`possible_duplicates` field cross-links them so consumers can
de-duplicate however they prefer.  Only pairs where **both** stations
are daily-or-better are published — a duplicate note on a periodic
snow course adds noise, not signal.  (The full matching still runs
internally to borrow operators from native twins.)

#### Per-client GeoJSONs

The per-client GeoJSONs in `data/inventories/` carry all available source
metadata and serve as the complete reference for each data source,
including sites the combined schema flattens.

### 5.2 Station CSVs: `data/stations/*.csv`

| Column | Type | Description |
| --- | --- | --- |
| `date` | `YYYY-MM-DD` string | Observation date |
| `wteq_cm` | float or null | Snow water equivalent in cm |
| `snwd_cm` | float or null | Snow depth in cm |

Notes:
- All values are in centimetres (metric-first normalisation).
- Missing observations are represented as null/empty.
- CDEC: `wteq_cm` uses sensor 82 (SNO ADJ) preferentially; falls back to
  sensor 3 (raw SWE) if sensor 82 is not available.
- DataBC ASWS: `snwd_cm` sourced from SD.csv / SD_Archive.csv (16:00 UTC reading).
- Data flags are not stored in CSVs.  Use the respective client's
  `get_data(include_flags=True)` for flag information.

### 5.3 Bulk Archive: `all_station_csvs.tar.xz` on each snapshot release

All station CSVs bundled under `stations/`, attached to every `v*` release
under a fixed name and a tag-suffixed one, so
`https://github.com/egagli/global_snow_networks/releases/latest/download/all_station_csvs.tar.xz`
always resolves to the newest snapshot.  Each release is also archived on
Zenodo with a version DOI (§11), which makes this the route for a result
that should cite a fixed snapshot.  It is a snapshot, a few times a year,
not the daily archive; reading anything from it costs the whole file
(~27 MB).  For the daily archive and partial reads use §5.4.

Until 2026-09-22 the bundle was committed on `main` after every daily
refresh, which had grown `.git` to several gigabytes; that file is gone.
easysnowdata ≤ 0.3.1 read it and must upgrade to 0.3.2 or later.

### 5.4 Chunked Archive (Zarr) on GitHub Pages

The same observations as the CSVs, written as Zarr (format 3, consolidated
metadata, float32 centimetres) and published in the Pages artefact by
`deploy-pages.yml` — **not committed**, so it costs no git history, and
Pages serves HTTP range requests, so a reader fetches only the chunks a
query touches.  `scripts/build_zarr_archive.py` builds it from
`all_snow_stations.geojson` and `data/stations/*.csv`; the CSVs remain the
source of truth and the human-readable form.

| URL (under `https://egagli.github.io/global_snow_networks/archive/`) | Chunks | Suits |
| --- | --- | --- |
| `by_time.zarr` | `station=all, time=366` | one water year, every station (maps, basin summaries) |
| `by_station.zarr` | `station=64, time=all` | one station's whole record (charts) |
| `archive.json` | — | manifest: build time, source commit, sizes, orphan CSVs skipped |

Both stores are ~17 MB and carry `swe` and `snow_depth` on
`(station, time)`, with the inventory's `name`, `network_code`, `client`,
`operator`, `state`, `latitude`, `longitude`, `elevation_m` and
`daily_provenance` as coordinates along `station`.  The `time` axis is
complete and daily from the earliest to the latest observation; missing
values are NaN and all-missing chunks are not written.  Measured against a
static server: one water year for all stations is ~0.7 MB from `by_time`,
one station's whole record ~0.5 MB from `by_station`, against 27 MB for
either from the tarball.

```python
import xarray as xr

base = "https://egagli.github.io/global_snow_networks/archive"
ds = xr.open_zarr(f"{base}/by_time.zarr", consolidated=True)
wy2024 = ds["swe"].sel(time=slice("2023-10-01", "2024-09-30")).load()   # cm

ds_s = xr.open_zarr(f"{base}/by_station.zarr", consolidated=True)
one = ds_s[["swe", "snow_depth"]].sel(station="1000_WA_SNTL").load()
```

The stores are rebuilt on every Pages deploy, so they track the daily
refresh; a citable, DOI'd snapshot is a separate, periodic thing
(`release-snapshot.yml`, docs/STORAGE.md §2.3).

### 5.5 Revision Log: `data/revisions/YYYY-MM.csv`

Every nightly refresh re-downloads each station's full record, so upstream
revisions — NRCS corrections, CDEC adjustments, NVE reprocessing — reach the
CSVs however late they come. The revision log says what changed: one row
per changed cell, `detected_utc,code,client,date,variable,old_value,new_value,kind`,
with `kind` one of `revised`, `filled`, `removed` or `refused_shrink`
(DESIGN.md §6.6; [`data/revisions/README.md`](data/revisions/README.md)).
Days appended at the end of a record are not revisions. A typical night
revises a few hundred values from the last week or two; an occasional
reprocessing rewrites years (NVE `2.36.0`, 2026-10-21: 1,331 snow-depth
values back to 2008). For a fixed set of values, cite a snapshot (§5.3).

---

## 6. Networks

### 6.1 SNOTEL (SNTL)

**Data source:** USDA NRCS National Water and Climate Center (NWCC)
**Client:** `awdb`
**Stations in archive:** ~865
**Coverage:** Western United States (AK, AZ, CA, CO, ID, MT, NV, NM, OR, UT,
WA, WY) and parts of western Canada (BC, AB).  AWDB carries no Yukon snow
stations — see [6.9](#69-yukon-snow-survey-yss--ykec)
**Period of record:** ~1978 – present
**Temporal resolution:** Daily and hourly
**Variables:** SWE (WTEQ), snow depth (SNWD), precipitation, air temperature,
soil moisture, and more
**Operator:** USDA NRCS

SNOTEL (SNOw TELemetry) is the primary automated snow monitoring network in
the western United States. Established in the mid-1970s, the network comprises
over 900 automated, solar-powered stations installed at remote, high-elevation
mountain watersheds. Data are transmitted via meteor-burst telemetry to a
central database (AWDB/WCIS) several times per day.

**Air temperature bias correction:** NRCS has identified a warm bias in SNOTEL
air temperature sensors at many sites. A correction programme is in progress.
The `notes` field in `all_snow_stations.geojson` indicates whether a correction
has been applied for each SNOTEL station. Status is fetched at runtime from:
https://www.wcc.nrcs.usda.gov/ftpref/support/air_temp_bias/nrcs_air_temp_unbias.html

**Links**
- Network home: https://www.nrcs.usda.gov/programs-initiatives/snotel-snow-telemetry
- Interactive map: https://nwcc-apps.sc.egov.usda.gov/imap/
- Report generator: https://wcc.sc.egov.usda.gov/reportGenerator/

#### Data Sources and Access Methods

| Tool / Source | Type | Description |
|---|---|---|
| AWDB REST API v1 | Primary API | Modern JSON REST API. Full metadata, all elements. **Used by this project.** |
| AWDB SOAP API | Legacy API | Older XML/SOAP service. Full feature parity. |
| metloom | Python | Unified interface to SNOTEL, CDEC, USGS, and others. |
| snotelr | R | R interface to SNOTEL via AWDB. |
| soilDB::fetchSCAN | R | Unified R interface to SCAN and SNOTEL. |

### 6.2 SNOLite (SNTLT)

**Data source:** USDA NRCS NWCC | **Client:** `awdb`
**Stations:** ~44 | **Coverage:** Western U.S. | **Period:** ~2011 – present
**Operator:** USDA NRCS

Lower-cost sensor packages extending coverage where full SNOTEL infrastructure
is not cost-effective. Accessible via all AWDB-based tools using network code
`SNTLT`.

### 6.3 Manual SNOTEL (MSNT)

**Data source:** USDA NRCS NWCC | **Client:** `awdb`
**Stations:** ~173 | **Coverage:** Western U.S. and Canada (BC, AB)
**Period:** Varies, some from the 1960s | **Operator:** USDA NRCS

Historical and transitional sites stored with daily temporal resolution in
AWDB. Includes some BC provincial snow survey stations (see [Known Caveats](#9-known-caveats)).

### 6.4 Soil Climate Analysis Network (SCAN)

**Data source:** USDA NRCS NWCC | **Client:** `awdb`
**Stations:** ~23 with daily SNWD/WTEQ | **Coverage:** Nationwide (CONUS)
**Operator:** USDA NRCS/ARS

National network focused on soil climate monitoring. Only a subset report
meaningful daily snowpack and are included in this archive.

### 6.5 NWS Cooperative Observer Network (COOP)

**Data source:** NOAA NWS (mirrored in AWDB) | **Client:** `awdb`
**Stations:** ~23 with daily SNWD/WTEQ | **Operator:** NOAA NWS

Subset of the nationwide COOP volunteer observer network that also reports
snow-relevant elements in AWDB.

### 6.6 California Cooperative Snow Surveys (CCSS)

**Data sources:** CDEC (California Data Exchange Center) and AWDB
**Clients:** `cdec` and `awdb` (MSNT network)
**Coverage:** California mountain ranges (Sierra Nevada, Cascades, etc.)
**Operator:** California Department of Water Resources (CA DWR)

The California Cooperative Snow Surveys programme, operated by CA DWR, is
California's primary snow monitoring system. It includes two types of sites:

#### Automated snow pillows (daily)

Automated snow pillow stations measure SWE continuously and report daily
values. These stations are `daily_or_better` in `all_snow_stations.geojson`.

**SWE variables (CDEC sensor numbers):**
- **Sensor 3 (SNOW WC):** Raw telemetered reading from the snow pillow load
  cell (SWE, inches).
- **Sensor 82 (SNO ADJ):** Quality-controlled, calibration-offset-corrected
  version of sensor 3. This is the **preferred SWE variable** and is stored
  as `wteq_cm` in per-station CSVs. Carries the `r` (revised) data flag.
- **Sensor 18 (SNOW DP):** Ultrasonic snow depth sensor (inches → `snwd_cm`).

Sensor 82 is a revised version of sensor 3 — both represent SWE from the same
snow pillow — with calibration offsets applied. When both are available,
sensor 82 is always used in preference.

#### Manual snow courses (periodic)

Snow course sites are visited manually by surveyors, typically monthly from
January through May. They record snow depth and SWE by weighing snow cores.
**These sites carry `daily_or_better: false`** (periodic data only) —
they are inventoried and shown on the map's periodic overlay but get no
CSV archive.  Their metadata includes `april1_avg_swe_cm` (April 1
climatological average, converted from the source's inches).

#### Which CDEC sites are daily

CDEC's station search lists every site with a snow sensor (3, 18 or 82) at
any duration: about 560 in November 2026. With easysnowdata ≥ 0.3.7 the
client also records the durations each sensor is kept at, and the inventory
uses them (`data_variables` carries one entry per sensor and duration):

| Sites (2026-11-05) | Snow sensors recorded | In the archive |
|---|---|---|
| 145 | daily (pillows and some depth sensors) | CDEC's daily series (`cdec_daily_source: native`) |
| 74 | hourly or event (~15-minute) only: mostly wireless snow-depth sensor networks (UC Davis, UC Merced, CW3E, EBMUD) | daily mean of the hourly, else event, readings by the date CDEC gives them (`resampled_hourly` / `resampled_sub_daily`, `day_convention: mean of day America/Los_Angeles`) |
| ~345 | monthly only (snow courses, including some on neither CDEC course list) | not archived; periodic overlay |

The resampled sites are raw, unvalidated sensor data. The client drops
values outside 0–15 m and the pipeline removes isolated one-day spikes (the
CEAZA filter), but sustained sensor errors remain; each such feature says so
in `notes`. Their first refresh fetches the whole record, one station per
request (~25 s each); later nights merge the last 30 days.

Before this, every site on neither course nor pillow list was advertised
daily, and 207 of them never had any daily data.

**Station URL format:** `https://cdec.water.ca.gov/dynamicapp/staMeta?station_id={ID}`

#### Comparison: CDEC vs. AWDB for CCSS

| Feature | CDEC (`cdec` client) | AWDB (`awdb` client, MSNT) |
|---|---|---|
| SWE variable | Sensor 82 (SNO ADJ) — adjusted | WTEQ — may be sensor 3 (raw) |
| Snow depth | Sensor 18 (SNOW DP) | SNWD |
| Snow courses | Yes (periodic, in per-client GeoJSON) | Some under MSNT |
| Data flags | Yes (sensor-level flags: r, o, e, …) | Yes (element-level) |
| Hourly data | Yes (sensor 3, 18) | Yes |
| API type | JSON data service + HTML scraping | JSON REST API |
| Station URLs | cdec.water.ca.gov/dynamicapp/staMeta | wcc.sc.egov.usda.gov/nwcc/site |

**Pros of CDEC:**
- Authoritative source for CA DWR data; sensor 82 (SNO ADJ) is the official
  adjusted product
- Includes full snow course inventory and April 1 normals
- Data flags available at the individual value level

**Cons of CDEC:**
- No bulk data API; HTML scraping required for station metadata
- No structured JSON for station list (staSearch is HTML only)
- Monthly aggregates not available for snow sensors (daily only)
- Station metadata requires per-station HTTP requests for full sensor inventory

**Pros of AWDB for CCSS stations:**
- Consistent REST API with batch queries
- Normalised metadata across all networks in one place
- Supports all durations (daily, hourly, monthly, semimonthly, annual)

**Cons of AWDB for CCSS stations:**
- CCSS stations labelled as MSNT, which is semantically misleading
- May serve raw (sensor 3) rather than adjusted (sensor 82) SWE values
- Not all CCSS snow courses are represented

### 6.7 BC Snow Survey

**Data sources:** BC Data Catalogue (DataBC) and AWDB
**Clients:** `databc` and `awdb` (MSNT network)
**Coverage:** British Columbia, Canada
**Operator:** BC Ministry of Environment (BC ENV)

The BC River Forecast Centre (RFC) operates BC's snow survey network,
comprising automated snow weather stations (ASWS) and manual snow course sites
(MSS).

#### Automated Snow Weather Stations — ASWS (daily)

ASWS stations are automated snow pillow and weather sites with location IDs
ending in `P` (e.g. `1A01P`, `1E08P`). They report hourly observations for
a full meteorological suite and are `daily_or_better` in
`all_snow_stations.geojson`.

**Variables (ASWS) — sourced from the public BC env.gov.bc.ca CSV directory:**

| Variable | Units | CSV file | Archive |
|---|---|---|---|
| `swe_mm` | mm | SWDaily.csv (daily) / SW.csv (hourly) | Yes |
| `snwd_cm` | cm | SD.csv | Yes |
| `air_temp_degc` | °C | TA.csv | Yes |
| `precip_cumul_mm` | mm | PC.csv | Yes (type `precip_accum`: a running total, so DataBC serves no `precip`) |
| `baro_press_hpa` | hPa | PA.csv | No (current season only) |
| `wind_dir_deg` | ° | UD.csv | No |
| `wind_spd_kmh` | km/h | US.csv | No |
| `wind_spd_peak_kmh` | km/h | UP.csv | No |
| `wind_run_km` | km | UR.csv | No |
| `rh_pct` | % | XR.csv | No |

The **16:00 UTC reading** is used as the canonical daily value (~08:00 PST /
09:00 PDT) for all variables.  Only `swe_mm` (`wteq_cm` in CSVs) and
`snwd_cm` are stored in the per-station CSV archive; use the client directly
for other variables.

**Per-station CSVs:** `wteq_cm` = `swe_mm ÷ 10`.  `snwd_cm` is stored
directly.  All other ASWS variables are available via the client but not
stored in the daily CSV archive.

**Station URL format:**
`https://aqrt.nrs.gov.bc.ca/Data/Location/Summary/Location/{ID}/Interval/Latest`

**Station images:** Each ASWS station has a photo hosted on the BC Ministry
of Environment AQRT portal (`bcmoe-prod.aquaticinformatics.net`).  The
`station_image_url` GeoJSON field contains a direct `GetFileById` URL fetched
during `fetch-stations` via `DataBCClient.get_station_image_url()`.  These
images are displayed in the live map station popup.

#### Manual Snow Survey Sites — MSS (periodic)

Manual snow course sites have location IDs that do NOT end in `P`
(e.g. `1A06A`, `1A10`). Survey visits occur monthly during the snow season.
**MSS sites carry `daily_or_better: false`** — inventoried, on the
periodic map overlay, no CSV archive.

**Variables (MSS):**
- `swe_mm` (Water Equiv., mm) — snow water equivalent
- `snwd_cm` (Snow Depth, cm) — measured snow depth
- `density_pct` — density percentage
- `snow_line_m` — elevation of snow line

#### Comparison: DataBC vs. AWDB for BC Snow Survey

| Feature | DataBC (`databc` client) | AWDB (`awdb` client, MSNT) |
|---|---|---|
| ASWS daily SWE | Yes — SWDaily.csv (mm) | Yes — WTEQ element |
| ASWS snow depth | Yes — SD.csv (cm) | SNWD element |
| ASWS air temperature | Yes — TA.csv (°C, archived) | TAVG (daily) / TOBS (hourly) elements |
| ASWS precipitation | Yes — PC.csv (mm, running total, archived) | PREC element (running total) |
| ASWS wind / humidity / pressure | Yes — UD/US/UP/UR/XR.csv (current season) | Not available |
| MSS surveys (periodic) | Yes — allmss CSV files | Some under MSNT |
| Survey metadata | Depth, density, snow line | WTEQ only |
| Station IDs | Native BC IDs (e.g. `1A01P`) | AWDB triplet (e.g. `1A01P:BC:MSNT`) |
| Station photos | Yes — via AQRT BCMOE portal | No |
| Data flags | MSS survey code field | Yes (element-level) |
| API type | WFS GeoJSON + public CSV files | JSON REST API |
| Station page | AQRT portal | NRCS site page |

**Pros of DataBC:**
- Authoritative BC government data source
- Full meteorological suite from ASWS (SWE, depth, temperature, precip, wind, humidity, pressure)
- Includes full MSS survey data (depth, density, snow line) back to ~1950
- Both ASWS and MSS station locations available as WFS GeoJSON
- Station photos available via AQRT BCMOE portal
- Open Government Licence

**Cons of DataBC:**

- Wind/humidity/pressure (PA, UD, US, UP, UR, XR) have no archive — current season only
- ASWS data is wide-format CSV requiring reshaping
- Two readings per day (00:00 and 16:00 UTC); 16:00 UTC used as daily value
- No per-value data flags for ASWS data

**Pros of AWDB for BC stations:**
- Consistent REST API and triplet format
- SNWD (snow depth) available daily alongside WTEQ
- Supports hourly and other durations

**Cons of AWDB for BC stations:**
- BC snow survey stations labelled as MSNT (misleading)
- Not all BC stations are represented in AWDB

### 6.8 Norway Snow Pillow Network (NVE)

**Data source:** NVE HydAPI (hydapi.nve.no)
**Client:** `nve`
**Stations in archive:** ~31 with daily SWE and/or snow depth
(~1,880 NVE stations carry a snow parameter at some resolution)
**Coverage:** Norway
**Period of record:** ~1970 – present (most stations from the 2000s)
**Temporal resolution:** Instantaneous, hourly, and daily
**Operator:** Norwegian Water Resources and Energy Directorate (NVE)

NVE (Norges vassdrags- og energidirektorat) operates Norway's national
hydrological monitoring network, including automated snow pillow stations.
Data are served by the HydAPI REST service (JSON, API key required — see
[Installation](#2-installation)).

**Snow parameters (NVE parameter IDs):**

| Parameter | Name | Native units | Stored as |
|---|---|---|---|
| **2003** | Snøens vannekvivalent (SWE) | m | `wteq_cm` (× 100) |
| **2002** | Snødybde (snow depth) | cm | `snwd_cm` (as-is) |

> ⚠️ Parameter **2001** is *Markfuktighet* (soil water, %) — it is **not**
> a snow parameter despite its neighbouring ID.

**Quality codes** (`quality` field, via `get_data(include_flags=True)`):
0 = unknown, 1 = uncontrolled, 2 = primary controlled,
3 = secondary controlled.

**Data quality filtering:** the NVE archive contains occasional glitches
that pass NVE's own quality control (e.g. ~145 m SWE readings flagged
"secondary controlled").  The client normalises physically implausible
values (negative or > 15 m) to null.

**Rate limit:** 5 requests/second per API key.  The client spaces
requests and retries HTTP 429 honouring `Retry-After`.

**Station URL format:** `https://sildre.nve.no/station/{station_id}`
(station IDs are three dot-separated numbers, e.g. `12.142.0`).

**Links**
- HydAPI documentation: https://hydapi.nve.no/UserDocumentation/
- Sildre station portal: https://sildre.nve.no/
- xgeo.no (Norwegian snow map): https://www.xgeo.no/

#### Data Sources and Access Methods

| Tool / Source | Type | Description |
|---|---|---|
| HydAPI REST v1 | Primary API | JSON REST API, API key required. Series metadata via `/Series`, values via `/Observations`. **Used by this project.** |
| Sildre portal | Web | Interactive station pages with plots and metadata. |
| xgeo.no | Web | National snow/weather map built on NVE + MET data. |
| seNorge (thredds) | Gridded | Gridded snow products (not point observations). |

### 6.9 Yukon Snow Survey (YSS / YKEC)

**Data source:** Yukon Water Data (AquaCache) API v2
(service.yukon.ca/water-data)
**Client:** `yukon`
**Stations in archive:** 17 with a continuous SWE or snow-depth series
(109 total, including 92 manual snow courses)
**Coverage:** Yukon Territory, plus seven Yukon-operated sites in northern
BC and southeast Alaska
**Period of record:** 1963 – present
**Temporal resolution:** Hourly to 3-hourly (automated), daily (ECCC),
periodic (snow courses)
**Operator:** Yukon Government Department of Environment, Water Science and
Stewardship; ECCC for the `YKEC` subset

AquaCache is the open database behind the Government of Yukon
[Water Data Explorer](https://service.yukon.ca/water-data/shiny/).  The API
requires no authentication and self-describes at
[`/__docs__/`](https://service.yukon.ca/water-data/api/v2/__docs__/).
The Explorer front end sits behind a Cloudflare JS challenge, but the API
itself is unrestricted.

**Where the service is built.**  Both the API (`inst/plumber/v1.R`,
`inst/plumber/v2/plumber.R`) and the Explorer live in
[YukonWRB/YGwater](https://github.com/YukonWRB/YGwater); the database schema
lives in [YukonWRB/AquaCache](https://github.com/YukonWRB/AquaCache), whose
`inst/patches/` record every schema change.  The deployed API can run ahead of
`main`: on 2026-10-26 the live `/timeseries` matched YGwater's `dev.WRB` branch,
after AquaCache patch 65 (2026-10-15) renamed `publicly_visible` to
`default_show`.  When a response changes shape, check those two places first.

**Two network codes** distinguish who operates the site:

| `network_code` | Station types | Count | Description |
|---|---|---|---|
| `YSS` | `SC`, `AWS` | 101 | Yukon Snow Survey — 92 manual snow courses plus 9 automated snow-weather stations with snow-pillow SWE |
| `YKEC` | `ECCC` | 8 | ECCC climate stations with daily snow depth, mirrored into AquaCache |

**Snow courses (`SC`, 92 sites)** are 10-point manual surveys targeting
Feb 1, Mar 1, Apr 1, May 1 and May 15, with records from 1964.  Being
periodic, they carry `daily_or_better: false` — inventoried, on the
periodic map overlay, no per-station CSV — the same treatment as DataBC
MSS sites.  Reach their survey data with
`client.get_snow_survey_data()`.

**Automated snow-weather stations (`AWS`, 9 sites)** carry snow-pillow SWE
at hourly to 3-hourly resolution, the longest starting 1980-02-25 (Log
Cabin).  Several also report air temperature, precipitation, relative
humidity, wind and soil moisture.

**ECCC stations (`YKEC`, 8 sites)** extend coverage to the Arctic coast —
Herschel Island at 69.57°N, and Komakuk Beach with snow depth from
1963-12-26.  Snow depth is sparse at some of these sites (roughly monthly
in places), so short date windows can legitimately return nothing.

**Snow variables:**

| Parameter | Native units | Stored as |
|---|---|---|
| snow water equivalent | mm | `wteq_cm` (÷ 10) |
| snow depth | cm | `snwd_cm` (as-is) |

**Daily values are means over the local day.**
`/timeseries/measurementsDaily` returns the mean of the day given by the
series' `day_timezone` (UTC-07 for Yukon Snow Survey sites), not an
instantaneous reading.

**`state` is not uniformly `YT`.**  The Yukon Snow Survey operates courses
outside the territory — `09AA-SC04` ("Atlin (B.C.)"), `09EC-SC02`
("Boundary (Alaska)"), the Eaglecrest course near Juneau, and four others.
The client resolves each site's jurisdiction from its published name first,
then a Yukon bounding box, then an explicit override table.

**Bonus endpoints.**  `/snow-survey/stats` and `/snow-survey/trends` give
per-course record length, max/mean/median SWE and depth, and Mann-Kendall
trend tests with Sen's slopes — exposed as `get_snow_survey_stats()` and
`get_snow_survey_trends()`, and useful as an independent cross-check on
course metadata.

**Beyond snow.** The same API serves hydrometric (132 river/stream sites),
groundwater (81 wells) and water-quality data.  None of it is ingested here
— the archive's CSV schema is snow-only (see [§7.4](#74-csv-storage-scope))
— but `YukonClient.get_locations()` and `get_timeseries()` will list those
series if you want them.

**Links**
- Water Data Explorer: https://service.yukon.ca/water-data/shiny/
- API v2 docs: https://service.yukon.ca/water-data/api/v2/__docs__/
- Open Yukon — Snow Survey Network: https://open.yukon.ca/data/yukon-snow-survey-network
- API and Explorer source: https://github.com/YukonWRB/YGwater
- Database source: https://github.com/YukonWRB/AquaCache
- Licence: https://yukon.ca/en/your-government/open-government/open-government-licence-yukon
- Snow surveys and water supply forecasts: https://yukon.ca/en/science-and-natural-resources/water/snow-surveys-and-water-supply-forecasts

#### Data Sources and Access Methods

| Tool / Source | Type | Description |
|---|---|---|
| AquaCache API v2 | Primary API | Open CSV/JSON REST API, no key. Catalogue via `/locations` and `/timeseries`, values via `/timeseries/measurementsDaily`. **Used by this project.** |
| Water Data Explorer | Web | Interactive Shiny app for browsing and downloading (browser only — Cloudflare JS challenge). |
| Open Yukon | Web | Dataset landing pages and historical bulletin PDFs. |
| AquaCache (upstream) | Database | The open-source R/Postgres project the API is built on. |
| YGwater (upstream) | Code | The R package holding the API (plumber) and the Explorer (Shiny). |

### 6.10 Hydro-Québec (HQ)

> **Licence: CC BY-NC 4.0 — attribution required, no commercial use.**
> This is the only network in the archive whose data may not be reused
> commercially. Attribute "Hydro-Québec" and link the
> [dataset page](https://donnees.hydroquebec.com/explore/dataset/donnees-hydrometeorologiques/).
> Every Hydro-Québec feature carries `license`, `license_url` and a note
> saying so, and its `data_provider` names the licence.

**Data source:** Hydro-Québec open data (Opendatasoft), dataset
`donnees-hydrometeorologiques`
**Client:** `hydroquebec`
**Stations:** about 95 GMON SWE sensors and about 137 stations with snow
depth (counts from the client's live check, 2026-10-14)
**Coverage:** Hydro-Québec's hydroelectric watersheds — Côte-Nord,
Nord-du-Québec, Mauricie, Outaouais, Saguenay–Lac-Saint-Jean
**Period of record:** from this archive's first nightly refresh
(October 2026) — see below
**Temporal resolution:** SWE published hourly, changing every 6 h; snow depth
hourly
**Operator:** Hydro-Québec

**The feed keeps only a rolling ~10 days, with no archive endpoint.** This
archive is therefore the record: each night's values are *merged* into the
station's CSV instead of replacing it (DESIGN.md §6.3), and a night the
pipeline misses is lost for good. The nightly job runs Hydro-Québec even when
the inventory rebuild fails, and a refresh that returns nothing raises an
error annotation on the workflow run. GMON history before October 2026 is in
CanSWE (Vionnet et al., [Zenodo](https://doi.org/10.5281/zenodo.4734371)),
under `HQ-…` ids; it is not yet linked here.

**Daily values.** Hydro-Québec publishes no daily product. The archive stores
the client's aggregation: the **last valid value of the America/Toronto local
day** for both SWE and depth (`daily_provenance: resampled_hourly`). The
current local day is left out until it is complete. The probe needs about 30
days before a new station counts as `daily_or_better`, so the first stations
reach the map around mid-November 2026.

**Listed is not reporting.** The feed lists a variable for a station whether or
not it has sent a value. A station is a daily candidate only once its SWE or
depth series has a valid value in the current window. In October 2026 three
stations (Bernard (ULaval), Barrage Robert-Bourassa, La Grande-4 Est) listed
snow depth with no value ever, and appeared on the map with no data behind
them. A station whose values are all nulled (depth sensors reporting only
negative noise over bare ground) gets no CSV until a valid value arrives: the
refresh never writes a CSV with no values in it.

**Snow variables:**

| Variable (native label) | Native units | Stored as |
|---|---|---|
| Équivalent en eau de la neige (GMON passive gamma) | mm | `wteq_cm` (÷ 10) |
| Épaisseur de neige | cm | `snwd_cm` (as-is) |

**Caveats.** Early-season GMON readings can be spurious over bare ground (the
client saw one station alternating 0 / 75 mm every 6 h with depth near zero),
so cross-check SWE against depth before trusting autumn values. Depth hovers
around zero with negative noise, which the client nulls. Elevation is missing
for most non-SWE sites (null, never 0).

**Links**
- Dataset: https://donnees.hydroquebec.com/explore/dataset/donnees-hydrometeorologiques/
- Licence: https://creativecommons.org/licenses/by-nc/4.0/

### 6.11 Alberta River Basins (ARB)

**Data source:** Alberta River Basins (rivers.alberta.ca) — the endpoints
the public page's own JavaScript calls; there is no documented API
**Client:** `alberta`
**Stations:** 291 snow stations (2026-10-21): 99 archived (automated SWE or
depth, not mirrors), 77 BC Snow Survey / SNOTEL mirrors (inventory only),
and the rest manual snow courses (periodic)
**Coverage:** Alberta Rockies, foothills and plains
**Period of record:** AEPA pillows from the 1980s (Sunshine Village SWE from
1984)
**Temporal resolution:** 15-minute native; daily = AEPA's own `A.DayMean`;
snow courses periodic
**Operator:** given by the station-name suffix — `EPA` (Alberta Environment
and Protected Areas), `MSC`, `Merchant`, `AGI`, `PC`, `FP`, … `operator` is
filled only where the client expands the suffix unambiguously; the raw
suffix is kept as `operator_code`.

**Licence.** None is stated. The page's download disclaimer says the data are
provisional, generated by remote equipment that may not be under Government
of Alberta control, not reviewed, and may change; use is at your own risk.
The data are not published on open.alberta.ca, so the Open Government
Licence – Alberta has not been verified to cover them. Every feature carries
a note saying so.

**Mirrors are inventoried, not archived twice.** Alberta River Basins
republishes BC Snow Survey and NRCS SNOTEL stations that this archive
already holds through `databc` and `awdb`. They are recognised by the name
suffix (`- BC`, `- Snotel`) or, for the BC pillows the app lists without a
name, by the province/state they report (BC, MT). A mirror keeps
`daily_or_better: false`, is never fetched, and links its twin in
`mirror_of` (`{code, client, distance_m}`; a DataBC twin is also matched by
its station number). 18 unnamed BC pillows have no coordinates and are
dropped from the merged inventory like any invalid-coordinate station.

**Codes are namespaced: `ARB-<station number>`** (e.g. `ARB-05BB803`), with
the bare number in `alberta_station_id`. Alberta's numbers are the source
agencies' own, so a bare `1A01P` is also DataBC's code. On 2026-10-22, the
first night with Alberta, 34 mirrors shared DataBC's codes. That broke the
Pages Zarr build, and the nightly refresh stamped 11 mirrors as daily from
DataBC's CSVs. Codes must be unique across all clients; the inventory
contract test checks it.

**AEPA's pillows also appear through AWDB** as Manual SNOTEL partner stations
(`05BB803_AB_MSNT` and 15 others), but AWDB's copies only start in July
2024, while AEPA's own records go back to the 1980s. Both access paths are
archived and cross-linked by `possible_duplicates` (DESIGN.md §5); for
history, use the `alberta` one.

**Snow variables:**

| Parameter | Native units | Stored as |
|---|---|---|
| `SW` (snow pillow) | mm | `wteq_cm` (÷ 10), AEPA's `A.DayMean` |
| `SD` (ultrasonic) | cm | `snwd_cm`, AEPA's `A.DayMean` |
| `SW-SS`, `SD-SS` (snow survey) | mm, cm | not archived (periodic) |

Timestamps are MST (UTC−7) all year. Elevation is not published (null).

**Links**
- Alberta River Basins: https://rivers.alberta.ca/
- Government of Alberta disclaimer: https://www.alberta.ca/disclaimer.aspx

### 6.12 SLF — IMIS automatic stations and manual study plots (Switzerland)

**Data source:** WSL Institute for Snow and Avalanche Research SLF —
[measurement-data.slf.ch](https://measurement-data.slf.ch/) file service
(one CSV per station, whole record, rebuilt daily), plus EnviDat for GCOS
**Client:** `slf` (three datasets, one client)
**Stations (2026-10-21):** 179 IMIS stations (141 active) and 135 study
plots (100 active), all archived; 11 GCOS SWE sites, inventory only
**Coverage:** Swiss Alps and Jura; IMIS mostly 2,000–3,000 m
**Period of record:** study plots from the 1930s (Weissfluhjoch from 1936);
IMIS from 1992
**Temporal resolution:** daily (IMIS also serves 30-minute data, not
archived)
**Operator:** WSL SLF

**Depth only.** Neither network measures SWE, so their CSVs carry `snwd_cm`
and an empty `wteq_cm`. The only open SWE is GCOS's manual snow pit about
every two weeks (`SLF-GCOS-…`, periodic: inventoried, not archived). New-snow
series (`HN_1D`, `HNW_1D`) are listed in `data_variables` but not archived;
IMIS `HN_1D` is SNOWPACK model output, not a measurement.

| Dataset | Code | `network_code` | Daily value | DOI | Licence |
|---|---|---|---|---|---|
| IMIS | `SLF-IMIS-<id>` (e.g. `SLF-IMIS-WFJ2`) | `IMIS` | ultrasonic HS, median over the last 24 h | [10.16904/envidat.406](https://doi.org/10.16904/envidat.406) | CC BY 4.0 |
| Study plots | `SLF-SP-<id>` (e.g. `SLF-SP-5WJ0`) | `BEOB` | manual morning HS reading | [10.16904/envidat.408](https://doi.org/10.16904/envidat.408) | CC BY 4.0 |
| GCOS | `SLF-GCOS-<id>` | `GCOS` | — (periodic SWE and HS) | [10.16904/15](https://doi.org/10.16904/15) | ODbL 1.0 + DbCL 1.0 |

**Codes carry a dataset prefix** because SLF's ids (`ADE2`, `5WJ0`) could
collide with other networks' codes; SLF's own id is kept as
`slf_station_id` and the dataset as `slf_dataset`. An IMIS station and a
study plot can share a site (Weissfluhjoch `WFJ2` / `5WJ0`); they are
separate access paths and are cross-linked by `possible_duplicates`.

**Attribution.** CC BY 4.0: credit "WSL Institute for Snow and Avalanche
Research SLF" with a link to www.slf.ch and cite the dataset DOI. SLF's
terms also ask users not to overload its infrastructure; the nightly
refresh downloads one file per station.

**Links**
- SLF Data Service terms: https://www.slf.ch/en/services-and-products/slf-data-service/
- IMIS files: https://measurement-data.slf.ch/imis/
- Study-plot files: https://measurement-data.slf.ch/study-plot/
- GCOS SWE data: https://www.envidat.ch/dataset/gcos-swe-data

### 6.13 SNIH — Argentine snow pillows (RHN / RMET)

**Data source:** Sistema Nacional de Información Hídrica (SNIH), Base de
Datos Hidrológica Integrada — the ASP.NET page methods behind the public map
(no documented API)
**Client:** `snih`
**Stations (2026-10-21):** 51 with a snow parameter; 35 snow pillows
archived (29 reporting raw telemetry in the last 30 days); the rest are
manual snow courses or river/weather stations with no snow values
(inventory only)
**Coverage:** the Argentine Andes, Jujuy to Santa Cruz (24–52° S) — the
first Southern Hemisphere SWE in the archive
**Period of record:** validated daily SWE from 1989 (Toscas, Laguna Atuel);
raw telemetry to the present
**Operator:** not stated per station; `network_name` is the network SNIH
names — Red Hidrológica Nacional (`RHN`) or Red Meteorológica RMET (`RMET`)

**Licence.** SNIH's terms of use (https://snih.hidricosargentina.gob.ar/Terminos.aspx):
the data are public and free, and any use is allowed, including commercial
use and redistribution, provided users cite SIPH and/or the contributing
network, state the date of the last update, and keep the original meaning
and the source metadata.

**Two products, never mixed.** Validated daily pillow SWE ends in 2023–2024
at every station, and the ten RMET pillows (2024–2026) have none.
Everything after that is raw, unvalidated telemetry every 4–6 hours. Each
station's CSV holds the validated record up to `snih_validated_through`, and
raw-derived daily values only after it. `daily_provenance` is
`resampled_sub_daily` when raw days are present, `native` when the CSV is
validated only.

**Raw telemetry is filtered.** It is noisy: 10 mm steps, long runs of 0, and
spikes (Laguna Diamante reached 14,370 mm). Before resampling, the pipeline
drops any reading that jumps more than 5 cm away from *both* neighbours in
the same direction; each day becomes the median of the rest; and a day that
leaves both neighbouring days by more than 15 cm is dropped. A level shift
that persists is kept. Runs of 0 are kept: they cannot be told apart from
bare ground.

**Codes** are `SNIH-<Codigo>` (e.g. `SNIH-19145`, Toscas), because SNIH's
bare integer codes could collide with other networks'. Elevation is missing
(`-999` or `0`) at 22 stations and is null there, never 0.

| Parameter | Native units | Stored as |
|---|---|---|
| 73 Altura E.A.N. en Snow Pillow | mm | `wteq_cm` (÷ 10) |
| 70 / 72 / 74 (snow course depth, density, SWE) | cm, g/cm³, mm | not archived (periodic) |

**Links**
- SNIH portal: https://snih.hidricosargentina.gob.ar/
- Terms of use: https://snih.hidricosargentina.gob.ar/Terminos.aspx

### 6.14 CEAZA-Met (Chile)

> **Datos provistos por el laboratorio de meteorología CEAZA** —
> [www.ceazamet.cl](https://www.ceazamet.cl/). This attribution, with the
> link, is what CEAZA-Met's terms of use ask for. Every CEAZA feature
> carries it in `notes` and `data_provider`.

**Data source:** CEAZA-Met web service (`pop_ws.php`: `GetListaEstaciones`,
`GetListaSensores`, `GetSerieSensor`)
**Client:** `ceaza`
**Stations:** the 17 CEAZA-Met stations with a snow sensor (10 reporting in
October 2026), out of about 95
**Coverage:** the high Andes of Coquimbo and Atacama, 30–32° S,
2,284–4,306 m
**Period of record:** snow from about 2011
**Temporal resolution:** daily = the service's mean over the UTC−4 day
**Operator:** the station owner the service names (CEAZA, INIA, DGA, IEB,
ULS); other owner codes are kept as `owner_code` only

**Registration first.** CEAZA-Met's terms ask every user to request a user
name by e-mail before downloading. Until the `CEAZA_USER` repository secret
holds that user name, the nightly job skips CEAZA entirely — station list
and data — with one log line. Once set, it is passed to the service as
`user=`.

**One sensor per variable per date.** Some stations have two sensors of one
type that disagree (El Tapado SWE by a median 15 mm; Llano de Las Liebres
snow weight by 32 kg/m²) or a replacement (El Tapado depth: `TPFSNOWD` to
2023, `TPFANSHM31` from 2018). The archive uses the sensor with the newest
last reading for its whole period; an older sensor fills only the dates
before that period began. `ceaza_sensor_plan` on each feature lists the
sensor and dates used for each variable.

**Snow variables.** Depth `ani_cm`; SWE from `ae_mm` (mm ÷ 10), `ae_cm`, or
snow weight `pnkg` (kg/m², which is mm of water, ÷ 10). The values are raw
logger output, not quality controlled; CEAZA-Met's coordinator advises
reviewing them before use, snow depth above all (e-mail, 2026-10-23). The
client nulls values outside 0–15 m; negatives are nulled, not set to zero.

**Spike filter (pipeline layer).** A day that leaves both neighbouring days
by more than 50 cm of depth or 15 cm of SWE, in the same direction, is
dropped (`CEAZA_DAILY_SPIKE_CM`); a level shift that persists, such as a
storm, is kept, and a value next to a missing day is never judged. The
filter runs over each station's whole merged series every night, so a spike
on the last day of one night's window is dropped the next night, once its
right-hand neighbour exists. Dropped values go to the revision log as
`removed`.

**Request volume.** CEAZA-Met allows registered users **at most one year
per request** (e-mail from its coordinator, 2026-10-23), so every series
request is split into one-year windows (`CEAZA_MAX_REQUEST_DAYS`). A
station's first refresh fetches its full record; after that, each night
fetches the last 90 days and merges them in. CEAZA occasionally fixes a
series by hand; a fix older than 90 days is not picked up. Estimated from
the client's documented sensor list (about 24 sensor periods in the plan,
10 stations reporting):

| | Requests | Volume |
|---|---|---|
| Nightly, steady state | about 16: station and sensor lists twice (inventory, then refresh), plus about 12 series | about 0.5 MB |
| First run (backfill, once) | about 150, one per sensor period and year | about 13 MB |

**Links**
- CEAZA-Met: https://www.ceazamet.cl/
- Web service documentation and terms of use: https://www.ceazamet.cl/ws/pop_ws_doc.php

### 6.15 FMI — Finnish weather, climate and precipitation stations (FMI_AWS / FMI_AIRP / FMI_CLIM / FMI_WS / FMI_PRCP)

> Finnish Meteorological Institute open data, **CC BY 4.0**
> ([licence](https://en.ilmatieteenlaitos.fi/open-data-licence)). Attribute
> "Finnish Meteorological Institute".

**Data source:** FMI open-data WFS (`fmi::ef::stations`,
`fmi::observations::weather::daily::timevaluepair`); elevations from FMI's
public station table
**Client:** `fmi`
**Stations:** 2,458 in November 2026 (255 active): every station of FMI's
five snow-depth networks, open and closed — automatic weather stations
(`FMI_AWS`, 259), airport weather stations (`FMI_AIRP`, 24), climate
stations (`FMI_CLIM`, 24), manned weather stations (`FMI_WS`) and
precipitation stations (`FMI_PRCP`) — plus 194 weather and precipitation
stations that only FMI's public station table lists. `network_code` is the
station's main network; `fmi_networks` lists all of them. Codes are
`FMI-<fmisid>`.
**In the inventory:** only the 907 that have daily snow depth on at least
one sampled day. The other ~1,550 have no snow series in the service at
all (mostly closed precipitation stations), so they do not qualify
(DESIGN.md §1) and are left out. Of the 907, 905 pass the daily probe
(2026-11-04), and 163 of those reported in the last week; the rest are
closed stations with a historical daily record.
**Positions:** from the WFS station list (ETRS89). For the table-only
stations the table rounds to 0.1°, so the exact position an observation
response gives is used instead (`fmi_position_source: observations`, 111
stations); the 83 never seen in a response keep the rounded one, with a
note. Table-only stations have years, not dates, for their period
(`fmi_begin_year`, `fmi_end_year`).
**Coverage:** Finland, 59.5–70.1° N; also about 20 stations closed by
1946 in the areas ceded in 1944 (Petsamo, Salmi, Suojärvi; `state` is
still `FI`, as the source has it) and FMI's Antarctic station Aboa
(`state: AQ`)
**Period of record:** daily snow depth from 1895 at Helsinki Kaisaniemi
and the 1910s at Sodankylä; most stations from 1959
**Temporal resolution:** daily. At automatic stations a value is the
06:00 UTC reading of its day (checked first-hand against the hourly
series); at manual stations it is the observer's reading, at a time the
service does not state (`day_convention: unknown`).
**Operator:** Finnish Meteorological Institute (the four networks read are
FMI's own; third-party networks are not read)

**Status.** FMI's station list calls a station active while any of its
networks is open, so airports that stopped measuring snow depth between
1985 and 2010 read as active. A station is `Active` here only if FMI lists
it as active and it reported snow depth within the last 365 days
(`FMI_ACTIVE_DAYS`); FMI's own status is kept as `fmi_listed_status`.

**Snow depth only.** FMI publishes no SWE through this service; Finnish
snow-course SWE is Syke's, and Sodankylä's research SWE record is on FMI's
separate LITDB portal. `wteq_cm` is always empty.

**Snow-free ground.** FMI codes snow-free ground as `-1`. The archive
writes it as `0` cm; the client's `include_flags=True` marks those values
`snow_free`. FMI does not document the code; it is read off the data
(every daily value in Finland on 2024-07-01..10 was `-1`).

**Finding the stations with data.** One unknown station makes the service
reject a whole request, and checking 2,244 ids one batch at a time takes
over half an hour. Instead, the inventory step samples days: a
whole-Finland request for one day returns only the stations with a value
that day (~1 MB). The first run samples 15 January of 1880–1958 and the
15th of January, March, May and November since 1959 (~350 requests,
about 3 minutes; `fmi_sample_days`); each station's verdict is then carried forward from the
previous `data/inventories/fmi_stations.geojson`, and later runs sample
only the last two days, so a station that starts reporting is picked up.
A station whose whole record falls between sampled days would be missed.

**Request volume.** FMI allows 20,000 requests a day and 600 per 5
minutes; the client spaces requests 0.5 s apart. Data is fetched with
whole-Finland bbox requests, one per 366 days, because the service's
`fmisid` parameter rejects hundreds of stations whose data the bbox query
returns: fetched by id, a first full refresh on 2026-11-04 got values for
283 of 907 stations; by bbox, all 907. A station's first refresh fetches
its whole record; after that each night fetches the last 366 days, one
request, and merges them in (`FMI_LOOKBACK_DAYS`). A revision older than a
year is not picked up.

| | Requests | Volume |
|---|---|---|
| Nightly, steady state | 2 station-list and 2 sample requests (inventory), then 1 data request | ~25 MB |
| First run (backfill, once; measured 2026-11-04) | ~350 sample requests (2.8 min), then one per year since the earliest station (9.3 min) | 907 CSVs, 151 MB; 905 pass the daily probe |

**Links**
- Open-data WFS manual: https://en.ilmatieteenlaitos.fi/open-data-manual-fmi-wfs-services
- Licence: https://en.ilmatieteenlaitos.fi/open-data-licence
- Station table: https://en.ilmatieteenlaitos.fi/observation-stations

### 6.16 USGS — snow and meteorological stations (USGS)

> USGS Water Data APIs, **public domain** (US government data; the DOI
> record says CC0 1.0). Cite "USGS Water Data for the Nation",
> [doi:10.5066/F7P55KJN](https://doi.org/10.5066/F7P55KJN).

**Data source:** USGS Water Data OGC API v1
(<https://api.waterdata.usgs.gov/ogcapi/v1>; collections
`time-series-metadata`, `monitoring-locations`, `continuous`, `daily`)
**Client:** `usgs` (easysnowdata's `USGSClient`; no account, an optional
API key in `API_USGS_PAT` raises the rate limit)
**Stations:** 37 USGS monitoring locations with a SWE or snow-depth series
(December 2026; 22 active, i.e. a series ending within 90 days). Most are
Next Generation Water Observing System (NGWOS) meteorological stations in
the Colorado headwaters (16), which measure SWE, depth, snow density and
liquid water content every 15 minutes or hourly. The rest are highway and
road-salt study sites in Connecticut, Massachusetts, New York and Rhode
Island (depth only), Biscuit Brook in the Catskills (gamma SWE), Tepee and
Sheep Creek in Wyoming, single sites in California, Nevada and New Mexico,
and a few sites with only field-measured depth.
Codes are `USGS-<site number>`. NRCS's AWDB does not carry them.
**In the archive:** 32 daily-or-better candidates; 31 pass the daily probe
(2026-12-12). Sheep Creek (WY) has six weeks of data so far and fails it.
The six non-candidates have field measurements only.
**Period of record:** depth from 2001 (Tijeras, NM); hourly SWE from 2021
(Senator Beck, CO); most NGWOS stations from 2022–2023
**Temporal resolution:** two stations have a USGS daily depth series
(Cambridge Reservoir, MA, a daily maximum; Hardscrabble Creek, NV, a daily
mean, 2016–2019), used as is (`usgs_daily_source: native`, `day_convention: unknown`:
the API does not state the day boundary). The other 29 have no USGS daily
series: their daily value is the mean of the on-the-hour readings over the
station's local **standard-time** day (`usgs_daily_source:
resampled_hourly`, `daily_provenance: resampled_hourly`,
`day_convention: mean of day UTC-07:00` in Colorado). The current local day
and the first local day of each request are left out, because they are
incomplete.
**Operator:** U.S. Geological Survey (the client names the operator only
where the monitoring location's agency is the USGS)

**Two sensors for one variable.** Biscuit Brook has two SWE series (the
potassium and thallium channels of a gamma sensor). The archive takes the
USGS primary series first and fills its gaps from the second
(`usgs_first_sensor`).

**Provisional data.** Most recent values are provisional and not yet
reviewed by the USGS. Isolated one-day spikes are dropped with the CEAZA
filter (§6.14); sustained artefacts are not (§9.9). Each night re-reads the
last 60 days (`USGS_LOOKBACK_DAYS`) and merges them in, so revisions inside
that window reach the revision log; a value the USGS later deletes stays in
the archive.

**easysnowdata version.** `USGSClient` is newer than the pinned
easysnowdata (0.3.8). Until the pin reaches the release that has it, the
nightly inventory step carries `data/inventories/usgs_stations.geojson`
forward and the USGS fetch job logs a warning and refreshes nothing; the
CSVs committed on 2026-12-12 stay as they are.

| | Requests | Time |
|---|---|---|
| Nightly, steady state | 4 station-list requests (inventory), then one data request per station | ~10 s |
| First run (backfill, once; measured 2026-12-12) | one per station and 1000-day window | 5 min; 32 CSVs, 0.7 MB |

**Links**
- API documentation: https://api.waterdata.usgs.gov/docs/ogcapi/
- API key sign-up: https://api.waterdata.usgs.gov/signup/
- NGWOS: https://www.usgs.gov/mission-areas/water-resources/science/next-generation-water-observing-system-ngwos
- Citation: https://doi.org/10.5066/F7P55KJN

---

## 7. Data Access Methods and Design Philosophy

### 7.1 Client architecture

Each data source has a dedicated client module.  They live in
[easysnowdata](https://github.com/egagli/easysnowdata) as of September 2026
(DESIGN.md §2); this repo imports them, and DESIGN.md §3 is still their
contract:

```python
from easysnowdata.stations.clients.awdb   import AWDBClient
from easysnowdata.stations.clients.cdec   import CDECClient
from easysnowdata.stations.clients.databc import DataBCClient
from easysnowdata.stations.clients.nve    import NVEClient
from easysnowdata.stations.clients.yukon  import YukonClient
```

Their API reference is
[`easysnowdata/stations/clients/README.md`](https://github.com/egagli/easysnowdata/blob/main/easysnowdata/stations/clients/README.md)
and their tests are that repo's `tests/stations/`.  easysnowdata also wraps
them in a higher-level API (`easysnowdata.stations.inventory()` / `load()`)
that returns GeoDataFrames and xarray Datasets; this pipeline uses the raw
dict-record layer underneath.

**Invariants across all clients** (normative version in
[DESIGN.md](DESIGN.md) §3):
- `get_data()` returns flat record dicts; callers choose pandas/xarray.
  (DataBC additionally offers a pandas-DataFrame convenience layer for
  its bulk CSV files.)
- Metric-first: every value is metric — cm for SWE and snow depth, °C for
  temperature, mm for precipitation, km/h for wind.  No imperial
  passthrough.
- Missing values normalised to `None` / `NaN`.
- Errors raise `{Client}Error(Exception)` with descriptive messages;
  unknown variables and unsupported intervals raise too (no silent
  fallbacks).
- Sub-daily records carry a `datetime` key alongside `date`.
- `get_data(..., include_flags=True)` adds a `flag` key to each value record.

### 7.2 Variables and flags

Each client module exposes:
- **`SENSORS` / `VARIABLES`** — dict mapping variable codes to metadata
  (name, native units, output units, description).
- **`DATA_FLAGS`** — dict mapping flag codes to human-readable
  descriptions (empty for AWDB, which returns no per-value flags).
- CDEC additionally exposes **`DURATION_CODES`** (its native duration
  vocabulary).

These are importable for documentation and downstream use:

```python
from easysnowdata.stations.clients.cdec import CDECClient
from easysnowdata.stations.clients.cdec.cdec_client import SENSORS, DATA_FLAGS

print(SENSORS[82])
# {'name': 'Snow Water Content (Adjusted)', 'short_name': 'SNO ADJ', ...}
```

### 7.3 Snow course / periodic data

Clients can retrieve all available intervals including periodic snow course
measurements.  Example — CDEC monthly (note: monthly aggregation unavailable
for sensors 3/18/82; use daily with sparse records):

```python
client = CDECClient()
courses = client.get_snow_courses()  # CCSS course list
records = client.get_data(
    station_ids=["QUA", "BLC"],
    variables=["swe"],
    interval="daily",
    begin_date="1981-10-01",
)
```

For BC snow courses (periodic survey data):

```python
client = DataBCClient()
records = client.get_data(
    station_ids=["1A06A", "1A10"],
    variables=["swe", "snwd", "density", "snow_line"],
    interval="periodic",
    include_flags=True,   # includes survey_code quality flag
)
```

For Yukon snow courses (periodic 10-point surveys back to 1964):

```python
client = YukonClient()
rows = client.get_snow_survey_data(
    station_ids=["08AA-SC01"],   # Canyon Lake Snow Course
    include_flags=True,          # "Actual" vs "Estimated SWE"
)
apr1 = [r for r in rows if r["survey_period"] == "01-Apr"]
```

### 7.4 CSV storage scope

**Per-station CSVs (`data/stations/*.csv`) contain only:**
- Daily SWE (`wteq_cm`)
- Daily snow depth (`snwd_cm`)

Snow course/periodic data, hourly data, other variables (temperature,
precipitation, soil moisture), and data flags are NOT stored in CSVs.  Use
the client APIs directly for those.

---

## 8. Usage Examples

### 8.1 Rebuild the archive locally

```bash
pixi run fetch-stations
pixi run fetch-data
pixi run live-map
```

### 8.2 Inspect station inventory in Python

```python
import geopandas as gpd

gdf = gpd.read_file("all_snow_stations.geojson")
# Probe-verified daily stations from a single client
cdec = gdf[(gdf["client"] == "cdec") & gdf["daily_or_better"]]
print(cdec[["code", "name", "operator", "has_daily_swe", "has_daily_snwd"]].head())
```

### 8.3 Read one station CSV

```python
import pandas as pd

df = pd.read_csv("data/stations/303_CO_SNTL.csv", parse_dates=["date"])
print(df[["wteq_cm", "snwd_cm"]].describe())
```

### 8.4 Load the snapshot bundle

For the daily archive and partial reads prefer the chunked store (§5.4);
this route downloads the whole bundle of the latest snapshot release.

```bash
curl -sSL -o all_station_csvs.tar.xz \
  https://github.com/egagli/global_snow_networks/releases/latest/download/all_station_csvs.tar.xz
tar -xJf all_station_csvs.tar.xz -C /tmp
ls /tmp/stations | head
```

### 8.5 Fetch CDEC station data with flags

```python
from easysnowdata.stations.clients.cdec import CDECClient
from easysnowdata.stations.clients.cdec.cdec_client import SENSORS, DATA_FLAGS

client = CDECClient()

# Get full sensor inventory for a station
meta = client.get_metadata("QUA")
print(meta["sensor_inventory"])

# Fetch data with quality flags
records = client.get_data(
    station_ids=["QUA"],
    variables=["swe", "snwd"],
    interval="daily",
    begin_date="2023-10-01",
    end_date="2024-09-30",
    include_flags=True,
)
# records[0] → {"station_id": "QUA", "date": "2023-10-01",
#               "variable": "SNO ADJ", "type": "swe",
#               "value": 5.08, "units": "cm", "interval": "daily", "flag": "r"}
```

### 8.6 Fetch BC snow survey data

```python
from easysnowdata.stations.clients.databc import DataBCClient

client = DataBCClient()

# List all automated stations
asws = client.get_asws_stations(active_only=True)
print(len(asws), "active ASWS stations")

# Daily SWE + snow depth for two ASWS stations (values in cm)
records = client.get_data(
    station_ids=["1A01P", "1E08P"],
    variables=["swe", "snwd"],
    interval="daily",
    begin_date="2022-10-01",
)
print(records[0])

# Periodic snow course surveys for BC MSS stations
surveys = client.get_data(
    station_ids=["1A06A", "1A10"],
    variables=["swe", "snwd", "density"],
    interval="periodic",
)
print(len(surveys), "survey records")
```

### 8.7 Fetch NVE (Norway) snow data

```python
from easysnowdata.stations.clients.nve import NVEClient
from easysnowdata.stations.clients.nve.nve_client import VARIABLES, DATA_FLAGS

client = NVEClient()  # key resolved by easysnowdata's `nve` auth provider

# All NVE stations with snow parameters (daily_parameters shows which
# have daily series)
stations = client.get_all_stations(active_only=True)

# Daily SWE + snow depth with quality flags (values in cm)
records = client.get_data(
    station_ids=["12.142.0"],       # Bakko snow pillow
    variables=["swe", "snwd"],
    interval="daily",
    begin_date="2023-10-01",
    end_date="2024-06-30",
    include_flags=True,
)
# records[0] → {"station_id": "12.142.0", "date": "2023-10-01",
#               "variable": "swe_m", "type": "swe", "value": 0.0,
#               "units": "cm", "interval": "daily", "flag": "3"}
```

### 8.8 Fetch Yukon snow data

```python
from easysnowdata.stations.clients.yukon import YukonClient

client = YukonClient()   # no API key needed

# Every Yukon snow station: 92 courses + 9 automated + 8 ECCC
stations = client.get_all_stations()

# Daily SWE + snow depth from an automated snow-weather station (cm)
records = client.get_data(
    station_ids=["09AA-M1"],        # Tagish Meteorological, SWE since 1988
    variables=["swe", "snwd"],
    interval="daily",
    begin_date="2023-10-01",
    end_date="2024-06-30",
)
# records[0] → {"station_id": "09AA-M1", "date": "2023-10-01",
#               "variable": "swe_mm", "type": "swe", "value": 0.0,
#               "units": "cm", "interval": "daily",
#               "aggregation": "instantaneous", "timeseries_id": "20"}

# Hourly snow-pillow SWE with grade/approval/qualifier flags
hourly = client.get_data(
    station_ids=["09AA-M1"],
    variables=["swe"],
    interval="hourly",
    begin_date="2024-03-01 00:00",
    end_date="2024-03-02 00:00",
    include_flags=True,
)

# Per-course statistics and Mann-Kendall trends
stats = client.get_snow_survey_stats()
trends = client.get_snow_survey_trends()
```

---

## 9. Known Caveats

### 9.1 AWDB network label semantics

AWDB network codes can be semantically misleading:

- Some BC snow survey stations appear under `MSNT` ("Manual SNOTEL"), which
  does not reflect their actual operating programme.
- Some California CCSS stations also appear under `MSNT`.

This project preserves source-provided AWDB network codes exactly to avoid
introducing ambiguity.  The `client` and `data_provider` fields in
`all_snow_stations.geojson` distinguish access paths; `network_code`
reflects what AWDB reports, and `operator` is corrected only when a
uniquely matching native twin makes it certain (DESIGN.md §5).

### 9.2 Duplicate stations

The same physical station may appear multiple times in
`all_snow_stations.geojson` if accessible via more than one client.
This is intentional — each entry reflects a distinct data access path
with potentially different variables, QC levels, or metadata.  The
`possible_duplicates` field cross-links candidates (spatial +
name matching) so a single-entry view is one filter away.  Links are
published only between daily-or-better stations; pairs involving a
periodic site are matched internally (for operator borrowing) but not
annotated.

### 9.3 DataBC ASWS met variables with no archive

Daily SWE (SWDaily.csv), snow depth (SD.csv), air temperature (TA.csv), and
cumulative precipitation (PC.csv) have full historical archives.  Wind
direction, wind speed, wind gust, wind run, relative humidity, and barometric
pressure (UD, US, UP, UR, XR, PA) are available from the current season only —
no archive files exist for these variables.  For historical met analysis at BC
ASWS stations, contact BC Ministry of Environment or use the AQRT portal.

### 9.4 CDEC monthly data unavailability

CDEC's JSON data service does not return monthly aggregates for snow sensors
3, 18, or 82.  Use daily duration (`"D"`) for all CDEC snow data retrieval.

### 9.5 NVE parameter ID semantics and data glitches

NVE parameter IDs are easy to misread: **2001 is soil water**
(Markfuktighet), **2002 is snow depth** (Snødybde), and **2003 is SWE**
(Snøens vannekvivalent, native unit metres).  The NVE archive also
contains occasional extreme glitches that carry a "quality controlled"
flag (e.g. ~145 m SWE at station 123.93.0 in Jan 2018); the client
normalises values outside 0–15 m to null.  Only ~31 of NVE's ~1,880
snow-parameter stations have *daily* (1440-minute) series — the rest are
instantaneous/hourly-or-sporadic only and carry
`daily_or_better: false` (`--resample-probe` can promote genuinely
continuous ones — see §3.2).

### 9.6 Stations with invalid coordinates

- **Null-island placeholders** — e.g. CDEC's `TST` ("SNOW SURVEYS TEST
  STATION") sits at latitude/longitude (0, 0).  Features with missing or
  (0, 0) coordinates are excluded from `all_snow_stations.geojson`
  (but retained in the per-client GeoJSONs).
- **NVE Nepal cooperation stations** (drainage-basin group `1977.*`:
  Langtang and Mustang, SnowAMP project with ICIMOD/DHM) — HydAPI serves
  longitudes exactly 60° west of reality, which would render them in
  Africa.  The NVE client detects the known-wrong positions and falls
  back to hardcoded corrected coordinates (the Langtang positions are
  corroborated by the SnowAMP literature; the Mustang ones apply the
  same +60° correction but are unverified).  Corrected stations carry an
  explanatory `notes` entry.  If HydAPI ever starts reporting a position
  close to the correction, the upstream value is used.  Two river gauges
  in the group (`1977.1.5`, `1977.1.6`) have unfixable coordinates but
  no daily snow data, so they never reach the daily inventory.

### 9.7 Yukon AquaCache response quirks

- **Empty results arrive as a status envelope, not an empty CSV.**  A query
  matching no rows returns a `status,message` CSV with one informational
  row.  The client recognises and drops it, so it never surfaces as a bogus
  observation.
- **`/snow-survey/*` CSVs carry a quoted comment header** whose block ends
  with a line containing exactly `""`.  Filtering only on `line.strip()`
  treats that line as content and silently makes it the CSV header.
- **`/snow-survey/data` reports empty `units` for snow depth.**  The unit is
  cm, corroborated by the `/snow-survey/stats` field name `max_DEPTH_cm`.
  The client takes units from `VARIABLES`, never from the response.
- **`09DC-SC01` (Mayo Airport) is a composite placeholder** — present in
  `/locations` but absent from `/snow-survey/metadata`, with no survey rows
  of its own (its constituents `09DC-SC01A`/`B` hold the data).  Courses are
  therefore built from `/locations` so composites are not silently dropped.
- **Multiple series per parameter.**  A location can hold several series of
  the same parameter distinguished only by `aggregation_type` — ECCC daily
  air temperature exists as `minimum`, `maximum` and `(min+max)/2`.  Records
  carry `aggregation` and `timeseries_id` to disambiguate.  This does not
  affect the CSV archive, where each station has one SWE and one snow-depth
  series.
- **The Water Data Explorer is browser-only.**  It sits behind a Cloudflare
  JS challenge, so `station_url` points at the Explorer entry page rather
  than a per-station permalink, and `get_station_image_url()` always returns
  `None` — this source publishes no station imagery.

### 9.8 Yukon / ECCC provenance overlap

The eight `YKEC` stations are a Yukon-Government **mirror** of ECCC data, not
an independent observation network.  If a direct ECCC client is ever added,
it will duplicate these sites and should be de-duplicated by lat/lon plus
name — the same situation as BC and CCSS stations appearing under both
`awdb`/`MSNT` and their native clients (see [§9.2](#92-duplicate-stations)).

### 9.9 USGS provisional snow series with summer artefacts

At a few USGS stations, provisional data still holds values that cannot be
snow. They are archived as the USGS publishes them, because no documented
rule tells snow from sensor error, and the USGS may revise them. Checked
2026-12-12:

- **Cambridge Reservoir, MA (`USGS-422518071162501`)**: the 2026 daily
  depth maximum reads 70–150 cm from June to October. Earlier years have no
  summer values at all.
- **Needham, MA (`USGS-421650071120401`)**, **Vanderwhacker Brook, NY
  (`USGS-01315226`)** and **Ranch Creek Meadow, CO (`USGS-395448105453601`)**:
  depths of 5–85 cm in July and August.
- **Biscuit Brook, NY (`USGS-415937074301201`)**: the gamma SWE sensor
  jumps to tens of centimetres or metres for single days between May and
  October. The spike filter drops most of
  these, but not the three that sit next to a gap in the record (78 cm on
  2024-10-20, 539 cm on 2025-05-20, 77 cm on 2026-06-24).

The other Colorado NGWOS stations read 0 in July and August, apart from
late-lying snow at Senator Beck on 1–2 July 2023.

---

## 10. Provenance and Lineage

This repository is the fourth generation of an evolving effort:

1. **[snotel_ccss_stations](https://github.com/egagli/snotel_ccss_stations)**
   (2024, v1) — SNOTEL + CCSS daily CSVs readable straight off
   `raw.githubusercontent.com`, no API needed.  Frozen but citable
   (DOI [10.5281/zenodo.17246162](https://doi.org/10.5281/zenodo.17246162)).
2. **snotel_ccss_stations_v2** (early 2026) — rebuilt on the AWDB REST
   API with inline QC flags, per-station audit logs of NRCS retroactive
   corrections, and adaptive lookback.  Retired March 2026.  Its audit
   logs returned in October 2026 as the revision log (§5.5); inline QC
   flags are still open in
   [#24](https://github.com/egagli/global_snow_networks/issues/24).
3. **global_snow_point_obs** (March 2026) — an architecture spike
   sketching a unified API over ~29 networks; its registry-first design
   and "preserve source metadata, duplicates are intentional" principles
   carried into this repo's `DESIGN.md`.
4. **global_snow_networks** (this repo) — the combined probe-verified
   inventory, the daily CSV archive, and the live map. It began with five
   fully-implemented clients as well; in September 2026 those moved into
   [easysnowdata](https://github.com/egagli/easysnowdata) with their history
   (see [docs/EASYSNOWDATA_MIGRATION.md](docs/EASYSNOWDATA_MIGRATION.md)), so
   there is one copy of the access layer and this repo consumes it.

---

## 11. License and Citation

Data accessed from AWDB is public domain (U.S. Government).
BC snow survey data is published under the Open Government Licence — British
Columbia.
CDEC data is published by CA DWR.
NVE data is published under the Norwegian Licence for Open Government Data
(NLOD).
Yukon Water Data (AquaCache) serves other agencies' data beside the
Government of Yukon's own, and ownership is applied per measurement, so the
credit follows the owner (Ghislain de Laplante, AquaCache's developer,
2026-10-27). In this archive:
- **Government of Yukon data**, meaning the `YSS` snow pillows and snow courses, are
  published under the
  [Open Government Licence — Yukon](https://yukon.ca/en/your-government/open-government/open-government-licence-yukon).
  Credit them as: "Government of Yukon, Department of Environment, Water
  Science and Stewardship Branch. Contains information licensed under the
  Open Government Licence – Yukon."
- **The eight `YKEC` stations' snow depth is Environment and Climate Change
  Canada's**, mirrored into AquaCache. Credit ECCC, via Yukon Water Data
  (AquaCache), under the
  [Open Government Licence – Canada](https://open.canada.ca/en/open-government-licence-canada).

Every Yukon feature carries `data_owner` (the owner of its snow series, from
AquaCache's `/timeseries` `default_owner`), `license`, `license_url` and
`attribution`, and these say which of the two applies. An owner with no
licence recorded here gets the credit but no `license`, plus a warning at
build time.
**Hydro-Québec data is published under CC BY-NC 4.0: attribution required,
no commercial use.** Its stations' CSVs in this archive carry the same
restriction.
Alberta River Basins data carry no stated licence, only a disclaimer that
they are provisional and unreviewed (§6.11).
SLF IMIS and study-plot data are CC BY 4.0 (credit WSL SLF, cite the DOI);
the GCOS SWE data are ODbL 1.0 + DbCL 1.0 (§6.12).
SNIH data are free to use, including commercially, citing SIPH and/or the
network and the date of the last update (§6.13).
CEAZA-Met states no licence; its terms ask users to register and to credit
"Datos provistos por el laboratorio de meteorología CEAZA" with a link to
www.ceazamet.cl (§6.14).

### Citing this archive

Snapshots of the inventory and the daily CSVs are archived on Zenodo from
each `v*` release (`release-snapshot.yml`). The concept DOI
[10.5281/zenodo.22904253](https://doi.org/10.5281/zenodo.22904253) always
resolves to the newest snapshot; each release also has its own version DOI
(first snapshot `v2026.09.22`:
[10.5281/zenodo.22904254](https://doi.org/10.5281/zenodo.22904254)), which
is the one to cite when the exact data matter. `CITATION.cff` carries the
concept DOI. Cite the upstream providers below as well.

Suggested citations for source data:

> USDA Natural Resources Conservation Service (NRCS). Air and Water Database
> (AWDB) REST API v1. National Water and Climate Center, Portland, OR.
> <https://wcc.sc.egov.usda.gov/awdbRestApi/>

> California Department of Water Resources (CA DWR). California Data Exchange
> Center (CDEC). <https://cdec.water.ca.gov>

> BC Ministry of Environment. BC Snow Survey Network. BC Data Catalogue.
> <https://catalogue.data.gov.bc.ca>

> Norwegian Water Resources and Energy Directorate (NVE). HydAPI —
> hydrological API. <https://hydapi.nve.no/>

> Government of Yukon, Department of Environment, Water Science and
> Stewardship. Yukon Water Data (AquaCache) API. <https://service.yukon.ca/water-data/>
> (For the `YKEC` stations: Environment and Climate Change Canada, via Yukon
> Water Data (AquaCache).)
