
def clamp(value, minimum=0.0, maximum=1.0):
    return max(minimum, min(value, maximum))


def estimate_fog_favourability(
    temperature,
    dew_point,
    humidity,
    wind_speed,
    cloud_cover,
):
    """
    Experimental fog-favourability heuristic.

    This is NOT a trained or calibrated fog probability model.

    Wind speed: km/h
    Temperature and dew point: Celsius
    Humidity and cloud cover: percentages
    """

    # 1. Moisture availability
    humidity_score = clamp((humidity - 80) / 20)

    # 2. Temperature-dew point difference
    dewpoint_depression = temperature - dew_point

    if dewpoint_depression <= 0.5:
        dewpoint_score = 1.0
    elif dewpoint_depression <= 1.5:
        dewpoint_score = 0.8
    elif dewpoint_depression <= 3.0:
        dewpoint_score = 0.5
    elif dewpoint_depression <= 5.0:
        dewpoint_score = 0.2
    else:
        dewpoint_score = 0.0

    # 3. Initial wind favourability heuristic
    if 1 <= wind_speed <= 8:
        wind_score = 1.0
    elif wind_speed < 1 or wind_speed <= 15:
        wind_score = 0.7
    else:
        wind_score = 0.2

    # 4. Cloud cover is not a simple positive/negative factor.
    # This is only a small initial adjustment.
    if cloud_cover <= 30:
        cloud_score = 1.0
    elif cloud_cover <= 70:
        cloud_score = 0.7
    else:
        cloud_score = 0.5

    score = (
        0.40 * humidity_score
        + 0.35 * dewpoint_score
        + 0.15 * wind_score
        + 0.10 * cloud_score
    )

    score = clamp(score)

    return {
        "fog_favourability_score": round(score * 100, 2),
        "dewpoint_depression_c": round(dewpoint_depression, 2),
        "humidity_score": round(humidity_score, 2),
        "dewpoint_score": round(dewpoint_score, 2),
        "wind_score": round(wind_score, 2),
        "cloud_score": round(cloud_score, 2),
    }
