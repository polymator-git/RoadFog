# Weather feature reference

The current road scorer consumes canonical provider records. Field names carry
their units; UTC is used for all valid and retrieval timestamps.

| Feature | Unit | Current source | Data type | Missing policy |
|---|---|---|---|---|
| `temperature_c` | °C | Open-Meteo `temperature_2m` | FORECAST | Required for a score; otherwise unavailable |
| `dewpoint_c` | °C | Open-Meteo `dew_point_2m` | FORECAST | Required for a score |
| `humidity_percent` | % | Open-Meteo `relative_humidity_2m` | FORECAST | Required for a score |
| `wind_speed_kmh` | km/h | Open-Meteo `wind_speed_10m` | FORECAST | Required for a score |
| `wind_direction_degrees` | degrees | Open-Meteo `wind_direction_10m` | FORECAST | Preserved; not required by current heuristic |
| `cloud_cover_percent` | % | Open-Meteo `cloud_cover` | FORECAST | Required for a score |
| `visibility_m` | m | Open-Meteo `visibility` | FORECAST | If absent, visibility risk is null and confidence is reduced |
| `precipitation_mm` | mm | Open-Meteo `precipitation` | FORECAST | Optional |
| `surface_pressure_hpa` | hPa | Open-Meteo `surface_pressure` | FORECAST | Optional |

Provider metadata is preserved in `source`, `data_type`, `grid_latitude`,
`grid_longitude`, `spatial_resolution`, `valid_time`, `retrieved_at`, `model_run` and
`stale`. Places on one point of the model's grid share its values. Open-Meteo would
adjust the temperature (not the visibility) to the height of each, which
matters in hills only.

## Derived risk features

- Dew-point depression is calculated by the existing heuristic from temperature
  and dew point.
- Fog favourability is a transparent 0–100 index from humidity, dew-point
  depression, wind speed and cloud cover.
- Visibility risk is a separate 0–100 monotone index from forecast visibility.
- Combined road risk defaults to 45% fog favourability and 55% visibility risk.

These are not calibrated probabilities and are not ground-observed road
visibility. Low visibility can arise from fog, haze, dust, smoke, precipitation
or model error.

## Existing station-model features

The preserved station XGBoost model uses 12 historical half-hour observations
from one of six METAR stations and 15 features per observation. It is not used
for arbitrary road coordinates. Its feature medians are used only inside its
station-level inference pipeline, not to create road weather observations.

