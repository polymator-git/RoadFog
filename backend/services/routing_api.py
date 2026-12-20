
import math
import httpx

OSRM_URL = "https://router.project-osrm.org/route/v1/driving"


def haversine_km(lat1, lon1, lat2, lon2):
    earth_radius = 6371.0

    lat1, lon1, lat2, lon2 = map(
        math.radians, [lat1, lon1, lat2, lon2]
    )

    dlat = lat2 - lat1
    dlon = lon2 - lon1

    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1)
        * math.cos(lat2)
        * math.sin(dlon / 2) ** 2
    )

    return 2 * earth_radius * math.asin(math.sqrt(a))


def sample_route(coordinates, spacing_km=2):
    """
    Sample points approximately every 2 km along route geometry.

    OSRM GeoJSON coordinates are [longitude, latitude].
    """
    if not coordinates:
        return []

    sampled = []
    distance_since_last_sample = 0.0

    first_lon, first_lat = coordinates[0]
    sampled.append({
        "latitude": first_lat,
        "longitude": first_lon,
    })

    for index in range(1, len(coordinates)):
        previous_lon, previous_lat = coordinates[index - 1]
        current_lon, current_lat = coordinates[index]

        segment_distance = haversine_km(
            previous_lat,
            previous_lon,
            current_lat,
            current_lon,
        )

        distance_since_last_sample += segment_distance

        if distance_since_last_sample >= spacing_km:
            sampled.append({
                "latitude": current_lat,
                "longitude": current_lon,
            })
            distance_since_last_sample = 0.0

    last_lon, last_lat = coordinates[-1]

    # Always include the destination.
    if (
        sampled[-1]["latitude"] != last_lat
        or sampled[-1]["longitude"] != last_lon
    ):
        sampled.append({
            "latitude": last_lat,
            "longitude": last_lon,
        })

    return sampled


async def fetch_routes():
    """
    Fetch candidate driving routes between Delhi and Chandigarh.
    """

    # OSRM expects longitude,latitude.
    coordinates = "77.2090,28.6139;76.7794,30.7333"

    params = {
        "alternatives": "true",
        "steps": "false",
        "overview": "full",
        "geometries": "geojson",
    }

    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.get(
            f"{OSRM_URL}/{coordinates}",
            params=params,
        )
        response.raise_for_status()
        data = response.json()

    if data.get("code") != "Ok":
        raise ValueError(f"OSRM returned: {data.get('code')}")

    routes = []

    for index, route in enumerate(data["routes"]):
        geometry = route["geometry"]["coordinates"]
        sampled_points = sample_route(geometry)

        routes.append({
            "route_id": index,
            "distance_km": round(route["distance"] / 1000, 2),
            "duration_minutes": round(route["duration"] / 60, 1),
            "geometry": geometry,
            "sampled_points": sampled_points,
            "sampled_coordinates": [
                [point["longitude"], point["latitude"]]
                for point in sampled_points
            ],
        })

    return routes
