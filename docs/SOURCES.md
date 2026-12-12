# Authoritative sources and references

Per-network documentation, APIs, portals, and design literature
(DESIGN.md §7).  Per-client GeoJSONs carry the same links in their
`metadata.references` blocks.

## Cross-network

- USBR *Emerging Technologies in Snow Monitoring* — technical appendix
  surveying in-situ snow measurement techniques and networks:
  <https://www.usbr.gov/research/docs/news/Emerging_Snow_Monitoring_Report_Technical_Apprendix_508.pdf>
- NorSWE / CanSWE curated SWE datasets (aggregations that overlap this
  archive's stations — tracked in issue #22):
  <https://zenodo.org/records/15263370>, <https://zenodo.org/records/19075529>
- This repository's design contract: [DESIGN.md](../DESIGN.md)

## AWDB (SNOTEL, SNOLite, MSNT, SCAN, COOP, SNOW, MPRC)

- AWDB REST API v1 (Swagger):
  <https://wcc.sc.egov.usda.gov/awdbRestApi/swagger-ui/index.html>
- NRCS demo notebooks: <https://github.com/nrcs-nwcc/iow_awdb_rest_api_demo>
- SNOTEL program: <https://www.nrcs.usda.gov/programs-initiatives/snotel-snow-telemetry>
- Interactive map: <https://nwcc-apps.sc.egov.usda.gov/imap/>
- Report generator: <https://wcc.sc.egov.usda.gov/reportGenerator/>
- TSTool's AWDB datastore reference (PST hourly data, daily SWE = midnight
  value, `periodRef`): <https://opencdss.state.co.us/tstool/latest/doc-user/datastore-ref/NRCS-AWDB/NRCS-AWDB/>
- Air-temperature bias correction status (fetched live at build time):
  <https://www.wcc.nrcs.usda.gov/ftpref/support/air_temp_bias/nrcs_air_temp_unbias.html>

## CDEC (California Cooperative Snow Surveys)

- CDEC portal: <https://cdec.water.ca.gov>
- Station metadata pages: `https://cdec.water.ca.gov/dynamicapp/staMeta?station_id={ID}`
- JSON data service: `https://cdec.water.ca.gov/dynamicapp/req/JSONDataServlet`
- CCSS program: <https://water.ca.gov/Programs/Flood-Management/Snow-Surveys>

## DataBC (BC Snow Survey — ASWS + MSS)

- BC Data Catalogue: <https://catalogue.data.gov.bc.ca>
- ASWS/MSS CSV directory: <https://www.env.gov.bc.ca/wsd/data_searches/snow/asws/data/>
- AQRT station portal: `https://aqrt.nrs.gov.bc.ca/Data/Location/Summary/Location/{ID}/Interval/Latest`
- Snow-station satellite cameras (the `station_camera_url` source):
  <https://www2.gov.bc.ca/gov/content/environment/air-land-water/water/water-science-data/water-data-tools/snow-survey-data/snow-station-satellite-cameras>
- BC River Forecast Centre: <https://www2.gov.bc.ca/gov/content/environment/air-land-water/water/drought-flooding-dikes-dams/river-forecast-centre>

## NVE (Norway)

- HydAPI documentation: <https://hydapi.nve.no/UserDocumentation/>
- Sildre station portal: <https://sildre.nve.no/>
- xgeo.no national snow map: <https://www.xgeo.no/>
- seNorge gridded products (context, not point obs): <http://www.senorge.no/>

## Yukon (AquaCache)

- Water Data Explorer: <https://service.yukon.ca/water-data/shiny/>
- API v2 docs: <https://service.yukon.ca/water-data/api/v2/__docs__/>
- Open Yukon — Snow Survey Network:
  <https://open.yukon.ca/data/yukon-snow-survey-network>
- Snow surveys and water supply forecasts:
  <https://yukon.ca/en/science-and-natural-resources/water/snow-surveys-and-water-supply-forecasts>
- AquaCache upstream project (database schema; `inst/patches/` record
  schema changes): <https://github.com/YukonWRB/AquaCache>
- YGwater (API in `inst/plumber/`, Explorer in `inst/apps/`; the live API
  tracked the `dev.WRB` branch on 2026-10-26): <https://github.com/YukonWRB/YGwater>
- Licence (Open Government Licence – Yukon):
  <https://yukon.ca/en/your-government/open-government/open-government-licence-yukon>

## Hydro-Québec

- Open data dataset (Opendatasoft):
  <https://donnees.hydroquebec.com/explore/dataset/donnees-hydrometeorologiques/>
- API: <https://donnees.hydroquebec.com/api/explore/v2.1/catalog/datasets/donnees-hydrometeorologiques>
- Upstream JSON the portal flattens:
  <https://www.hydroquebec.com/data/documents-donnees/donnees-ouvertes/json/Donnees_VUE_STATIONS_ET_TARAGES.json>
- Licence, CC BY-NC 4.0: <https://creativecommons.org/licenses/by-nc/4.0/>
- GMON history (CanSWE, Vionnet et al.): <https://doi.org/10.5281/zenodo.4734371>

## Alberta River Basins

- Alberta River Basins web app: <https://rivers.alberta.ca/>
- Station catalog (ArcGIS MapServer, reached through the app's proxy):
  <https://geospatial.alberta.ca/europa/rest/services/arb/alberta_river_basins/MapServer>
- Government of Alberta copyright and disclaimer:
  <https://www.alberta.ca/disclaimer.aspx>

## SLF (Switzerland)

- SLF Data Service terms: <https://www.slf.ch/en/services-and-products/slf-data-service/>
- IMIS automatic stations: <https://measurement-data.slf.ch/imis/>,
  DOI <https://doi.org/10.16904/envidat.406>
- Manual measuring network (study plots):
  <https://measurement-data.slf.ch/study-plot/>, DOI
  <https://doi.org/10.16904/envidat.408>
- GCOS SWE data (11 sites, biweekly): <https://www.envidat.ch/dataset/gcos-swe-data>,
  DOI <https://doi.org/10.16904/15>

## SNIH (Argentina)

- SNIH portal: <https://snih.hidricosargentina.gob.ar/>
- Terms of use: <https://snih.hidricosargentina.gob.ar/Terminos.aspx>

## CEAZA-Met (Chile)

- CEAZA-Met: <https://www.ceazamet.cl/>
- Web service documentation and terms of use ("Condiciones de uso"):
  <https://www.ceazamet.cl/ws/pop_ws_doc.php>
- Registration: e-mail ceazamet@ceaza.cl (name, e-mail, organisation,
  sector, intended use, download frequency, daily volume)

## FMI (Finland)

- Open-data WFS manual (stored queries, request limits):
  <https://en.ilmatieteenlaitos.fi/open-data-manual-fmi-wfs-services>
- Licence (CC BY 4.0): <https://en.ilmatieteenlaitos.fi/open-data-licence>
- Station table (the source of station elevations):
  <https://en.ilmatieteenlaitos.fi/observation-stations>
- Parameter metadata, e.g. daily snow depth:
  <https://opendata.fmi.fi/meta?observableProperty=observation&param=snow&language=eng>
- Corrections to the original request (parameter names, time limits,
  station list): egagli/easysnowdata#37, comment of 2026-10-31

## USGS (United States)

- Water Data OGC API documentation: <https://api.waterdata.usgs.gov/docs/ogcapi/>
- API key sign-up (optional): <https://api.waterdata.usgs.gov/signup/>
- Citation, "USGS Water Data for the Nation": <https://doi.org/10.5066/F7P55KJN>
- Next Generation Water Observing System (most of the snow stations):
  <https://www.usgs.gov/mission-areas/water-resources/science/next-generation-water-observing-system-ngwos>
- Client: `easysnowdata.stations.clients.USGSClient` (its README section 21)

## Leads not yet archived

Links collected in issue #29, checked on 2026-10-27. None of them is a
source the pipeline reads today.

- NOAA HOMR (Historical Observing Metadata Repository), NCEI's station-history
  database (identifiers, names, locations and equipment over a station's
  life). Useful for checking GHCN-D station metadata (issue #45):
  <https://www.ncei.noaa.gov/access/homr/>
- GHCN-D on the AWS Registry of Open Data: yearly CSV files, updated daily,
  CC0-1.0 (NOAA asks for attribution). NOAA says it is changing the bucket's
  prefix layout, so check the NODD README before relying on paths. An
  alternative to NCEI's server for the GHCN-D bulk refresh (issue #45):
  <https://registry.opendata.aws/noaa-ghcn/>
- PEMS `norswe_processing.ipynb` (D. Casson): clips NorSWE (Zenodo
  14503592, v3 1979–2021 netCDF) to basin outlines (Bow, Chena, Tuolumne)
  and de-duplicates time steps. A worked example of using NorSWE, not a
  source: <https://github.com/DaveCasson/PEMS/blob/5ea919d6a52b27c94f4a818e1d4060d20e30069d/notebooks/data_processing/norswe_processing.ipynb#L168>
- RIHMI-WDC route snow surveys («Маршрутные снегомерные съемки»): 517
  Russian stations from 1966, field / forest / gully routes, surveyed every
  10 days in the cold season (every 5 during intense melt); 19
  characteristics per record, including mean depth, density and water
  equivalent. Periodic, so out of scope for the daily archive (DESIGN.md
  §4); easysnowdata's `RIHMIClient` reads AISORI-M exports. Page and
  station catalogue (PDF, not opened):
  <http://meteo.ru/data/snow-surveys/>,
  <http://meteo.ru/wp-content/uploads/2024/02/%D0%9A%D0%B0%D1%82%D0%B0%D0%BB%D0%BE%D0%B3_%D0%9C%D0%B0%D1%80%D1%88%D1%80%D1%83%D1%82%D0%BD%D1%8B%D0%B5_%D1%81%D0%BD%D0%B5%D0%B3%D0%BE%D1%81%D1%8A%D0%B5%D0%BC%D0%BA%D0%B8.pdf>
- NRCS station counts and lists for the manual snow-course network
  (`network=snow`), including discontinued sites. Useful for checking the
  AWDB inventory against NRCS's own count:
  <https://wcc.sc.egov.usda.gov/nwcc/yearcount?network=snow&counttype=listwithdiscontinued&state=>
- CH-Earth `snowcourse` repository (not opened from this session; GitHub
  refused the request): <https://github.com/CH-Earth/snowcourse>
