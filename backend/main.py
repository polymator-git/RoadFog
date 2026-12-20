
import os
import threading
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from models.spatial_interpolation import build_interpolated_grid
from pydantic import AwareDatetime, BaseModel
from services.graph_fog_scoring import score_road_graph, score_route
from services.route_fog import build_route_fog_forecast
from services.routing_api import fetch_routes

from services.weather_api import ForecastUnavailable, fetch_weather
from models.fog_estimator import estimate_fog_favourability
from pathfinding.api import router as routing_router
from pathfinding.background_refresh import BackgroundRefresher
from pathfinding.environment import register_open_meteo, register_station_model
from pathfinding.scenarios import register_demo_scenarios
from pathfinding.forecast_field import router as field_router
from pathfinding.navigation import router as navigation_router
from pathfinding.regions import load_regions, store_path
from pathfinding.storage import load_env_file, read_ahead

DEFAULT_CORS_ORIGINS = ("http://localhost:3000", "http://localhost:5173")


def cors_origins(environ=None) -> list[str]:
    """Allowed browser origins: comma-separated FOGROUTE_CORS_ORIGINS (also
    read from backend/.env), else the local development servers."""
    if environ is None:
        load_env_file()
        environ = os.environ
    raw = environ.get("FOGROUTE_CORS_ORIGINS", "").strip()
    if not raw:
        return list(DEFAULT_CORS_ORIGINS)
    return [origin.strip().rstrip("/") for origin in raw.split(",") if origin.strip()]


CORS_ORIGINS = cors_origins()


@asynccontextmanager
async def lifespan(_: FastAPI):
    """With FOGROUTE_READ_AHEAD=1, read the road stores into memory in the
    background, so that the first route does not wait for a slow disk.

    With FOGROUTE_BACKGROUND_REFRESH=1 (the default), periodically re-warm the
    Open-Meteo cache for cells route requests have recently touched, so a later
    nearby request finds a warm cache instead of paying forecast latency itself."""
    stopping = threading.Event()
    if os.environ.get("FOGROUTE_READ_AHEAD", "0") == "1":
        stores = (store_path(region) for region in load_regions())  # looked up in the thread: a drive may hang
        threading.Thread(target=read_ahead, args=(stores, stopping.is_set), daemon=True, name="read-ahead").start()
    if os.environ.get("FOGROUTE_BACKGROUND_REFRESH", "1") == "1":
        _refresher.start()
    yield
    stopping.set()
    _refresher.stop()


app = FastAPI(
    lifespan=lifespan,
    title="FogRoute API",
    description="Weather-powered road fog estimation prototype",
    version="0.1.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    # Browsers refuse credentials with a wildcard origin; none are needed then.
    allow_credentials="*" not in CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)


app.include_router(routing_router)
app.include_router(navigation_router)
app.include_router(field_router)
_provider = register_open_meteo()
_station_model = register_station_model(_provider)
register_demo_scenarios()  # simulated, always labelled; see pathfinding/scenarios.py
_refresher = BackgroundRefresher(_provider)


@app.get("/")
def home():
    return {
        "project": "FogRoute",
        "version": "0.1.0",
        "status": "running",
    }


@app.get("/api/fog-map")
async def get_fog_map(
    hours: int = Query(default=6, ge=1, le=48)
):
    try:
        locations = await fetch_weather()

        forecast = []

        for location in locations:
            hourly = location["hourly"]
            results = []

            for i, timestamp in enumerate(hourly["time"][:hours]):
                temperature = hourly["temperature_2m"][i]
                humidity = hourly["relative_humidity_2m"][i]
                dew_point = hourly["dew_point_2m"][i]
                wind_speed = hourly["wind_speed_10m"][i]
                wind_direction = hourly["wind_direction_10m"][i]
                cloud_cover = hourly["cloud_cover"][i]

                required_values = [
                    temperature,
                    humidity,
                    dew_point,
                    wind_speed,
                    cloud_cover,
                ]

                if any(value is None for value in required_values):
                    continue

                estimate = estimate_fog_favourability(
                    temperature=temperature,
                    dew_point=dew_point,
                    humidity=humidity,
                    wind_speed=wind_speed,
                    cloud_cover=cloud_cover,
                )

                results.append({
                    "timestamp": timestamp,
                    "temperature_c": temperature,
                    "humidity_percent": humidity,
                    "dew_point_c": dew_point,
                    "wind_speed_kmh": wind_speed,
                    "wind_direction_degrees": wind_direction,
                    "cloud_cover_percent": cloud_cover,
                    "model_visibility_m": hourly["visibility"][i],
                    **estimate,
                })

            forecast.append({
                "location": location["name"],
                "latitude": location["latitude"],
                "longitude": location["longitude"],
                "retrieved_at": location["retrieved_at"],
                "stale": location["stale"],
                "forecast": results,
            })

        return {
            "project": "FogRoute",
            "model": "experimental_heuristic_v0.1",
            "description": (
                "Fog favourability scores, not calibrated "
                "fog probabilities."
            ),
            "hours_requested": hours,
            "locations": forecast,
        }

    except ForecastUnavailable as error:
        raise HTTPException(status_code=503, detail=str(error))
    except Exception as error:
        raise HTTPException(
            status_code=502,
            detail=f"Weather data retrieval failed: {str(error)}",
        )

@app.get("/api/fog-grid")
async def get_fog_grid(hours: int = Query(default=6, ge=1, le=48)):
    try:
        # Reuse our existing weather-fetching and estimation pipeline.
        base_data = await get_fog_map(hours)

        locations = base_data["locations"]

        grid = build_interpolated_grid(
            locations=locations,
            hours=hours,
            estimate_function=estimate_fog_favourability,
        )

        return {
            "project": "FogRoute",
            "model": "experimental_idw_interpolation_v0.1",
            "description": (
                "Interpolated weather estimates along the corridor. "
                "Fog-favourability scores are experimental, not calibrated probabilities."
            ),
            "interpolation": "Inverse Distance Weighting (IDW)",
            "spacing_km": 10,
            "forecast": grid,
        }

    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(
            status_code=502,
            detail=f"Fog grid generation failed: {str(error)}",
        )

@app.get("/api/routes")
async def get_routes():
    try:
        routes = await fetch_routes()

        return {
            "project": "FogRoute",
            "origin": "Delhi",
            "destination": "Chandigarh",
            "routing_provider": "OSRM / OpenStreetMap",
            "routes": routes,
        }

    except Exception as error:
        raise HTTPException(
            status_code=502,
            detail=f"Route retrieval failed: {str(error)}",
        )

@app.get("/api/route-fog")
async def get_route_fog(hours: int = Query(default=24, ge=1, le=48)):
    try:
        routes = await build_route_fog_forecast(hours)

        return {
            "project": "FogRoute",
            "model": "experimental_route_fog_v0.1",
            "description": (
                "Weather variables interpolated along candidate driving routes. "
                "Fog scores are experimental and are not calibrated probabilities. "
                "Visibility is forecast-model data, not direct road observations."
            ),
            "spatial_interpolation": "Inverse Distance Weighting",
            "routes": routes,
        }

    except ForecastUnavailable as error:
        raise HTTPException(status_code=503, detail=str(error))
    except Exception as error:
        raise HTTPException(
            status_code=502,
            detail=f"Route fog estimation failed: {str(error)}",
        )


class RoadGraphScoreRequest(BaseModel):
    graph: dict[str, Any]
    departure_time: AwareDatetime
    vehicle_profile: dict[str, Any] | None = None
    scoring_config: dict[str, Any] | None = None


class RouteScoreRequest(BaseModel):
    route: dict[str, Any]
    departure_time: AwareDatetime
    vehicle_profile: dict[str, Any] | None = None
    scoring_config: dict[str, Any] | None = None


@app.post("/api/score-road-graph")
async def score_road_graph_endpoint(request: RoadGraphScoreRequest):
    """Heuristic fog risk for every node and edge of a graph the client sends."""
    try:
        return await score_road_graph(request.graph, request.departure_time, request.vehicle_profile,
                                      request.scoring_config)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error))
    except ForecastUnavailable as error:
        raise HTTPException(status_code=503, detail=str(error))
    except Exception as error:
        raise HTTPException(status_code=502, detail=f"Road graph scoring failed: {type(error).__name__}")


@app.post("/api/score-route")
async def score_route_endpoint(request: RouteScoreRequest):
    """Heuristic fog risk along one ordered line of coordinates."""
    try:
        return await score_route(request.route, request.departure_time, request.vehicle_profile,
                                 request.scoring_config)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error))
    except ForecastUnavailable as error:
        raise HTTPException(status_code=503, detail=str(error))
    except Exception as error:
        raise HTTPException(status_code=502, detail=f"Route scoring failed: {type(error).__name__}")


@app.get("/api/predict-station/{station}")
def predict_station_endpoint(station: str):
    """Low visibility 30 minutes ahead at one METAR station (trained XGBoost model).

    Not used for routing: it needs six hours of observations from a known
    station, so it cannot score an arbitrary road or a later arrival time."""
    try:  # loads pandas and xgboost: optional, and only when asked
        from models.fog_predictor import ObservationsUnavailable, predict_station
    except ImportError:
        raise HTTPException(status_code=503, detail="the station model is not installed (requirements-station.txt)")

    try:
        return {"project": "FogRoute", **predict_station(station.upper())}
    except ObservationsUnavailable as error:
        raise HTTPException(status_code=503, detail=str(error))
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error))
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"Station prediction failed: {type(error).__name__}")
