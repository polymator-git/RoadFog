
import math


def haversine_km(lat1, lon1, lat2, lon2):
    """Calculate the distance between two coordinates in kilometres."""
    earth_radius_km = 6371.0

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

    return 2 * earth_radius_km * math.asin(math.sqrt(a))


def interpolate_idw(target_lat, target_lon, stations, field, power=2, neighbours=3):
    """
    Estimate a weather variable using Inverse Distance Weighting.

    Closer stations receive greater weight.
    Uses up to the 3 nearest stations with available data.
    """
    candidates = []

    for station in stations:
        value = station.get(field)

        if value is None:
            continue

        distance = haversine_km(
            target_lat,
            target_lon,
            station["latitude"],
            station["longitude"],
        )

        # If the target is effectively at a station, use its actual value.
        if distance < 0.001:
            return value

        candidates.append((distance, value))

    if not candidates:
        return None

    candidates.sort(key=lambda item: item[0])
    candidates = candidates[:neighbours]

    weighted_sum = 0.0
    weight_total = 0.0

    for distance, value in candidates:
        weight = 1 / (distance ** power)
        weighted_sum += weight * value
        weight_total += weight

    return weighted_sum / weight_total


def generate_corridor_points(locations, spacing_km=10):
    """
    Generate points approximately every 10 km along the corridor.
    The first and last route locations are included.
    """
    points = []

    for index in range(len(locations) - 1):
        start = locations[index]
        end = locations[index + 1]

        distance = haversine_km(
            start["latitude"],
            start["longitude"],
            end["latitude"],
            end["longitude"],
        )

        steps = max(1, math.ceil(distance / spacing_km))

        for step in range(steps):
            fraction = step / steps

            lat = (
                start["latitude"]
                + fraction * (end["latitude"] - start["latitude"])
            )

            lon = (
                start["longitude"]
                + fraction * (end["longitude"] - start["longitude"])
            )

            points.append({
                "latitude": lat,
                "longitude": lon,
            })

    last = locations[-1]

    points.append({
        "latitude": last["latitude"],
        "longitude": last["longitude"],
    })

    return points


def build_interpolated_grid(locations, hours, estimate_function):
    """
    Interpolate weather variables at corridor points,
    then calculate fog-favourability at each point.
    """
    grid_points = generate_corridor_points(locations)

    fields = [
        "temperature_c",
        "humidity_percent",
        "dew_point_c",
        "wind_speed_kmh",
        "cloud_cover_percent",
        "model_visibility_m",
    ]

    grid_forecast = []

    for hour_index in range(hours):
        station_values = []

        for location in locations:
            if hour_index >= len(location["forecast"]):
                continue

            forecast = location["forecast"][hour_index]

            station_values.append({
                "latitude": location["latitude"],
                "longitude": location["longitude"],
                "temperature_c": forecast["temperature_c"],
                "humidity_percent": forecast["humidity_percent"],
                "dew_point_c": forecast["dew_point_c"],
                "wind_speed_kmh": forecast["wind_speed_kmh"],
                "cloud_cover_percent": forecast["cloud_cover_percent"],
                "model_visibility_m": forecast["model_visibility_m"],
                "timestamp": forecast["timestamp"],
            })

        if not station_values:
            continue

        timestamp = station_values[0]["timestamp"]
        interpolated_points = []

        for point in grid_points:
            weather = {}

            for field in fields:
                weather[field] = interpolate_idw(
                    point["latitude"],
                    point["longitude"],
                    station_values,
                    field,
                )

            required = [
                weather["temperature_c"],
                weather["humidity_percent"],
                weather["dew_point_c"],
                weather["wind_speed_kmh"],
                weather["cloud_cover_percent"],
            ]

            if any(value is None for value in required):
                continue

            estimate = estimate_function(
                temperature=weather["temperature_c"],
                dew_point=weather["dew_point_c"],
                humidity=weather["humidity_percent"],
                wind_speed=weather["wind_speed_kmh"],
                cloud_cover=weather["cloud_cover_percent"],
            )

            interpolated_points.append({
                "latitude": point["latitude"],
                "longitude": point["longitude"],
                **weather,
                **estimate,
            })

        grid_forecast.append({
            "timestamp": timestamp,
            "points": interpolated_points,
        })

    return grid_forecast
