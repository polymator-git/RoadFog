
from services.routing_api import fetch_routes, haversine_km
from services.weather_api import fetch_weather
from models.spatial_interpolation import interpolate_idw
from services.graph_fog_scoring import score_weather_record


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
            "timestamp": hourly["time"][hour_index],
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

    score = score_weather_record({
        "temperature_c": weather["temperature_c"],
        "dewpoint_c": weather["dew_point_c"],
        "humidity_percent": weather["humidity_percent"],
        "wind_speed_kmh": weather["wind_speed_kmh"],
        "cloud_cover_percent": weather["cloud_cover_percent"],
        "visibility_m": weather["model_visibility_m"],
        "source": "Open-Meteo",
        "valid_time": stations[0].get("timestamp"),
    })

    return {
        **point,
        **weather,
        "dewpoint_depression_c": round(
            weather["temperature_c"] - weather["dew_point_c"], 2
        ),
        **score,
    }


def build_edge_forecast(route, points):
    """Aggregate adjacent sampled route points into distance-aware edges."""
    by_index = {point["point_index"]: point for point in points}
    edges = []
    sampled = route["sampled_points"]
    for index in range(len(sampled) - 1):
        left = by_index.get(index)
        right = by_index.get(index + 1)
        start = sampled[index]
        end = sampled[index + 1]
        length_m = haversine_km(
            start["latitude"], start["longitude"],
            end["latitude"], end["longitude"],
        ) * 1000
        if left is None or right is None:
            edges.append({
                "edge_id": f"route_edge_{index}",
                "source_index": index,
                "target_index": index + 1,
                "length_m": round(length_m, 2),
                "combined_edge_risk_score": None,
                "risk_category": "UNAVAILABLE",
                "data_quality": "UNAVAILABLE",
            })
            continue
        combined = [
            left.get("combined_road_risk_score"),
            right.get("combined_road_risk_score"),
        ]
        visibility = [
            point.get("predicted_visibility_m")
            for point in (left, right)
            if point.get("predicted_visibility_m") is not None
        ]
        edge_score = sum(combined) / 2 if all(value is not None for value in combined) else None
        edges.append({
            "edge_id": f"route_edge_{index}",
            "source_index": index,
            "target_index": index + 1,
            "length_m": round(length_m, 2),
            "combined_edge_risk_score": round(edge_score, 2) if edge_score is not None else None,
            "max_combined_road_risk_score": max(combined) if all(value is not None for value in combined) else None,
            "minimum_predicted_visibility_m": min(visibility) if visibility else None,
            "risk_category": left.get("risk_category") if edge_score is not None else "UNAVAILABLE",
            "data_quality": "COMPLETE" if edge_score is not None else "PARTIAL",
        })
    return edges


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
                "edges": build_edge_forecast(route, estimated_points),
            })

        route_results.append({
            "route_id": route["route_id"],
            "distance_km": route["distance_km"],
            "duration_minutes": route["duration_minutes"],
            "geometry": route["geometry"],
            "sampled_points": len(route["sampled_points"]),
            "sampled_coordinates": route.get("sampled_coordinates", []),
            "forecast_retrieved_at": min((x["retrieved_at"] for x in locations), default=None),
            "forecast_stale": any(x["stale"] for x in locations),
            "hourly_forecast": hourly_results,
        })

    return route_results
