
import asyncio
from datetime import datetime, timedelta, timezone
import httpx

BASE_URL = "https://api.open-meteo.com/v1/forecast"

# Initial sample locations along the Delhi-Chandigarh corridor
LOCATIONS = [
    {"name": "Delhi", "latitude": 28.6139, "longitude": 77.2090},
    {"name": "Sonipat", "latitude": 28.9931, "longitude": 77.0151},
    {"name": "Panipat", "latitude": 29.3909, "longitude": 76.9635},
    {"name": "Karnal", "latitude": 29.6857, "longitude": 76.9905},
    {"name": "Ambala", "latitude": 30.3782, "longitude": 76.7767},
    {"name": "Chandigarh", "latitude": 30.7333, "longitude": 76.7794},
]

HOURLY_VARIABLES = ",".join([
    "temperature_2m",
    "relative_humidity_2m",
    "dew_point_2m",
    "wind_speed_10m",
    "wind_direction_10m",
    "cloud_cover",
    "precipitation",
    "shortwave_radiation",
    "visibility",
])

GRAPH_HOURLY_VARIABLES = ",".join([
    "temperature_2m",
    "relative_humidity_2m",
    "dew_point_2m",
    "wind_speed_10m",
    "wind_direction_10m",
    "cloud_cover",
    "visibility",
    "precipitation",
    "surface_pressure",
])

_FORECAST_CACHE = {}
FORECAST_CACHE_TTL_SECONDS = 600
FORECAST_DAYS = 16        # how far ahead Open-Meteo forecasts
POINTS_PER_REQUEST = 250  # about 5.5 kB of query string; servers commonly accept 8 kB


async def fetch_location(client, location):
    params = {
        "latitude": location["latitude"],
        "longitude": location["longitude"],
        "hourly": HOURLY_VARIABLES,
        "forecast_days": 2,
        # Keep API timestamps in UTC; convert only at presentation boundaries.
        "timezone": "UTC",
    }

    response = await client.get(BASE_URL, params=params)
    response.raise_for_status()

    data = response.json()

    return {
        **location,
        "hourly": data["hourly"],
        "units": data["hourly_units"],
    }


async def fetch_weather():
    async with httpx.AsyncClient(timeout=30) as client:
        tasks = [
            fetch_location(client, location)
            for location in LOCATIONS
        ]

        results = await asyncio.gather(*tasks)

    return results


def _as_utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        # Open-Meteo returns naive ISO strings when timezone=UTC is requested;
        # provider timestamps are explicitly UTC by contract.
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


async def _get_with_retry(client, params):
    for attempt in range(3):
        try:
            response = await client.get(BASE_URL, params=params)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as error:
            status = getattr(getattr(error, "response", None), "status_code", None)
            # Bad requests and an exhausted quota (4xx) do not improve by asking again.
            if attempt == 2 or (status is not None and 400 <= status < 500):
                raise
            await asyncio.sleep(0.25 * (2 ** attempt))


async def fetch_forecast_for_coordinates(points, start, end):
    """Fetch one hourly forecast batch and return canonical point/time records.

    Open-Meteo accepts comma-separated coordinate arrays, so a graph is not
    handled with one HTTP request per node; large ones are split into requests
    of ``POINTS_PER_REQUEST``. Repeated coordinates are asked for once.
    Returned timestamps and query times are UTC; the provider's model grid
    coordinates are preserved.
    """
    start = _as_utc(start)
    end = _as_utc(end)
    points = list({(round(float(p["lat"]), 5), round(float(p["lon"]), 5)): p for p in points}.values())
    now = datetime.now(timezone.utc)
    # Whole UTC days covering the interval and the tolerance below.
    first_day = (start - timedelta(hours=1)).date()
    last_day = min((end + timedelta(hours=1)).date(), (now + timedelta(days=FORECAST_DAYS - 1)).date())
    if not points or last_day < first_day:
        return []
    cache_key = (
        tuple(sorted((round(float(point["lat"]), 4), round(float(point["lon"]), 4)) for point in points)),
        start.replace(minute=0, second=0, microsecond=0).isoformat(),
        end.replace(minute=0, second=0, microsecond=0).isoformat(),
    )
    cached = _FORECAST_CACHE.get(cache_key)
    if cached and (now - cached[0]).total_seconds() < FORECAST_CACHE_TTL_SECONDS:
        return list(cached[1])
    chunks = [points[i:i + POINTS_PER_REQUEST] for i in range(0, len(points), POINTS_PER_REQUEST)]
    async with httpx.AsyncClient(timeout=30) as client:
        payloads = await asyncio.gather(*(_get_with_retry(client, {
            "latitude": ",".join(str(round(float(point["lat"]), 5)) for point in chunk),
            "longitude": ",".join(str(round(float(point["lon"]), 5)) for point in chunk),
            "hourly": GRAPH_HOURLY_VARIABLES,
            "timezone": "UTC",
            "start_date": first_day.isoformat(),
            "end_date": last_day.isoformat(),
        }) for chunk in chunks))

    responses = []
    for chunk, payload in zip(chunks, payloads):
        answers = payload if isinstance(payload, list) else [payload]
        if len(answers) != len(chunk):
            raise ValueError("forecast response does not match the requested coordinates")
        responses.extend(answers)
    records = []
    for index, result in enumerate(responses):
        hourly = result.get("hourly", {})
        times = hourly.get("time", [])
        for hour_index, timestamp in enumerate(times):
            valid_time = _as_utc(timestamp)
            if valid_time < start - timedelta(hours=1) or valid_time > end + timedelta(hours=1):
                continue

            def value(name):
                values = hourly.get(name, [])
                return values[hour_index] if hour_index < len(values) else None

            records.append({
                "latitude": float(points[index]["lat"]),
                "longitude": float(points[index]["lon"]),
                "valid_time": valid_time.isoformat().replace("+00:00", "Z"),
                "source": "Open-Meteo",
                "data_type": "FORECAST",
                "temperature_c": value("temperature_2m"),
                "dewpoint_c": value("dew_point_2m"),
                "humidity_percent": value("relative_humidity_2m"),
                "wind_speed_kmh": value("wind_speed_10m"),
                "wind_direction_degrees": value("wind_direction_10m"),
                "cloud_cover_percent": value("cloud_cover"),
                "visibility_m": value("visibility"),
                "precipitation_mm": value("precipitation"),
                "surface_pressure_hpa": value("surface_pressure"),
                "grid_latitude": result.get("latitude"),
                "grid_longitude": result.get("longitude"),
                "spatial_resolution": "Open-Meteo provider model grid; provider metadata not exposed by API",
                "retrieved_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            })
    for key in [k for k, (fetched, _) in list(_FORECAST_CACHE.items())
                if (now - fetched).total_seconds() >= FORECAST_CACHE_TTL_SECONDS]:
        _FORECAST_CACHE.pop(key, None)
    _FORECAST_CACHE[cache_key] = (datetime.now(timezone.utc), records)
    return list(records)
