# Data source reference and status

Statuses are deliberately conservative: locating documentation is not treated
as integration.

| Source | Intended data | Resolution/access | Status |
|---|---|---|---|
| METAR/IEM | Airport visibility, temperature, dew point, wind and station coordinates | Station observations; existing CSV download pipeline | IMPLEMENTED AND TESTED for the six current stations |
| Open-Meteo | Coordinate weather forecast including visibility, humidity, dew point, wind and cloud cover | Hourly normalized forecast; public HTTP API, no key for evaluation | IMPLEMENTED BUT NOT LIVE-TESTED in graph tests; existing corridor client is live-capable |
| IMD AWS/ARG | Indian ground observations, station metadata, temperature, dew point, RH, wind, pressure | IMD documents AWS endpoints, but access may require public-IP whitelisting | INVESTIGATED BUT NOT INTEGRATED |
| MOSDAC INSAT-3D/3DR | Geolocated imagery and derived products including fog, cloud and thermal products | HDF product levels; portal/data access and product-specific access controls | INTERFACE IMPLEMENTED, NOT LIVE-TESTED |
| WiFEX | Intensive Delhi fog campaign observations and research methods | Campaign measurements at IGI and associated sites; publication/data access varies | INVESTIGATED BUT NOT INTEGRATED |
| ERA5/ERA5-Land | Historical gridded reanalysis weather and boundary-layer context | Hourly reanalysis; CDS account/API and regional downloads | INVESTIGATED BUT NOT INTEGRATED |

## Source notes

Reference pages: [IMD API documentation](https://mausam.imd.gov.in/imd_latest/contents/api.pdf), [MOSDAC INSAT-3DR products](https://www.mosdac.gov.in/insat-3dr-data-products), [WiFEX](https://ews.tropmet.res.in/wifex/), [ERA5 single levels](https://cds.climate.copernicus.eu/datasets/reanalysis-era5-single-levels), and [Open-Meteo forecast documentation](https://open-meteo.com/en/docs).

MOSDAC access requirement: the portal permits browsing/search without an
account, but downloading the non-open archive/NRT products requires an
approved MOSDAC account and dataset ID. The official [download API manual](https://mosdac.gov.in/downloadapi-manual?language=en)
and [data guidelines](https://mosdac.gov.in/look/DOCS/mosdac-data-guidelines_english.pdf)
describe the SSO/API workflow. No FogRoute credentials are available in this
workspace, so no real INSAT HDF5 granule was downloaded. The HDF5 parser and
metadata/pixel extraction are tested against a generated HDF structure and the
existing fixture remains explicitly labelled as fixture data.

Once an approved product is downloaded, the live provider can be enabled with
`FOGROUTE_INSAT_HDF=/path/to/3DIMG_...h5`, the latitude/longitude and product
dataset-path variables (`FOGROUTE_INSAT_LATITUDE_PATH`,
`FOGROUTE_INSAT_LONGITUDE_PATH`, `FOGROUTE_INSAT_FOG_PATH`, etc.), and explicit
`FOGROUTE_INSAT_FOG_POSITIVE_VALUES` / `FOGROUTE_INSAT_FOG_NEGATIVE_VALUES`.
The code intentionally requires the product-specific code mapping instead of
guessing what a raw FOG byte means.

IMD's public API documentation describes AWS records including temperature,
dew point, RH, wind, pressure, coordinates and station identifiers, and states
that access can require public-IP whitelisting. No credentials or whitelist
assumptions are made here.

MOSDAC's format documentation identifies HDF5 levels L1B/L1C/L2B/L2C and
CF-style metadata. L1B/L2B geolocation uses `Latitude`/`Longitude` datasets
(with separate `Latitude_VIS`/`Longitude_VIS` and `Latitude_WV`/
`Longitude_WV` variants); channel data carry `_FillValue`, `scale_factor`,
`add_offset`, `units` and `coordinates` metadata. The documented imager
channels are VIS/SWIR at 1 km, MIR/TIR-1/TIR-2 at 4 km and WV at 8 km. The
official map-projected FOG product is L2C at 4 km. The adapter now preserves
raw FOG codes and only creates a binary indicator when the caller supplies the
product-specific code mapping. It does not infer fog from an arbitrary channel
difference. No local satellite file or credentials are present, so the
satellite path remains fixture-tested rather than live-integrated.

The current operational catalog names the INSAT-3DS fog product
`3SIMG_L2C_FOG`; the equivalent INSAT-3D/3DR FOG dataset ID must be selected
from the MOSDAC catalog for the requested satellite. The download API requires
that dataset ID plus an approved account; no credentials or product file are
present in this workspace.

WiFEX is treated as scientific guidance and validation context. It is not
silently treated as a training dataset; published campaign results describe
surface observations, radiation and fog events around IGI Delhi.

ERA5 is a historical reanalysis, not direct visibility truth. Future ingestion
should be regional, preserve reanalysis provenance, and avoid using it as a
ground-observation replacement.

Open-Meteo is the only arbitrary-coordinate provider wired into the new graph
service. Its forecast visibility is labeled FORECAST and never presented as a
physical road observation. The existing METAR and training datasets remain
separate under `backend/data/`.

The live graph path batches the 0.05-degree forecast grid, caches hourly
records and derives `forecast_days` from the requested routing horizon. This
removes an unnecessary fixed 16-day payload. A long Northern Zone
time-dependent search can nevertheless exceed the request budget because FIFO
edge envelopes are evaluated lazily during A*; that latency is measured and
remains an operational limitation. Synthetic weather is not substituted.

Delhi--Lucknow is outside the configured Northern Zone polygon. Geofabrik's
Central Zone extract is the next candidate coverage extension (listed at about
336 MB), but it has not been downloaded or built here. Cross-zone routing also
needs a boundary-graph strategy; the current registry selects one store per
request.

## Planned ingestion boundaries

IMD and MOSDAC ingestion should begin with downloaded/local files or approved
access, preserving the original station/product identifiers, units, valid time,
retrieval time and quality flags. Satellite processing should require actual
geolocation and band metadata before deriving brightness-temperature or fog
features; daytime and nighttime methods must remain separate. ERA5 downloads
should be restricted to the North India bounding box and required variables.
