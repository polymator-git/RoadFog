"""Coordinate- and time-aware fog risk scoring for arbitrary road graphs.

This module deliberately does not depend on OSRM internals.  It accepts a small
node/edge contract, scores nodes and sampled edge points, and returns weather
provenance alongside every score.  The station XGBoost model is intentionally
not used here: it requires a station history and is only a station baseline.
"""

from __future__ import annotations

import inspect
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping

from models.fog_estimator import estimate_fog_favourability
from models.spatial_interpolation import haversine_km
from services.weather_api import fetch_forecast_for_coordinates


RISK_THRESHOLDS = {
    "LOW": 20.0,
    "MODERATE": 40.0,
    "ELEVATED": 60.0,
    "HIGH": 80.0,
}
MAX_FORECAST_POINTS = 2_000  # distinct places per request; each one counts against the weather API quota


@dataclass(frozen=True)
class ScoringConfig:
    max_sample_spacing_m: float = 2_000.0
    default_speed_kmh: float = 60.0
    fog_weight: float = 0.45
    visibility_weight: float = 0.55
    high_risk_threshold: float = 60.0
    very_high_risk_threshold: float = 80.0
    fog_penalty_lambda: float = 1.0
    forecast_source_quality: float = 0.8
    # Disabled by default (Phase 2 deferral: no real MOSDAC file has ever
    # validated the INSAT adapter against an actual product -- see
    # data_pipeline/satellite/insat.py's module docstring). A caller may
    # still opt in explicitly per-request via scoring_config, but no
    # unvalidated satellite signal affects risk or routing unless asked for.
    satellite_fog_weight: float = 0.0

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | None) -> "ScoringConfig":
        if not value:
            return cls()
        fields = {field.name for field in cls.__dataclass_fields__.values()}
        unknown = set(value) - fields
        if unknown:
            raise ValueError(f"Unknown scoring configuration fields: {sorted(unknown)}")
        config = cls(**{key: value[key] for key in value})
        if config.max_sample_spacing_m <= 0:
            raise ValueError("max_sample_spacing_m must be positive")
        if config.default_speed_kmh <= 0:
            raise ValueError("default_speed_kmh must be positive")
        if abs(config.fog_weight + config.visibility_weight - 1.0) > 1e-6:
            raise ValueError("fog_weight and visibility_weight must sum to 1")
        if config.fog_penalty_lambda < 0:
            raise ValueError("fog_penalty_lambda cannot be negative")
        if not 0 <= config.satellite_fog_weight <= 1:
            raise ValueError("satellite_fog_weight must be within [0, 1]")
        return config


def _parse_utc(value: datetime | str) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("departure_time must include a timezone")
    return value.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _finite_coordinate(lat: Any, lon: Any) -> bool:
    try:
        return math.isfinite(float(lat)) and math.isfinite(float(lon)) and -90 <= float(lat) <= 90 and -180 <= float(lon) <= 180
    except (TypeError, ValueError):
        return False


def validate_graph(graph: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not isinstance(graph, Mapping):
        raise ValueError("graph must be an object with nodes and edges")
    nodes = graph.get("nodes")
    edges = graph.get("edges")
    if not isinstance(nodes, list) or not isinstance(edges, list):
        raise ValueError("graph.nodes and graph.edges must be arrays")

    node_map: dict[str, dict[str, Any]] = {}
    normalized_nodes = []
    for node in nodes:
        if not isinstance(node, Mapping) or "node_id" not in node:
            raise ValueError("every node requires node_id, lat, and lon")
        node_id = str(node["node_id"])
        if node_id in node_map:
            raise ValueError(f"duplicate node_id: {node_id}")
        if not _finite_coordinate(node.get("lat"), node.get("lon")):
            raise ValueError(f"invalid coordinates for node {node_id}")
        normalized = dict(node)
        normalized["node_id"] = node_id
        normalized["lat"] = float(node["lat"])
        normalized["lon"] = float(node["lon"])
        node_map[node_id] = normalized
        normalized_nodes.append(normalized)

    normalized_edges = []
    edge_ids: set[str] = set()
    for edge in edges:
        if not isinstance(edge, Mapping):
            raise ValueError("every edge must be an object")
        required = {"edge_id", "source", "target"}
        if not required.issubset(edge):
            raise ValueError("every edge requires edge_id, source, and target")
        edge_id = str(edge["edge_id"])
        source = str(edge["source"])
        target = str(edge["target"])
        if edge_id in edge_ids:
            raise ValueError(f"duplicate edge_id: {edge_id}")
        if source not in node_map or target not in node_map:
            raise ValueError(f"edge {edge_id} references an unknown node")
        if "length_m" in edge and edge["length_m"] is not None:
            try:
                if not math.isfinite(float(edge["length_m"])) or float(edge["length_m"]) <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                raise ValueError(f"edge {edge_id} has invalid length_m") from None
        normalized = dict(edge)
        normalized.update({"edge_id": edge_id, "source": source, "target": target})
        edge_ids.add(edge_id)
        normalized_edges.append(normalized)

    return normalized_nodes, normalized_edges


def _edge_length_m(edge: Mapping[str, Any], node_map: Mapping[str, Mapping[str, Any]]) -> float:
    if edge.get("length_m") is not None:
        return float(edge["length_m"])
    source = node_map[edge["source"]]
    target = node_map[edge["target"]]
    return haversine_km(source["lat"], source["lon"], target["lat"], target["lon"]) * 1_000


def _edge_travel_time_s(edge: Mapping[str, Any], length_m: float, config: ScoringConfig, vehicle_profile: Mapping[str, Any] | None) -> float:
    for key in ("travel_time_s", "duration_s"):
        if edge.get(key) is not None:
            value = float(edge[key])
            if value <= 0:
                raise ValueError(f"edge {edge['edge_id']} has invalid {key}")
            return value
    profile_speed = (vehicle_profile or {}).get("speed_kmh")
    speed_kmh = float(edge.get("speed_kmh", profile_speed or config.default_speed_kmh))
    if speed_kmh <= 0:
        raise ValueError(f"edge {edge['edge_id']} has invalid speed")
    return length_m / (speed_kmh / 3.6)


def sample_edge_points(source: Mapping[str, Any], target: Mapping[str, Any], length_m: float, max_spacing_m: float) -> list[dict[str, float]]:
    """Linearly sample an edge by its actual length, including endpoints."""
    count = max(1, math.ceil(length_m / max_spacing_m))
    points = []
    for index in range(count + 1):
        fraction = index / count
        points.append({
            "lat": source["lat"] + fraction * (target["lat"] - source["lat"]),
            "lon": source["lon"] + fraction * (target["lon"] - source["lon"]),
            "distance_from_start_m": fraction * length_m,
        })
    return points


def risk_category(score: float, config: ScoringConfig | None = None) -> str:
    config = config or ScoringConfig()
    if score >= config.very_high_risk_threshold:
        return "VERY_HIGH"
    if score >= config.high_risk_threshold:
        return "HIGH"
    if score >= RISK_THRESHOLDS["ELEVATED"]:
        return "ELEVATED"
    if score >= RISK_THRESHOLDS["MODERATE"]:
        return "MODERATE"
    return "LOW"


def visibility_risk_index(visibility_m: Any) -> float | None:
    """Heuristic 0..100 index from visibility alone; ``None`` when unknown."""
    if visibility_m is None:
        return None
    try:
        value = float(visibility_m)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    if value <= 200:
        return 100.0
    if value <= 1_000:
        return 100 - (value - 200) * 20 / 800
    if value <= 2_000:
        return 80 - (value - 1_000) * 35 / 1_000
    if value <= 5_000:
        return 45 - (value - 2_000) * 35 / 3_000
    if value <= 10_000:
        return 10 - (value - 5_000) * 10 / 5_000
    return 0.0


def _missing_or_nonfinite(value: Any) -> bool:
    if value is None:
        return True
    try:
        return not math.isfinite(float(value))
    except (TypeError, ValueError):
        return True


def score_weather_record(record: Mapping[str, Any], config: ScoringConfig | None = None) -> dict[str, Any]:
    """Score one canonical weather record without inventing missing values."""
    config = config or ScoringConfig()
    required = ("temperature_c", "dewpoint_c", "humidity_percent", "wind_speed_kmh", "cloud_cover_percent")
    missing = [field for field in required if _missing_or_nonfinite(record.get(field))]
    source = record.get("source", "unknown")
    if missing:
        return {
            "status": "UNAVAILABLE",
            "fog_favourability_score": None,
            "visibility_risk_score": None,
            "combined_road_risk_score": None,
            "risk_category": "UNAVAILABLE",
            "confidence": 0.0,
            "data_quality": {"status": "MISSING_REQUIRED_FEATURES", "completeness": 0.0, "missing_features": missing},
            "contributing_features": {},
            "data_sources": [source],
            "predicted_visibility_m": None,
            "valid_time": record.get("valid_time"),
        }

    fog = estimate_fog_favourability(
        temperature=float(record["temperature_c"]),
        dew_point=float(record["dewpoint_c"]),
        humidity=float(record["humidity_percent"]),
        wind_speed=float(record["wind_speed_kmh"]),
        cloud_cover=float(record["cloud_cover_percent"]),
    )
    fog_score = float(fog["fog_favourability_score"])
    visibility_risk = visibility_risk_index(record.get("visibility_m"))
    if visibility_risk is None:
        combined = fog_score
        visibility_status = "NOT_AVAILABLE"
        confidence = 0.45 * config.forecast_source_quality
    else:
        combined = config.fog_weight * fog_score + config.visibility_weight * visibility_risk
        visibility_status = "OBSERVED_OR_FORECAST"
        confidence = config.forecast_source_quality

    completeness = len(required) / len(required)
    satellite_flag = record.get("satellite_fog_indicator")
    if satellite_flag in (0, 1) and config.satellite_fog_weight:
        combined = (1 - config.satellite_fog_weight) * combined + config.satellite_fog_weight * (100.0 * satellite_flag)
    quality_status = "COMPLETE" if visibility_risk is not None else "PARTIAL_VISIBILITY"
    satellite = record.get("satellite_features")
    return {
        "status": "OK",
        "fog_favourability_score": round(fog_score, 2),
        "visibility_risk_score": round(visibility_risk, 2) if visibility_risk is not None else None,
        "combined_road_risk_score": round(combined, 2),
        "risk_category": risk_category(combined, config),
        "confidence": round(confidence, 3),
        "data_quality": {"status": quality_status, "completeness": completeness, "missing_features": []},
        "contributing_features": {
            "temperature_c": record["temperature_c"],
            "dewpoint_c": record["dewpoint_c"],
            "humidity_percent": record["humidity_percent"],
            "wind_speed_kmh": record["wind_speed_kmh"],
            "cloud_cover_percent": record["cloud_cover_percent"],
            "visibility_m": record.get("visibility_m"),
            "satellite_features": satellite,
        },
        "data_sources": [source] + ([record.get("satellite_source")] if record.get("satellite_source") else []),
        "synthetic": bool((satellite or {}).get("synthetic") or record.get("synthetic")),
        "predicted_visibility_m": record.get("visibility_m"),
        "valid_time": record.get("valid_time"),
        "visibility_status": visibility_status,
    }


def edge_cost(edge: Mapping[str, Any], mode: str = "balanced", fog_penalty_lambda: float | None = None) -> float:
    """Return a non-negative cost suitable for A*/Dijkstra consumers."""
    modes = {"distance": 0.0, "balanced": 1.0, "fog_averse": 3.0}
    if mode not in modes:
        raise ValueError("mode must be distance, balanced, or fog_averse")
    penalty = modes[mode] if fog_penalty_lambda is None else float(fog_penalty_lambda)
    distance = float(edge.get("length_m", 0.0))
    risk = float(edge.get("combined_edge_risk_score") or 0.0) / 100.0
    return max(0.0, distance * (1.0 + penalty * risk))


def _weighted_mean(samples: list[Mapping[str, Any]], field: str, length_m: float) -> float | None:
    valid = [sample for sample in samples if sample.get(field) is not None]
    if not valid or length_m <= 0:
        return None
    total = 0.0
    weight = 0.0
    for left, right in zip(samples, samples[1:]):
        left_value = left.get(field)
        right_value = right.get(field)
        segment = float(right["distance_from_start_m"]) - float(left["distance_from_start_m"])
        if left_value is None or right_value is None:
            continue
        total += segment * (float(left_value) + float(right_value)) / 2
        weight += segment
    return total / weight if weight else None


def _aggregate_edge(edge: Mapping[str, Any], point_scores: list[Mapping[str, Any]], length_m: float, entry: datetime, exit_: datetime, config: ScoringConfig) -> dict[str, Any]:
    usable = [point for point in point_scores if point.get("combined_road_risk_score") is not None]
    mean_risk = _weighted_mean(point_scores, "combined_road_risk_score", length_m)
    mean_fog = _weighted_mean(point_scores, "fog_favourability_score", length_m)
    mean_visibility = _weighted_mean(point_scores, "visibility_risk_score", length_m)
    max_risk = max((float(point["combined_road_risk_score"]) for point in usable), default=None)
    max_fog = max((float(point["fog_favourability_score"]) for point in usable), default=None)
    max_visibility = max((float(point["visibility_risk_score"]) for point in usable if point.get("visibility_risk_score") is not None), default=None)
    minimum_visibility = min((float(point["predicted_visibility_m"]) for point in usable if point.get("predicted_visibility_m") is not None), default=None)
    high_length = 0.0
    for left, right in zip(point_scores, point_scores[1:]):
        if left.get("combined_road_risk_score") is not None and right.get("combined_road_risk_score") is not None:
            if max(float(left["combined_road_risk_score"]), float(right["combined_road_risk_score"])) >= config.high_risk_threshold:
                high_length += float(right["distance_from_start_m"]) - float(left["distance_from_start_m"])
    result = {
        "edge_id": edge["edge_id"],
        "source": edge["source"],
        "target": edge["target"],
        "length_m": round(length_m, 2),
        "sample_count": len(point_scores),
        "mean_fog_favourability_score": round(mean_fog, 2) if mean_fog is not None else None,
        "max_fog_favourability_score": round(max_fog, 2) if max_fog is not None else None,
        "mean_visibility_risk_score": round(mean_visibility, 2) if mean_visibility is not None else None,
        "max_visibility_risk_score": round(max_visibility, 2) if max_visibility is not None else None,
        "combined_edge_risk_score": round(mean_risk, 2) if mean_risk is not None else None,
        "max_combined_road_risk_score": round(max_risk, 2) if max_risk is not None else None,
        "minimum_predicted_visibility_m": round(minimum_visibility, 2) if minimum_visibility is not None else None,
        "high_risk_distance_fraction": round(high_length / length_m, 4) if length_m else 0.0,
        "risk_category": risk_category(mean_risk, config) if mean_risk is not None else "UNAVAILABLE",
        "confidence": round(sum(float(point.get("confidence", 0.0)) for point in usable) / len(usable), 3) if usable else 0.0,
        "data_quality": "COMPLETE" if len(usable) == len(point_scores) else "PARTIAL",
        "entry_time": _iso(entry),
        "exit_time": _iso(exit_),
        "estimated_travel_time_s": round((exit_ - entry).total_seconds(), 2),
        "points": point_scores,
    }
    result["distance_cost"] = result["length_m"]
    result["balanced_cost"] = edge_cost(result, "balanced", config.fog_penalty_lambda)
    result["fog_averse_cost"] = edge_cost(result, "fog_averse", config.fog_penalty_lambda)
    return result


async def _call_provider(provider: Callable[..., Any], points: list[dict[str, float]], start: datetime, end: datetime) -> list[dict[str, Any]]:
    result = provider(points, start, end)
    if inspect.isawaitable(result):
        result = await result
    if not isinstance(result, list):
        raise ValueError("weather provider must return a list of records")
    return result


async def score_road_graph(graph: Mapping[str, Any], departure_time: datetime | str, vehicle_profile: Mapping[str, Any] | None = None, scoring_config: Mapping[str, Any] | None = None, weather_provider: Callable[..., Any] | None = None, edge_entry_times: Mapping[str, datetime | str] | None = None, node_arrival_times: Mapping[str, datetime | str] | None = None) -> dict[str, Any]:
    """Score an arbitrary directed road graph without changing its IDs/connectivity."""
    nodes, edges = validate_graph(graph)
    config = ScoringConfig.from_mapping(scoring_config)
    departure = _parse_utc(departure_time)
    node_map = {node["node_id"]: node for node in nodes}
    provider = weather_provider or fetch_forecast_for_coordinates

    edge_context = []
    all_points: list[dict[str, Any]] = []
    for edge in edges:
        length_m = _edge_length_m(edge, node_map)
        travel_s = _edge_travel_time_s(edge, length_m, config, vehicle_profile)
        entry = _parse_utc(edge_entry_times[edge["edge_id"]]) if edge_entry_times and edge["edge_id"] in edge_entry_times else departure
        exit_ = entry + timedelta(seconds=travel_s)
        source = node_map[edge["source"]]
        target = node_map[edge["target"]]
        sampled = sample_edge_points(source, target, length_m, config.max_sample_spacing_m)
        for point in sampled:
            fraction = point["distance_from_start_m"] / length_m if length_m else 0.0
            point["valid_time"] = _iso(entry + (exit_ - entry) * fraction)
            point["cache_key"] = (round(point["lat"], 5), round(point["lon"], 5), point["valid_time"])
            all_points.append(point)
        edge_context.append((edge, length_m, entry, exit_, sampled))

    for node in nodes:
        node_time = _parse_utc(node_arrival_times[node["node_id"]]) if node_arrival_times and node["node_id"] in node_arrival_times else departure
        all_points.append({"lat": node["lat"], "lon": node["lon"], "valid_time": _iso(node_time), "cache_key": (round(node["lat"], 5), round(node["lon"], 5), _iso(node_time))})

    unique: dict[tuple[Any, ...], dict[str, Any]] = {}
    for point in all_points:
        unique.setdefault(point["cache_key"], point)
    if len({key[:2] for key in unique}) > MAX_FORECAST_POINTS:
        raise ValueError(f"graph needs more than {MAX_FORECAST_POINTS} forecast points; send a smaller graph"
                         " or a larger max_sample_spacing_m")
    all_times = [departure]
    all_times.extend(context[2] for context in edge_context)
    all_times.extend(context[3] for context in edge_context)
    earliest = min(all_times)
    latest = max(all_times)
    records = await _call_provider(provider, list(unique.values()), earliest, latest)
    by_location: dict[tuple[float, float], list[dict[str, Any]]] = {}
    for record in records:
        try:
            key = (round(float(record["latitude"]), 5), round(float(record["longitude"]), 5))
        except (KeyError, TypeError, ValueError):
            continue
        by_location.setdefault(key, []).append(record)

    def score_point(point: Mapping[str, Any]) -> dict[str, Any]:
        key = point["cache_key"]
        candidates = by_location.get((key[0], key[1]), [])
        target_time = _parse_utc(point["valid_time"])
        record = min(candidates, key=lambda candidate: abs(_parse_utc(candidate["valid_time"]) - target_time), default=None)
        if record is not None and abs(_parse_utc(record["valid_time"]) - target_time) > timedelta(minutes=60):
            record = None
        if record is None:
            record = {"source": "unavailable", "valid_time": point["valid_time"]}
        score = score_weather_record(record, config)
        return {"latitude": point["lat"], "longitude": point["lon"], "valid_time": point["valid_time"], **score}

    node_results = []
    for node in nodes:
        node_time = _parse_utc(node_arrival_times[node["node_id"]]) if node_arrival_times and node["node_id"] in node_arrival_times else departure
        point = next(point for point in all_points if point["cache_key"] == (round(node["lat"], 5), round(node["lon"], 5), _iso(node_time)))
        node_results.append({"node_id": node["node_id"], "lat": node["lat"], "lon": node["lon"], "arrival_time": _iso(node_time), **score_point(point)})

    edge_results = []
    for edge, length_m, entry, exit_, sampled in edge_context:
        scores = []
        for point in sampled:
            scored = score_point(point)
            scored["distance_from_start_m"] = point["distance_from_start_m"]
            scores.append(scored)
        edge_results.append(_aggregate_edge(edge, scores, length_m, entry, exit_, config))

    return {
        "departure_time": _iso(departure),
        "time_basis": "UTC; graph-wide scoring uses departure_time for nodes and each edge entry time",
        "model": "transparent_heuristic_v0.2",
        "calibration_note": "Scores are heuristic risk indices, not calibrated probabilities.",
        "nodes": node_results,
        "edges": edge_results,
        "data_provenance": {"weather_provider": getattr(provider, "__name__", provider.__class__.__name__), "station_xgboost_used": False,
                            "stale": any(r.get("stale") for r in records),
                            "problem": getattr(getattr(records, "problem", None), "reason", None)},
    }


async def score_route(route: Mapping[str, Any], departure_time: datetime | str, vehicle_profile: Mapping[str, Any] | None = None, scoring_config: Mapping[str, Any] | None = None, weather_provider: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Score an ordered coordinate route using the same graph scoring engine."""
    coordinates = route.get("coordinates")
    if not isinstance(coordinates, list) or len(coordinates) < 2:
        raise ValueError("route.coordinates must contain at least two [lon, lat] points")
    nodes = [{"node_id": f"route_node_{index}", "lat": float(pair[1]), "lon": float(pair[0])} for index, pair in enumerate(coordinates)]
    edges = []
    for index in range(len(nodes) - 1):
        edge = {"edge_id": f"route_edge_{index}", "source": nodes[index]["node_id"], "target": nodes[index + 1]["node_id"]}
        if isinstance(route.get("travel_time_s"), list) and index < len(route["travel_time_s"]):
            edge["travel_time_s"] = route["travel_time_s"][index]
        edges.append(edge)
    config = ScoringConfig.from_mapping(scoring_config)
    parsed_departure = _parse_utc(departure_time)
    node_map = {node["node_id"]: node for node in nodes}
    edge_entry_times = {}
    node_arrival_times = {nodes[0]["node_id"]: parsed_departure}
    cursor = parsed_departure
    for edge in edges:
        length_m = _edge_length_m(edge, node_map)
        travel_s = _edge_travel_time_s(edge, length_m, config, vehicle_profile)
        edge_entry_times[edge["edge_id"]] = cursor
        cursor = cursor + timedelta(seconds=travel_s)
        node_arrival_times[edge["target"]] = cursor
    result = await score_road_graph(
        {"nodes": nodes, "edges": edges},
        departure_time,
        vehicle_profile,
        scoring_config,
        weather_provider,
        edge_entry_times,
        node_arrival_times,
    )
    usable = [edge for edge in result["edges"] if edge["combined_edge_risk_score"] is not None]
    total_distance = sum(edge["length_m"] for edge in result["edges"])
    return {**result, "route_summary": {"total_distance_m": round(total_distance, 2), "estimated_travel_time_s": round(sum(edge["estimated_travel_time_s"] for edge in result["edges"]), 2), "mean_risk_score": round(sum(edge["combined_edge_risk_score"] * edge["length_m"] for edge in usable) / sum(edge["length_m"] for edge in usable), 2) if usable else None, "maximum_risk_score": max((edge["max_combined_road_risk_score"] for edge in usable), default=None), "minimum_predicted_visibility_m": min((edge["minimum_predicted_visibility_m"] for edge in usable if edge["minimum_predicted_visibility_m"] is not None), default=None)}}
