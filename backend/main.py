
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from models.spatial_interpolation import build_interpolated_grid
from services.route_fog import build_route_fog_forecast
from services.routing_api import fetch_routes
from pydantic import BaseModel
from typing import List, Dict, Any
from models.fog_predictor import predict_station
from services.graph_fog_scoring import score_road_graph, score_route


from services.weather_api import fetch_weather
from models.fog_estimator import estimate_fog_favourability
from pathfinding.api import router as routing_router

app = FastAPI(
    title="FogRoute API",
    description="Weather-powered road fog estimation prototype",
    version="0.1.0",
)

app.add_middleware(
    CORSMiddleware,
   allow_origins=[
    "http://localhost:3000",
    "http://localhost:5173",
],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# The pathfinding branch is mounted as a separate versioned API.  It consumes
# the same weather/fog adapters but keeps graph search independent of model
# internals.  The legacy prototype endpoints above remain compatible.
app.include_router(routing_router)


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

    except Exception as error:
        raise HTTPException(
            status_code=502,
            detail=f"Route fog estimation failed: {str(error)}",
        )
class FogPredictionRequest(BaseModel):
    observations: List[Dict[str, Any]]


class RoadGraphScoreRequest(BaseModel):
    graph: Dict[str, Any]
    departure_time: str
    vehicle_profile: Dict[str, Any] | None = None
    scoring_config: Dict[str, Any] | None = None


class RouteScoreRequest(BaseModel):
    route: Dict[str, Any]
    departure_time: str
    vehicle_profile: Dict[str, Any] | None = None
    scoring_config: Dict[str, Any] | None = None


@app.post("/api/score-road-graph")
async def score_road_graph_endpoint(request: RoadGraphScoreRequest):
    try:
        return await score_road_graph(
            request.graph,
            request.departure_time,
            request.vehicle_profile,
            request.scoring_config,
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error))
    except Exception as error:
        raise HTTPException(status_code=502, detail=f"Road graph scoring failed: {error}")


@app.post("/api/score-route")
async def score_route_endpoint(request: RouteScoreRequest):
    try:
        return await score_route(
            request.route,
            request.departure_time,
            request.vehicle_profile,
            request.scoring_config,
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error))
    except Exception as error:
        raise HTTPException(status_code=502, detail=f"Route scoring failed: {error}")


@app.get("/api/predict-station/{station}")
async def predict_station_endpoint(station: str):

    try:
        return {
            "project": "FogRoute",
            **predict_station(station.upper())
        }

    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error))

    except Exception as error:
        raise HTTPException(status_code=500, detail=str(error))
