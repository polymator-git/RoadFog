
import { useEffect, useMemo, useState } from "react";
import {
  MapContainer,
  TileLayer,
  Polyline,
  CircleMarker,
  Popup,
  useMap,
} from "react-leaflet";
import "leaflet/dist/leaflet.css";
import "./App.css";

interface FogPoint {
  point_index: number;
  latitude: number;
  longitude: number;
  temperature_c: number;
  humidity_percent: number;
  dew_point_c: number;
  wind_speed_kmh: number;
  model_visibility_m: number | null;
  fog_favourability_score: number;
  dewpoint_depression_c: number;
}

interface HourForecast {
  timestamp: string;
  points: FogPoint[];
}

interface Route {
  route_id: number;
  distance_km: number;
  duration_minutes: number;
  geometry: [number, number][];
  sampled_points: number;
  hourly_forecast: HourForecast[];
}

interface ApiResponse {
  project: string;
  model: string;
  routes: Route[];
}

function scoreColor(score: number) {
  if (score >= 75) return "#e56b5d";
  if (score >= 50) return "#e8a34b";
  if (score >= 30) return "#d8c46a";
  return "#69b99b";
}

function formatTime(timestamp: string) {
  return new Date(timestamp).toLocaleString("en-IN", {
    weekday: "short",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function MapResizer() {
  const map = useMap();

  useEffect(() => {
    setTimeout(() => map.invalidateSize(), 100);
  }, [map]);

  return null;
}

export default function App() {
  const [data, setData] = useState<ApiResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [selectedRoute, setSelectedRoute] = useState(0);
  const [selectedHour, setSelectedHour] = useState(0);

  useEffect(() => {
    async function loadRoutes() {
      try {
        const response = await fetch(
          "http://127.0.0.1:8000/api/route-fog?hours=24"
        );

        if (!response.ok) {
          throw new Error(`Backend returned ${response.status}`);
        }

        const result: ApiResponse = await response.json();
        setData(result);
      } catch (err) {
        setError(
          err instanceof Error ? err.message : "Unable to load route data"
        );
      } finally {
        setLoading(false);
      }
    }

    loadRoutes();
  }, []);

  const routes = data?.routes ?? [];
  const activeRoute = routes[selectedRoute];
  const hourlyForecast = activeRoute?.hourly_forecast ?? [];
  const currentHour = hourlyForecast[selectedHour];
  const points = currentHour?.points ?? [];

  const averageScore = useMemo(() => {
    if (!points.length) return 0;

    return (
      points.reduce(
        (total, point) => total + point.fog_favourability_score,
        0
      ) / points.length
    );
  }, [points]);

  const highestFogPoints = useMemo(() => {
    return [...points]
      .sort(
        (a, b) =>
          b.fog_favourability_score - a.fog_favourability_score
      )
      .slice(0, 5);
  }, [points]);

  if (loading) {
    return (
      <div className="loading-screen">
        <div className="loader" />
        <h2>Loading FogRoute</h2>
        <p>Retrieving routes and weather forecasts...</p>
      </div>
    );
  }

  if (error || !data || routes.length === 0) {
    return (
      <div className="loading-screen">
        <h2>Unable to load FogRoute</h2>
        <p>{error || "No routes were returned by the backend."}</p>
        <p>Make sure the FastAPI backend is running.</p>
      </div>
    );
  }

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          <div className="brand-icon">F</div>
          <div>
            <h1>FogRoute</h1>
            <p>Road fog intelligence</p>
          </div>
        </div>

        <div className="live-status">
          <span className="status-dot" />
          WEATHER FORECAST CONNECTED
        </div>
      </header>

      <main className="dashboard">
        <section className="map-section">
          <div className="section-heading">
            <div>
              <p className="eyebrow">ROUTE INTELLIGENCE</p>
              <h2>Delhi → Chandigarh</h2>
              <p className="subheading">
                Predicted fog conditions along candidate driving routes
              </p>
            </div>
            <span className="data-tag">EXPERIMENTAL MODEL</span>
          </div>

          <div className="map-wrapper">
            <MapContainer
              center={[29.65, 77.0]}
              zoom={7}
              scrollWheelZoom={true}
              className="fog-map"
            >
              <MapResizer />

              <TileLayer
                attribution='&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>'
                url="https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png"
              />

              {routes.map((route, index) => {
                const positions = route.geometry.map(
                  ([longitude, latitude]) =>
                    [latitude, longitude] as [number, number]
                );

                return (
                  <Polyline
                    key={route.route_id}
                    positions={positions}
                    pathOptions={{
                      color: index === selectedRoute ? "#3478f6" : "#8c969f",
                      weight: index === selectedRoute ? 6 : 4,
                      opacity: index === selectedRoute ? 0.95 : 0.5,
                      dashArray: index === selectedRoute ? undefined : "8 8",
                    }}
                  />
                );
              })}

              {points.map((point) => (
                <CircleMarker
                  key={point.point_index}
                  center={[point.latitude, point.longitude]}
                  radius={6}
                  pathOptions={{
                    color: "#ffffff",
                    weight: 1.5,
                    fillColor: scoreColor(
                      point.fog_favourability_score
                    ),
                    fillOpacity: 0.95,
                  }}
                >
                  <Popup>
                    <div className="popup-content">
                      <strong>
                        Road point {point.point_index + 1}
                      </strong>
                      <p>
                        Fog favourability:{" "}
                        {point.fog_favourability_score.toFixed(1)}/100
                      </p>
                      <p>
                        Model visibility:{" "}
                        {point.model_visibility_m == null
                          ? "Unavailable"
                          : `${(point.model_visibility_m / 1000).toFixed(2)} km`}
                      </p>
                      <p>
                        Humidity: {point.humidity_percent.toFixed(1)}%
                      </p>
                      <p>
                        Temperature: {point.temperature_c.toFixed(1)}°C
                      </p>
                    </div>
                  </Popup>
                </CircleMarker>
              ))}
            </MapContainer>

            <div className="map-legend">
              <span><i className="legend-dot low" /> Lower</span>
              <span><i className="legend-dot medium" /> Moderate</span>
              <span><i className="legend-dot high" /> Higher</span>
              <span><i className="legend-dot severe" /> Very high</span>
            </div>
          </div>

          <div className="timeline-panel">
            <div className="timeline-heading">
              <div>
                <p className="eyebrow">FORECAST TIMELINE</p>
                <h3>{currentHour ? formatTime(currentHour.timestamp) : "No forecast"}</h3>
              </div>
              <span>{selectedHour + 1} / {hourlyForecast.length} hours</span>
            </div>

            <input
              className="timeline-slider"
              type="range"
              min={0}
              max={Math.max(0, hourlyForecast.length - 1)}
              value={selectedHour}
              onChange={(event) =>
                setSelectedHour(Number(event.target.value))
              }
            />

            <div className="timeline-labels">
              <span>Now</span>
              <span>Next 24 hours</span>
            </div>
          </div>
        </section>

        <aside className="side-panel">
          <div className="panel-card">
            <p className="eyebrow">CANDIDATE ROUTES</p>
            <h3>Compare routes</h3>

            {routes.map((route, index) => (
              <button
                key={route.route_id}
                className={`route-option ${
                  selectedRoute === index ? "selected" : ""
                }`}
                onClick={() => {
                  setSelectedRoute(index);
                  setSelectedHour(0);
                }}
              >
                <div className="route-option-top">
                  <strong>Route {index + 1}</strong>
                  <span>
                    {selectedRoute === index ? "Selected" : "View route"}
                  </span>
                </div>
                <div className="route-stats">
                  <span>{route.distance_km.toFixed(1)} km</span>
                  <span>{Math.round(route.duration_minutes)} min</span>
                </div>
              </button>
            ))}
          </div>

          <div className="panel-card">
            <p className="eyebrow">CURRENT FORECAST</p>
            <h3>Route conditions</h3>

            <div className="score-display">
              <div>
                <span className="score-number">
                  {averageScore.toFixed(1)}
                </span>
                <span className="score-unit">/100</span>
              </div>
              <p>Average fog-favourability score</p>
            </div>

            <div className="metric-row">
              <span>Road sample points</span>
              <strong>{points.length}</strong>
            </div>

            <div className="metric-row">
              <span>Route distance</span>
              <strong>{activeRoute?.distance_km.toFixed(1)} km</strong>
            </div>

            <div className="metric-row">
              <span>Driving duration</span>
              <strong>{Math.round(activeRoute?.duration_minutes ?? 0)} min</strong>
            </div>
          </div>

          <div className="panel-card">
            <p className="eyebrow">AREAS TO WATCH</p>
            <h3>Highest fog favourability</h3>

            {highestFogPoints.map((point) => (
              <div className="watch-row" key={point.point_index}>
                <div>
                  <strong>Point {point.point_index + 1}</strong>
                  <span>
                    {point.latitude.toFixed(3)}, {point.longitude.toFixed(3)}
                  </span>
                </div>
                <strong
                  style={{
                    color: scoreColor(point.fog_favourability_score),
                  }}
                >
                  {point.fog_favourability_score.toFixed(0)}
                </strong>
              </div>
            ))}
          </div>

          <div className="disclaimer">
            Forecast visibility is numerical weather-model output, not a
            direct road observation. Fog-favourability scores are
            experimental and are not calibrated probabilities or
            safety guarantees.
          </div>
        </aside>
      </main>
    </div>
  );
}
