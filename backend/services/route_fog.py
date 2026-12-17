
from services.routing_api import fetch_routes
from services.weather_api import fetch_weather
from models.spatial_interpolation import interpolate_idw
from models.fog_estimator import estimate_fog_favourability


WEATHER_FIELDS = [
    "temperature_c",
    "humidity_percent",
    "dew_point_c",
    "wind_speed_kmh",
    "cloud_cover_percent",
    "model_visibility_m",
]


def build_station_values(locations, hour_index):
    """Extract raw Open-Meteo weather values for one forecast hour."""

    stations = []

    for location in locations:
        hourly = location["hourly"]

        stations.append({
            "latitude": location["latitude"],
            "longitude": location["longitude"],
            "temperature_c": hourly["temperature_2m"][hour_index],
            "humidity_percent": hourly["relative_humidity_2m"][hour_index],
            "dew_point_c": hourly["dew_point_2m"][hour_index],
            "wind_speed_kmh": hourly["wind_speed_10m"][hour_index],
            "cloud_cover_percent": hourly["cloud_cover"][hour_index],
            "model_visibility_m": hourly["visibility"][hour_index],
        })

    return stations


def estimate_point_weather(point, stations):
    """Interpolate weather at a road coordinate and estimate fog."""

    weather = {}

    for field in WEATHER_FIELDS:
        weather[field] = interpolate_idw(
            target_lat=point["latitude"],
            target_lon=point["longitude"],
            stations=stations,
            field=field,
        )

    required_fields = [
        "temperature_c",
        "humidity_percent",
        "dew_point_c",
        "wind_speed_kmh",
        "cloud_cover_percent",
    ]

    if any(weather[field] is None for field in required_fields):
        return None

    fog_estimate = estimate_fog_favourability(
        temperature=weather["temperature_c"],
        dew_point=weather["dew_point_c"],
        humidity=weather["humidity_percent"],
        wind_speed=weather["wind_speed_kmh"],
        cloud_cover=weather["cloud_cover_percent"],
    )

    return {
        **point,
        **weather,
        **fog_estimate,
    }


async def build_route_fog_forecast(hours=24):
    """Estimate fog conditions at sampled points along candidate routes."""

    routes = await fetch_routes()
    locations = await fetch_weather()

    available_hours = min(
        hours,
        min(len(location["hourly"]["time"]) for location in locations),
    )

    route_results = []

    for route in routes:
        hourly_results = []

        for hour_index in range(available_hours):
            stations = build_station_values(
                locations,
                hour_index,
            )

            timestamp = locations[0]["hourly"]["time"][hour_index]
            estimated_points = []

            for point_index, point in enumerate(route["sampled_points"]):
                estimate = estimate_point_weather(point, stations)

                if estimate is not None:
                    estimated_points.append({
                        "point_index": point_index,
                        **estimate,
                    })

            hourly_results.append({
                "timestamp": timestamp,
                "points": estimated_points,
            })

        route_results.append({
            "route_id": route["route_id"],
            "distance_km": route["distance_km"],
            "duration_minutes": route["duration_minutes"],
            "geometry": route["geometry"],
            "sampled_points": len(route["sampled_points"]),
            "hourly_forecast": hourly_results,
        })

    return route_results
