# Design

This document is the **normative contract** for `global_snow_networks`. Every
other document — `README.md`, the client reference in easysnowdata, the
new-client issue template — defers to it; where they disagree, this file wins
and the others are bugs. That includes the clients themselves, which live in
easysnowdata now (§2): moving the code did not move the contract. Migration status toward this contract is tracked in
[docs/UNIFICATION_PLAN.md](docs/UNIFICATION_PLAN.md).

## 1. Purpose and scope

Document and provide access to **any public record of point observations of
SWE or snow depth** — any interval, any network, observed (never modeled). A
station qualifies for the inventory if it has at least one SWE or snow-depth
series. Snow courses, snow pits, and other periodic point observations are in
scope for *documentation and access*; the *daily pre-download archive and map
charts* are restricted to stations with daily-or-better data (§4).

## 2. The three layers

1. **Clients** (`easysnowdata.stations.clients`) — pure data access. A
   client can retrieve **any met variable the source serves, at any interval
   the source serves** (sub-hourly included where available). Clients know
   nothing about GeoJSONs, CSVs, or the map. This layer
   [moved into easysnowdata](https://github.com/egagli/easysnowdata) in
   September 2026 with its history and its dict-record API; this repo imports
   it. §3 is still its normative contract, and its tests are that repo's
   `tests/stations/`. **Fix a client there, not here.**
2. **Archive pipeline** (`scripts/create_all_stations_geojson.py`,
   `scripts/get_all_stations_data.py`) — builds the station inventory and
   pre-downloads daily-or-better SWE/snow-depth into per-station CSVs.
   Resampling, probing, retention, and provenance live here, never in
   clients.
3. **Visualization** (`scripts/generate_live_map.py`) — renders the inventory
   and archive. Contains no data-access or unit-conversion logic of its own.

## 3. Client contract

### 3.1 Module layout

Each source gets `easysnowdata/stations/clients/<name>/` containing
`__init__.py` and `<name>_client.py` defining `<Name>Client` and
`<Name>Error(Exception)`. Shared helpers (retry loop, date/list coercion,
bbox filtering, sentinel policy, interval enum, unit conversions) live in
that package's `_common.py` — never re-implemented per client.

### 3.2 Variable registry

Every client module exposes a `VARIABLES` dict keyed by the **native**
variable/sensor name (string). Each entry:

```python
"NATIVE_NAME": {
    "type": "<standardized type>",   # vocabulary below
    "units": "<native units>",       # what the source serves
    "output_units": "<emitted units>",  # what get_data() returns (§3.5)
    "description": "Human-readable description.",
    "notes": "",                     # caveats
    "source": "<endpoint or file>",  # where this variable comes from
}
```

**Type vocabulary:** `swe`, `snwd`, `snowfall`, `temp`, `temp_max`,
`temp_min`, `precip`, `precip_accum`, `rh`, `wind_spd`, `wind_gust`,
`wind_dir`, `wind_run`, `solar`, `baro`, `density`, `snow_line`,
`soil_moisture`, `other`.

`precip` is an **amount per interval** (a daily or hourly increment), so
summing or resampling it is meaningful. `precip_accum` is a **running gauge
total**: since the start of the water year (AWDB `PREC`), or since the gauge
was last emptied (CDEC sensor 2 `RAIN`, DataBC ASWS `PC`). The two are never
the same type. Consumers merge the native variables of one type, first
non-null winning, so a running total typed `precip` fills every missing
increment with the season so far: Paradise (`679_WA_SNTL`) WY2021 showed
2788.92 mm on a single day before easysnowdata split them. A source that
publishes only a running total (DataBC ASWS) serves `precip_accum` and no
`precip`.

**One statistic per type, per interval.** The same merge means that the
native variables a type resolves to must all be the same statistic at the
requested interval. Otherwise a gap in one is filled from another. `temp` is
the interval mean where the source has one (AWDB `TAVG`, CDEC 30 `TEMP AV`,
FMI `tday`) and the reading at sub-daily intervals (AWDB `TOBS`, CDEC 4
`TEMP`). It is never backed up by an instantaneous reading or by the day's
extremes, which are `temp_max` / `temp_min`. A client whose type maps to
different natives at different intervals resolves it per interval. A
native name asked for explicitly is passed on as given.

`snowfall` is **new snow accumulated over the interval, as a depth of snow**,
and is deliberately separate from `precip`. They are not the same quantity and
not interconvertible: 5 cm of new snow is roughly 5 mm of water, not 50 mm, so
a consumer that rescales one into the other is off by the snow-to-water ratio.
`snwd` is the depth of the snow *on the ground*; `snowfall` is what fell.

Every client also exposes `DATA_FLAGS` (flag code → description; empty dict
with a comment if the source has no flags).

### 3.3 Interval enum

One shared vocabulary, defined once in `easysnowdata.stations.clients._common`:

`periodic`, `monthly`, `semi_monthly`, `daily`, `sub_daily`, `hourly`,
`sub_hourly`, `instantaneous`, `annual`.

Clients map native duration codes to this enum and back. Values outside the
enum (e.g. a raw source duration string) must never leak into records or
artifacts.

### 3.4 Method contract

Required on every client:

```python
def get_all_stations(self, active_only: bool = False,
                     bbox: tuple[float, float, float, float] | None = None) -> list[dict]
```

Station dicts contain at minimum `station_id`, `name`, `latitude`,
`longitude`, `elevation_m`, `status` — snake_case, normalized, regardless of
what the source calls them. Source-specific extras ride along.

```python
def get_data(self, station_ids=None, variables=None, bbox=None,
             begin_date=None, end_date=None, interval="daily",
             include_flags=False) -> list[dict]
```

- Requires `station_ids` or `bbox` (else `ValueError`).
- `variables` accepts native names and standardized types; `None` means all
  **snow** variables (`swe` + `snwd`), not everything.
- Returns a flat list of records:

```python
{
    "station_id": str,
    "date":       str,          # "YYYY-MM-DD"
    "datetime":   str,          # ISO 8601 — REQUIRED for sub-daily intervals
    "variable":   str,          # native name
    "type":       str,          # standardized type
    "value":      float | None,
    "units":      str,          # emitted units (§3.5)
    "interval":   str,          # enum value (§3.3)
    "flag":       str | None,   # only when include_flags=True
}
```

```python
def get_metadata(self, station_id: str) -> dict
```

Includes the station's variable/series inventory.

### 3.5 Units: fully metric, explicit, obvious

Every value `get_data()` emits is metric, converted at the source. Canonical
emitted units by type:

| type | unit |
| --- | --- |
| `swe` | cm |
| `snwd` | cm |
| `snowfall` | cm |
| `temp*` | °C |
| `precip*` | mm |
| `rh`, `density`, `soil_moisture` | % |
| `wind_spd`, `wind_gust` | km/h |
| `wind_dir` | degrees |
| `wind_run` | km |
| `baro` | hPa |
| `snow_line` | m |
| `solar` | W/m² |

No imperial passthrough, ever. `units` is present on every record and states
the emitted unit.

### 3.6 No silent fallbacks

- Unknown variable name → raise `{Client}Error` (never "fetch everything").
- Unknown interval → raise `{Client}Error` (never "assume daily").
- Physically implausible values are nulled with a scoped, per-type clamp
  (e.g. SWE outside 0–15 m), never a blanket rule like "negative = invalid"
  (air temperature is legitimately negative).
- Missing values are `None`. Sentinels (−9999 family) are handled in
  `_common`.

### 3.7 Errors and retries

All source/API failures raise `{Client}Error` with a descriptive message.
Argument-validation failures raise `ValueError`/`TypeError`. The shared retry
loop handles transient HTTP errors and honours `Retry-After` on 429.

## 4. Daily semantics

- "Daily" in metadata means **truly daily native data**.
- Archive/map inclusion means **daily-or-better**: if the source serves
  native daily, use it — always, even when hourly also exists. The pipeline
  resamples (hourly/sub-hourly → daily) **only when no native daily series
  exists**, following the source's own daily convention where one exists,
  otherwise the mean over the station-local day. The convention used is
  documented per client.
- Inclusion is **probe-verified**: a station is marked daily-capable only
  after the pipeline has actually retrieved daily(-or-better) SWE or
  snow-depth values. Advertised sensor metadata and capability flags are
  hints, never the criterion.
- **No data, no daily flag.** An advertised candidate the source returns
  nothing for never gets a CSV; finalize marks it `daily_or_better: false`
  (`daily_verified: true`, a note). It stays a fetch candidate, so data that
  appears later is verified the same night. On 2026-11-05 this covered 237
  stations (207 CDEC, mostly monthly courses whose sensor list names snow
  sensors; 12 Alberta, 10 SLF, 6 DataBC, 2 AWDB) that had been counted as
  daily with nothing to chart.
- **Regular cadence required**: one-off or sporadic measurements are not
  "daily or better" regardless of how the source labels them. The probe
  requires a genuinely regular series (≥ 30 observations and ≥ 1 obs per
  3 days over the densest 90-day window; thresholds tunable). Irregular
  records classify as `periodic`.
- **Inactive stations with a regular daily record stay in** — pre-downloaded,
  archived and inventoried. Active status affects display metadata only,
  never inclusion. On the map they are hidden by default when their last
  daily value is older than the start of the earliest water year the map
  offers (1 October, two water years before the current one); a toggle
  shows them (§8). Decided 2026-11-05: 1,150 of 3,140 daily stations had
  no data in two years, 722 of them FMI.
- **A closed record must be daily in the snow season.** When a station's
  last row is more than two years old, the cadence test counts only its
  snow-season rows (November–April north, May–October south). Open records
  are spared, since a station installed this summer has only summer rows.
  FMI's snow-free code (-1, archived as 0 cm) had let four long-closed
  precipitation stations pass on summer zeros alone; no other network's
  verdict changed (checked 2026-11-05).
- Resampled stations carry provenance (`daily_provenance`: `native`,
  `resampled_hourly`, `resampled_sub_hourly`, `resampled_sub_daily` or
  `none`).
- **Validated and raw are never mixed within a period.** Where a source
  serves a validated daily record and, after it ends, only raw telemetry
  (SNIH), the archive uses the validated record up to its last date
  (`snih_validated_through`) and raw-derived daily values only after it.
  Raw values pass a pipeline-side spike filter first (documented in
  `scripts/get_all_stations_data.py`); clients stay pass-through.

### 4.1 What a dated value is (`day_convention`)

Networks do not agree on what a date means. A SNOTEL value dated D is the
00:00 PST reading that opens D; a CDEC value dated D is the 05:00 Pacific
reading of D; a DataBC value is the 16:00 UTC (08:00 PST) reading of D;
several networks store a mean over a local day instead of a reading. Two
values with the same date can be up to a day apart, which matters for
melt-onset and event timing more than for SWE totals.

Every feature carries `day_convention`, set from its client and network
(`DAY_CONVENTIONS` in `scripts/create_all_stations_geojson.py`). Grammar:
`instant HH:MM <zone>` (one reading at that clock time on the dated day),
`<mean|median|first|last> of day <zone>`, `manual morning reading`, or
`unknown` where no source states it. `<zone>` is an IANA name (DST applies)
or a fixed UTC offset.

| Client / network | `day_convention` | Source |
|---|---|---|
| AWDB SNTL, SNTLT, SCAN | `instant 00:00 UTC-08:00` (Alaska: `UTC-09:00`) | TSTool AWDB reference; client uses `periodRef=START` |
| AWDB COOP, MSNT | `unknown` | manual or mirrored records, time not stated |
| CDEC | `instant 05:00 America/Los_Angeles` | checked first-hand at Dana Meadows (daily = hourly 05:00), 2024-03 |
| CDEC without a daily snow sensor (`cdec_daily_source` resampled) | `mean of day America/Los_Angeles` | pipeline mean of CDEC's hourly or event readings, by the date CDEC gives each reading |
| DataBC ASWS | `instant 16:00 UTC` | client (`_DAILY_UTC_HOUR`) |
| NVE | `mean of day (boundary not documented)` | HydAPI resolution 1440 |
| Yukon | `mean of day UTC-07:00` | AquaCache `day_timezone` |
| Hydro-Québec | `last of day America/Toronto` | client aggregation of the hourly feed |
| Alberta | `mean of day UTC-07:00` | WISKI `A.DayMean` over the MST day |
| SLF IMIS | `median of 24 h, stamped 00:00 UTC` | SLF; its README says 06 UTC |
| SLF study plots | `manual morning reading` | SLF |
| SNIH | `first of day UTC-03:00 (validated); median of day UTC-03:00 (raw)` | client; pipeline spike filter |
| CEAZA | `mean of day UTC-04:00` | CEAZA web service |
| FMI automatic weather stations (`FMI_AWS`) | `instant 06:00 UTC` | checked first-hand: daily `snow` = hourly `snow_aws` at 06 UTC, Sodankylä and Helsinki, 15 days in 2024 |
| FMI manual stations (`FMI_CLIM`, `FMI_WS`, `FMI_PRCP`) | `unknown` | reading time not stated by the service |
| USGS with a USGS daily series (`usgs_daily_source` native) | `unknown` | the API does not state the daily values' day boundary |
| USGS without one (`resampled_hourly`) | `mean of day UTC-05:00` … `UTC-08:00` (the station's standard time) | pipeline mean of the on-the-hour readings (`usgs_daily_from_hourly`) |

The daily job starts at 17:00 UTC, after SNOTEL's midnight reading
(08:00 UTC), CDEC's (≈12:00–13:00 UTC) and DataBC's (16:00 UTC), so every
North American network's newest day is complete on the morning it is
measured. Until 2026-10 it ran at 07:30 UTC and caught CDEC and DataBC a day
late; nothing was lost, only latency differed. The monthly snapshot runs at
20:30 UTC on the 1st, after that day's refresh.

## 5. Station identity: network, operator, data provider

Three distinct concepts, three distinct fields:

- `network_code` — the monitoring program, **as the source states it**
  (SNTL, MSNT, CCSS, BCSS, …). Preserved verbatim, never semantically
  trusted (AWDB's "Manual SNOTEL" label on BC/CA partner stations does not
  mean NRCS operates them).
- `operator` — the agency maintaining the physical site. Corrected from
  source values **only when certain**; otherwise `null`. Never guessed.
- `client` — the module in this repo that retrieves the data (the access
  path). `data_provider` — the human-readable organization/portal behind
  that access path (e.g. "USDA NRCS AWDB", "CDEC").

The same physical station may appear once per access path — intentionally.
An access path is normally the client; where one client serves several
datasets with their own station ids (SLF's IMIS stations and manual study
plots), the dataset is part of it, so co-located SLF stations are
cross-linked too.
De-duplication is the consumer's job, but duplicates are annotated: a
`possible_duplicates` list (`{code, client, distance_m}`) cross-links
candidates found by spatial + name matching, and the map surfaces them.
Links are published only when **both** stations are daily-or-better —
duplicate notes exist to warn about the same site being charted twice,
and pairs involving a periodic station don't need the warning. The full
matching still runs internally (all pairs) to feed operator borrowing.

## 6. Artifact contract

### 6.1 `all_snow_stations.geojson` (combined inventory)

One file, **all** stations from all clients, including periodic sites.
All property keys are `snake_case`. Universal properties (present on every
feature; `null` when unavailable, never omitted):

`code`, `name`, `latitude`, `longitude`, `elevation_m`, `state`,
`network_code`, `operator`, `client`, `data_provider`, `status`,
`is_active`, `begin_date`, `end_date`, `earliest_record_date`,
`latest_record_date`, `station_url`, `station_image_url`,
`station_camera_url`, `notes`, `data_variables`, `has_daily_swe`,
`has_daily_snwd`, `daily_or_better`, `daily_verified`,
`daily_provenance`, `day_convention`, `possible_duplicates`, `metadata_fetched_at`,
`upstream_status`, `missing_upstream_since`.

`upstream_status` is `listed` when the station is in its source's current
station list and `missing` when it has vanished from it and is retained
under §6.4; `missing_upstream_since` is the first rebuild that missed it
(`null` while listed).

`has_daily_swe` / `has_daily_snwd` are **advertised** candidates,
rebuilt from source metadata on every inventory rebuild.
`daily_or_better` is the **probe's verdict** (`daily_verified` says
whether the probe has run); the probe's verdict is carried forward
across rebuilds and only the next probe changes it.  The fetch tries
every station where either signal is positive, so a station that newly
advertises daily data is probed even after a failed verification.

`data_variables` entries: `{name, type, interval, units, description, notes,
begin_date, end_date, n_obs}` — the last three `null` where the source
doesn't say. `interval` uses the §3.3 enum.

Client-specific extras are allowed but namespaced by convention
(documented per client in `README.md`).

### 6.2 Per-client GeoJSONs (`data/inventories/<name>_stations.geojson`)

The complete, unfiltered station list from each source — including periodic
sites — with all available source metadata. **Never pre-filtered to daily**
(that is the combined file's `daily_or_better` flag's job). Each file's
`metadata` block carries a `references` list of authoritative links (API
docs, portals, design reports).

### 6.3 Station CSVs (`data/stations/<code>.csv`)

Header `date,wteq_cm,snwd_cm`; missing values are **empty**, never the
string `nan`. Daily-or-better stations only. A response with no value in
either column writes no CSV: a file of dates and blanks would read as an
archived station. Flags, other variables, and
sub-daily data are not stored — use the clients. Writes are atomic
(temp file + rename); the same applies to GeoJSON and archive writes.

Each nightly refresh re-downloads a station's full record and replaces its
CSV, which is how upstream revisions reach the archive (§6.6). Because a
truncated-but-non-empty upstream response would otherwise delete history,
a replacement is **refused** — the old CSV kept, the feature's dates and
probe verdict untouched, a `refused_shrink` row logged — when it loses
more than max(30, 5 %) of the old file's values **in either column**, or
moves either column's earliest value more than 30 days later. Each column is
checked on its own: on 2026-10-22 an upstream outage blanked 81 DataBC
depth histories while SWE kept every row populated, which a count of rows
with either column non-null did not see.
`--allow-shrink <code>|all` overrides it once the loss is confirmed real.

**Rolling-window sources are merged, not replaced.** A source that serves
only a recent window (Hydro-Québec: ~10 days, no archive) has no full
record to re-download, and replacing its CSV would delete everything older
than the window. Its response is laid over the archived CSV instead: dates
only in the archive are kept, a value in the response wins for dates in
both (and still reaches the revision log, §6.6), and a blank in the
response keeps the archived value. The shrink guard then sees no loss. For
such a source the archive is the only copy of its history, so the nightly
job must not skip it: stage 2 and finalize run from the last committed
inventory when stage 1 fails.

### 6.4 Retention (correction over exclusion)

Detect bad upstream data and correct it (with a `notes` explanation) rather
than dropping stations. Stations that vanish upstream are retained in the
inventory with a status note; their CSVs are kept and inventoried, never
silently orphaned or silently deleted.

Concretely: each inventory rebuild carries forward every feature of the
previous `all_snow_stations.geojson` whose (client, code) its source no
longer lists, with its record dates and probe verdict (so it stays on the
map and in the Zarr store), `upstream_status: "missing"`,
`missing_upstream_since`, and a note. Missing stations are not fetched.
If a station reappears upstream, the fresh feature wins and the markers
go. A client absent from a rebuild altogether (skipped, or an outage with
no previous per-client file to fall back on) is an outage, not a
retirement: its previous features are carried forward unmarked. The same
holds for one whole source of a client built from several (an SLF dataset,
a Yukon station type): if every station of that source is absent at once,
the source failed and its stations are carried forward unmarked. On
2026-10-22 SLF's IMIS and study-plot lists returned 503 and Yukon's
continuous-series listing failed, and 17 Yukon stations were wrongly marked
missing. The contract test fails on any CSV without an inventory feature,
and on a `code` shared by two features.

Carrying an outage forward keeps the map whole but also hides it: from
2026-10-15 to 2026-10-27 the Yukon API returned no continuous series, every
workflow stage stayed green, and the 17 Yukon daily stations got no new rows
for 12 days before anyone noticed. So the daily workflow ends with a
freshness check (`scripts/check_network_freshness.py`, the `network-health`
job) that reads the committed archive. A network is flagged when the newest
row of any of its daily stations is more than 7 days old, or when fewer than
half as many of its daily stations reported in the last 7 days as in the 7
before (with at least 4 then). Each flagged network gets one `network-health`
issue, updated by later runs and closed on recovery; the job never fails the
run. Replayed over the archive, it flags Yukon on 2026-10-22.

### 6.5 Chunked archive (`archive/*.zarr` in the Pages artefact)

The observations of §6.3 in a second published form, for partial reads:
Zarr format 3 with consolidated metadata (a static host cannot list a
directory, so a reader must learn the hierarchy from one document), float32
centimetres, `swe` and `snow_depth` on `(station, time)`, station metadata
from §6.1 as coordinates. Two stores differing only in chunk layout
(`by_time`: `station=all, time=366`; `by_station`: `station=64, time=all`),
plus an `archive.json` manifest naming the source commit. Built from the
committed CSVs on every Pages deploy and **never committed**: the CSVs stay
the source of truth, and a value in the store must equal the CSV value for
that station and date. Anything the CSVs do not hold (flags, other
variables, sub-daily data), the store does not hold either.

### 6.6 Revision log (`data/revisions/YYYY-MM.csv`)

Sources revise published data — NRCS QC, CDEC adjustments, NVE
reprocessing whole series — and the full-record refresh (§6.3) carries
those revisions into the CSVs. The revision log records what changed so a
CSV value that differs from last week's is never a mystery
([#24](https://github.com/egagli/global_snow_networks/issues/24), the
audit-log half; inline QC flags remain open there).

When a CSV is replaced, every cell up to the **old** file's last date is
compared with the new one; appended days are new observations, not
revisions. Each difference is one row, appended to the file for the
month of detection:

`detected_utc,code,client,date,variable,old_value,new_value,kind`

`variable` is `wteq_cm` or `snwd_cm`; `kind` is `revised` (value →
different value, beyond 1e-6), `filled` (blank, or a date the CSV did not
have, → value), `removed` (value → blank, or the date is gone) or
`refused_shrink` (§6.3; `variable` is `rows`, the values are
populated-row counts, `date` the old record start). Values are the CSV
text, blank for missing. Per-network jobs write
`data/revisions/pending/<network>.csv` and `--finalize-only` merges them,
since parallel jobs cannot append to one file. Month files are rewritten
whole and renamed into place.

## 7. Context metadata and references

Wherever the source offers it, capture per station: `station_url` (station
page), `station_image_url` (photo), `station_camera_url` (live/satellite
camera, e.g. BC snow-station satellite cameras). These fields exist on every
feature across all clients — `null` where a network has none.

Authoritative documentation (API references, network design reports such as
the USBR *Emerging Snow Monitoring Technologies* appendix) is indexed in
`docs/SOURCES.md` and per-client GeoJSON `metadata.references`.

## 8. Visualization principles

- Every **observation** the map shows — marker colors, panel values, charts,
  percent-of-normal — comes from the combined inventory + CSV archive only,
  and no unit conversions happen in the viz layer. The build step makes no
  data API calls.
- **Water years follow the station's hemisphere** (latitude < 0 is
  southern): 1 October in the north, named for the year it ends; 1 April
  in the south, named for the year it starts — easysnowdata's
  `processing.wateryear`, mirrored in the page's JavaScript. So water
  year *N* is the season that peaks in calendar year *N* in both
  hemispheres. Decided 2026-10-27: 1 April for **every** southern station,
  not each country's agency year. Argentina's national runoff forecasts
  use October–September and Chile's DGA bulletins total by calendar year;
  both split the snow season. 1 April matches the Andes SWE reanalysis
  (Cortés & Margulis 2017; Dryad doi:10.5061/dryad.ngf1vhj0s). Every
  DOWY-indexed quantity (medians, n-years, chart percentiles, the embedded
  season, percent of normal) is computed in the station's own water year;
  the page's date control holds one calendar date that each station
  converts.
- **Context imagery is the one live external call**, and it is decoration, not
  data (§8.1).
- **Usage analytics** (GA4, the property shared with egagli.github.io) is
  loaded in the page `<head>`; it carries no data and nothing on the page
  depends on it. The page view is skipped when the map is iframed (the
  egagli.github.io/maps wrapper already counts it). Events go through the
  template's `track()` helper with low-cardinality params only (network
  code, variable, control name) — no station codes, coordinates or text.
- Default layer: `daily_or_better` stations with charts and daily data since
  the start of the earliest water year offered (§4). Optional toggle layers:
  the other, historical daily stations; and all other point observations
  (distinct markers, metadata-only popups).
- **Date control:** a water-year menu (the current water year and the two
  before it) and a slider spanning the whole selected water year, 1 October
  to 30 September; days after today cannot be selected. The current year's
  values are embedded in the page; a past year's are fetched from
  `charts/wy_<WY>.json` when chosen, because one season of every station is
  ~11 MB.
- Popups show operator/data-provider per §5, real data-record dates,
  station photo and camera links, the station's **complete** variable
  inventory grouped by interval (every `data_variables` entry, not just
  daily/hourly), and "potentially duplicated station" links that pan to
  the twin marker.
- Network label/shape vocabularies are generated from the inventory, not
  hand-maintained in the template.
- **Layout.** Desktop: a top bar, floating legends and a station side
  panel; no zoom buttons (pinch, wheel, double-click and keys zoom).
  Below 1024 px wide, or on a touch screen under 520 px tall, the same
  controls move into one sheet over a full-bleed map, with peek, half and
  full heights; the station panel opens inside it, under the title and
  date slider. Both layouts are one page, switched by one media query
  shared by the CSS and the script (`sheetUI`), and the sheet's state is
  transient UI, so it stays out of the URL.
- **The view lives in the URL.** Map centre/zoom, basemap, variable,
  reference, date, network filter, overlays and the open station are written
  to the URL hash (`history.replaceState`, debounced) and restored on load;
  defaults are left out, invalid values fall back to the default, and
  unknown parameters are kept (parameter table in README §4). The hash, not
  the query string, because GA4 enhanced measurement counts a page view for
  each query-string `replaceState` and none for a hash-only one. Older links
  with the keys in the query string are read and moved into the hash on load.
  **Share this
  view** copies `SHARE_BASE` (the egagli.github.io/maps wrapper page) plus
  that query string and hash. When iframed, the page posts
  `{type: "egagli-map-state", search, hash}` to origin
  `https://egagli.github.io` after each URL update and once after load; the
  wrapper forwards its own query string to the iframe and mirrors these
  messages into its address bar. Transient UI (tooltips, popups, imagery
  controls) stays out of the URL.

### 8.1 Context imagery

The station panel shows recent satellite chips centred on the station. This is
the only place the viz layer talks to a live service, and it is bound by four
rules:

1. **Decoration, never data.** Imagery must never feed a marker color, a
   panel value, a chart, or a percent-of-normal. Every failure mode —
   service down, no acquisitions, a scene that will not render — degrades to
   a message inside the imagery box and leaves the rest of the panel intact.
2. **Browser-side only.** The generator embeds a config block and no imagery
   is fetched at build time, so `pixi run live-map` stays offline-safe and no
   raster assets are committed. Requests happen when a panel opens: one STAC
   search, one statistics call for the displayed chip, and one render per
   displayed scene.
3. **Keyless and public.** Only sources a static page can reach without
   credentials qualify. Sentinel-2 L2A via Microsoft Planetary Computer
   (STAC search + bbox renderer) is the current source; HLS needs an
   Earthdata login and Planet is licensed, so neither is usable here.
4. **Legible before pretty.** Contrast is stretched from the chip's own
   percentiles rather than a fixed range, because a fixed range renders a
   zoomed-in chip as near-black mud. A render whose meaning depends on the
   ratio between bands (SWIR snow-vs-cloud) stretches its bands together;
   only a render meant purely for looking stretches them independently.
5. **Honest about what is shown.** Acquisition date, platform, and scene
   cloud cover are always displayed, cloud cover is labeled as
   whole-scene rather than per-chip, imagery is anchored to the date the
   slider is on rather than silently showing "now", and a widened search or a
   granule that only partly covers the chip says so.

Source, band renders, stretch strategy, chip sizes, windows, and extents live in
`IMAGERY_CONFIG` in `scripts/generate_live_map.py`; `enabled: False` turns the
whole feature off without touching the template.

## 9. Testing policy

- Offline unit tests cover pipeline logic (feature builders, probe,
  resampler, duplicate matcher, chart stats). Client parsing helpers are
  covered by easysnowdata's `tests/stations/`, which is where the clients
  are.
- A **contract test** validates the committed inventory: schema keys,
  interval vocabulary ∈ enum, every `daily_or_better` station has a CSV or
  an annotated reason, `is_active` sanity.
- **No live tests run here any more.** They moved to easysnowdata with the
  clients, which is where the network calls are. Everything left is offline
  and runs on every push; the `live` marker stays registered in `pytest.ini`
  so a future live test here is still excluded from `test-unit`.

## 10. Documentation policy

`DESIGN.md` (this file) owns contracts. `README.md` documents usage, the
data model as shipped, and per-network detail. The client reference — each
client's API surface and quirks — moved with the code to
[`easysnowdata/stations/clients/README.md`](https://github.com/egagli/easysnowdata/blob/main/easysnowdata/stations/clients/README.md). The new-client issue template is a
checklist that references this file rather than restating it. When code and
docs disagree, fix whichever is wrong *and* add the missing test or lint
that would have caught it.
