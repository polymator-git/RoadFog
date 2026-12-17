
import asyncio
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


async def fetch_location(client, location):
    params = {
        "latitude": location["latitude"],
        "longitude": location["longitude"],
        "hourly": HOURLY_VARIABLES,
        "forecast_days": 2,
        "timezone": "Asia/Kolkata",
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
