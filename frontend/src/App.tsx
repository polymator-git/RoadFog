import { useEffect, useMemo, useRef, useState } from "react";
import { MapContainer, TileLayer, Polyline, Popup, CircleMarker, useMap, useMapEvents } from "react-leaflet";
import "leaflet/dist/leaflet.css";
import "./App.css";

type Point = { lat: number; lon: number };
type LocationState = Point & { accuracy?: number; timestamp: number };
type Segment = {
  geometry_start?: number;
  road_class?: string;
  predicted_visibility_m?: number | null;
  fog_score?: number | null;
  severity?: string;
  effective_speed_kmh?: number | null;
  duration_s?: number;
  confidence?: number | null;
  data_source?: string | null;
  data_valid_time?: string | null;
  exposure_status?: string;
};
type Route = {
  id: string;
  geometry?: [number, number][];
  length_m?: number;
  drive_s?: number;
  arrival?: string;
  segments?: Segment[];
  fog_summary?: { minimum_visibility_m?: number | null; overall_severity?: string; unknown_segments?: number };
};
type ApiResponse = {
  status: string;
  routes?: Route[];
  recommended?: string | null;
  warnings?: string[];
  synthetic_exposure?: boolean;
  provenance?: { graph?: { osm_timestamp?: string }; exposure?: { source?: string } };
};

const API = "http://127.0.0.1:8000";
const DEFAULT_SOURCE = { lat: 28.6139, lon: 77.209 };
const DEFAULT_DESTINATION = { lat: 30.7333, lon: 76.7794 };

function severityColor(value?: string) {
  switch ((value || "UNKNOWN").toUpperCase()) {
    case "CLEAR": return "#55c99a";
    case "MODERATE": return "#d8c46a";
    case "HIGH": return "#e8a34b";
    case "SEVERE": return "#e56b5d";
    default: return "#8c969f";
  }
}

function formatDuration(seconds?: number) {
  if (seconds == null) return "—";
  return `${Math.round(seconds / 60)} min`;
}

function MapResizer() {
  const map = useMap();
  useEffect(() => { setTimeout(() => map.invalidateSize(), 100); }, [map]);
  return null;
}

function MapClickSelector({ onClick }: { onClick: (point: Point) => void }) {
  useMapEvents({ click(event) { onClick({ lat: event.latlng.lat, lon: event.latlng.lng }); } });
  return null;
}

function segmentLines(route: Route) {
  const geometry = route.geometry || [];
  return (route.segments || []).map((segment, index) => {
    const start = segment.geometry_start ?? index;
    const end = route.segments?.[index + 1]?.geometry_start ?? geometry.length;
    const line = geometry.slice(start, Math.max(start + 2, end));
    return { segment, line };
  }).filter(item => item.line.length >= 2);
}

export default function App() {
  const [source, setSource] = useState<Point>(DEFAULT_SOURCE);
  const [destination, setDestination] = useState<Point>(DEFAULT_DESTINATION);
  const [selecting, setSelecting] = useState<"source" | "destination">("source");
  const [liveForecast, setLiveForecast] = useState(false);
  const [data, setData] = useState<ApiResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [selectedRoute, setSelectedRoute] = useState(0);
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [simulationIndex, setSimulationIndex] = useState(0);
  const [currentLocation, setCurrentLocation] = useState<LocationState | null>(null);
  const [gpsState, setGpsState] = useState<"idle" | "requesting" | "active" | "denied" | "error">("idle");
  const watchId = useRef<number | null>(null);
  const lastGpsSend = useRef<LocationState | null>(null);

  useEffect(() => () => {
    if (watchId.current !== null && typeof navigator !== "undefined" && navigator.geolocation) {
      navigator.geolocation.clearWatch(watchId.current);
    }
  }, []);

  const request = useMemo(() => ({
    origin: source,
    destination,
    departure_time: new Date().toISOString(),
    exposure: { model: liveForecast ? "open_meteo" : "synthetic" },
    preferences: { time_weight: 1, distance_weight: 0, exposure_weight: liveForecast ? 1 : 0 },
    options: { time_budget_s: 45, alternatives: 2, include_geometry: true, include_segments: true, time_resolution_s: 600 },
  }), [source, destination, liveForecast]);

  async function planRoute() {
    setLoading(true); setError(""); setSessionId(null);
    try {
      const response = await fetch(`${API}/api/v1/optimize-route`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(request) });
      const result = await response.json();
      if (!response.ok) throw new Error(result?.detail?.message || `Routing failed (${response.status})`);
      setData(result); setSelectedRoute(0); setSimulationIndex(0);
    } catch (err) { setError(err instanceof Error ? err.message : "Unable to plan route"); }
    finally { setLoading(false); }
  }

  async function startNavigation() {
    if (!data) return;
    setError("");
    try {
      const response = await fetch(`${API}/api/v1/navigation/start`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ route: request, simulated: true }) });
      const result = await response.json();
      if (!response.ok) throw new Error(result?.detail?.message || "Unable to start navigation");
      setSessionId(result.session_id);
      setGpsState("idle");
    } catch (err) { setError(err instanceof Error ? err.message : "Unable to start navigation"); }
  }

  async function sendLocation(location: LocationState, forceReroute = false, navigationId = sessionId) {
    if (!navigationId) return;
    const response = await fetch(`${API}/api/v1/navigation/${navigationId}/location`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ lat: location.lat, lon: location.lon,
        timestamp: new Date(location.timestamp).toISOString(), force_reroute: forceReroute }),
    });
    if (!response.ok) throw new Error("Unable to update navigation location");
    const result = await response.json();
    if (result.remaining_route) setData(result.remaining_route);
  }

  async function startBrowserNavigation() {
    if (!data) return;
    if (!navigator.geolocation) { setGpsState("error"); setError("This browser does not provide Geolocation."); return; }
    setError(""); setGpsState("requesting");
    try {
      const response = await fetch(`${API}/api/v1/navigation/start`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ route: request, simulated: false }),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result?.detail?.message || "Unable to start GPS navigation");
      setSessionId(result.session_id);
      const navigationId = result.session_id as string;
      const id = navigator.geolocation.watchPosition(async position => {
        const location: LocationState = {
          lat: position.coords.latitude, lon: position.coords.longitude,
          accuracy: position.coords.accuracy, timestamp: position.timestamp,
        };
        setCurrentLocation(location); setGpsState("active");
        const previous = lastGpsSend.current;
        // The server applies its own 250 m / five-minute reroute hysteresis;
        // this client throttle avoids posting every browser sensor tick.
        const moved = previous ? Math.hypot((location.lat - previous.lat) * 111_000,
          (location.lon - previous.lon) * 111_000 * Math.cos(location.lat * Math.PI / 180)) : Infinity;
        if (!previous || moved >= 50 || location.timestamp - previous.timestamp >= 60_000) {
          lastGpsSend.current = location;
          try { await sendLocation(location, false, navigationId); } catch (err) { setError(err instanceof Error ? err.message : "GPS update failed"); }
        }
      }, error => {
        setGpsState(error.code === 1 ? "denied" : "error");
        setError(error.code === 1 ? "Location permission was denied." : `GPS error: ${error.message}`);
      }, { enableHighAccuracy: true, maximumAge: 30_000, timeout: 15_000 });
      watchId.current = id;
    } catch (err) { setGpsState("error"); setError(err instanceof Error ? err.message : "Unable to start GPS navigation"); }
  }

  function stopNavigation() {
    if (watchId.current !== null && navigator.geolocation) {
      navigator.geolocation.clearWatch(watchId.current); watchId.current = null;
    }
    if (sessionId) void fetch(`${API}/api/v1/navigation/${sessionId}`, { method: "DELETE" });
    setSessionId(null); setGpsState("idle"); setCurrentLocation(null); lastGpsSend.current = null;
  }

  async function advanceSimulation() {
    const route = data?.routes?.[selectedRoute];
    if (!sessionId || !route?.geometry?.length) return;
    const next = Math.min(simulationIndex + Math.max(1, Math.floor(route.geometry.length / 20)), route.geometry.length - 1);
    const [lat, lon] = route.geometry[next];
    setSimulationIndex(next);
    await sendLocation({ lat, lon, timestamp: Date.now() }, next % 5 === 0);
  }

  function choosePoint(point: Point) {
    (selecting === "source" ? setSource : setDestination)(point);
    setSelecting(selecting === "source" ? "destination" : "source");
  }

  const routes = data?.routes || [];
  const activeRoute = routes[selectedRoute];
  const segmentRows = segmentLines(activeRoute || {});
  const unknownCount = activeRoute?.fog_summary?.unknown_segments ?? 0;

  return <div className="app">
    <header className="topbar"><div className="brand"><div className="brand-icon">F</div><div><h1>FogRoute</h1><p>Live fog-aware navigation</p></div></div><div className="live-status"><span className="status-dot" /> {liveForecast ? "FORECAST MODE" : "SIMULATION MODE"}</div></header>
    <main className="dashboard">
      <section className="map-section">
        <div className="section-heading"><div><p className="eyebrow">USER-DEFINED ROUTING</p><h2>{source.lat.toFixed(3)}, {source.lon.toFixed(3)} → {destination.lat.toFixed(3)}, {destination.lon.toFixed(3)}</h2><p className="subheading">Click the map to set {selecting}; routes use the configured Northern India road network.</p></div><span className="data-tag">{data?.synthetic_exposure ? "EXPLICIT DEMO DATA" : "FORECAST DATA"}</span></div>
        <div className="map-wrapper"><MapContainer center={[29.65, 77]} zoom={7} scrollWheelZoom className="fog-map"><MapResizer /><MapClickSelector onClick={choosePoint} /><TileLayer attribution='&copy; OpenStreetMap contributors' url="https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png" />
          {source && <Polyline positions={[[source.lat, source.lon]]} pathOptions={{ color: "#55c99a", weight: 10 }} />}
          {currentLocation && <CircleMarker center={[currentLocation.lat, currentLocation.lon]} radius={8} pathOptions={{ color: "#2266dd", fillColor: "#4f8cff", fillOpacity: .95 }}><Popup><strong>Current location</strong><p>Accuracy: {currentLocation.accuracy == null ? "unknown" : `${Math.round(currentLocation.accuracy)} m`}</p></Popup></CircleMarker>}
          {routes.map((route, index) => <Polyline key={route.id} positions={route.geometry || []} pathOptions={{ color: index === selectedRoute ? "#3478f6" : "#8c969f", weight: index === selectedRoute ? 5 : 3, opacity: index === selectedRoute ? .95 : .45, dashArray: index === selectedRoute ? undefined : "8 8" }} />)}
          {segmentRows.map(({ segment, line }, index) => <Polyline key={`${index}-${segment.geometry_start}`} positions={line} pathOptions={{ color: severityColor(segment.severity), weight: 7, opacity: .9 }}><Popup><strong>{segment.road_class || "road"}</strong><p>Severity: {segment.severity || "UNKNOWN"}</p><p>Visibility: {segment.predicted_visibility_m == null ? "Unknown" : `${Math.round(segment.predicted_visibility_m)} m`}</p><p>Effective speed: {segment.effective_speed_kmh == null ? "Unknown" : `${segment.effective_speed_kmh.toFixed(1)} km/h`}</p><p>Source: {segment.data_source || "Unavailable"}</p></Popup></Polyline>)}
        </MapContainer><div className="map-legend"><span><i className="legend-dot low" /> Clear</span><span><i className="legend-dot medium" /> Moderate</span><span><i className="legend-dot high" /> High</span><span><i className="legend-dot severe" /> Severe</span><span><i className="legend-dot unknown" /> Unknown</span></div></div>
        {error && <div className="error-banner">{error}</div>}
      </section>
      <aside className="side-panel">
        <div className="panel-card"><p className="eyebrow">PLAN A ROUTE</p><h3>Source and destination</h3><label>Source latitude<input value={source.lat} type="number" step=".0001" onChange={e => setSource({ ...source, lat: Number(e.target.value) })} /></label><label>Source longitude<input value={source.lon} type="number" step=".0001" onChange={e => setSource({ ...source, lon: Number(e.target.value) })} /></label><label>Destination latitude<input value={destination.lat} type="number" step=".0001" onChange={e => setDestination({ ...destination, lat: Number(e.target.value) })} /></label><label>Destination longitude<input value={destination.lon} type="number" step=".0001" onChange={e => setDestination({ ...destination, lon: Number(e.target.value) })} /></label><label className="check-row"><input type="checkbox" checked={liveForecast} onChange={e => setLiveForecast(e.target.checked)} /> Use Open-Meteo forecast</label><button className="primary-button" onClick={planRoute} disabled={loading}>{loading ? "Planning…" : "Plan fog-aware route"}</button></div>
        {routes.length > 0 && <div className="panel-card"><p className="eyebrow">ALTERNATIVES</p><h3>Compare routes</h3>{routes.map((route, index) => <button key={route.id} className={`route-option ${selectedRoute === index ? "selected" : ""}`} onClick={() => setSelectedRoute(index)}><div className="route-option-top"><strong>{route.id}</strong><span>{route.fog_summary?.overall_severity || "UNKNOWN"}</span></div><div className="route-stats"><span>{((route.length_m || 0) / 1000).toFixed(1)} km</span><span>{formatDuration(route.drive_s)}</span></div></button>)}</div>}
        {activeRoute && <div className="panel-card"><p className="eyebrow">ROUTE CONDITIONS</p><h3>{activeRoute.fog_summary?.overall_severity || "UNKNOWN"} visibility profile</h3><div className="metric-row"><span>Arrival</span><strong>{activeRoute.arrival ? new Date(activeRoute.arrival).toLocaleString("en-IN", { hour: "2-digit", minute: "2-digit" }) : "—"}</strong></div><div className="metric-row"><span>Minimum visibility</span><strong>{activeRoute.fog_summary?.minimum_visibility_m == null ? "Unknown" : `${Math.round(activeRoute.fog_summary.minimum_visibility_m)} m`}</strong></div><div className="metric-row"><span>Unknown segments</span><strong>{unknownCount}</strong></div><div className="metric-row"><span>Segment samples</span><strong>{activeRoute.segments?.length || 0}</strong></div><button className="primary-button" onClick={startBrowserNavigation} disabled={!!sessionId}>Start browser GPS navigation</button><button className="secondary-button" onClick={startNavigation} disabled={!!sessionId}>Start simulated navigation</button>{sessionId && <><p className="simulation-note">{gpsState === "active" ? "BROWSER GPS ACTIVE" : "SIMULATED LOCATION ACTIVE"}</p>{gpsState === "active" ? <button className="secondary-button" onClick={stopNavigation}>Stop GPS navigation</button> : <button className="secondary-button" onClick={advanceSimulation}>Advance and refresh route</button>}</>}</div>}
        <div className="disclaimer">FogRoute warnings are advisory. Missing or stale weather is shown as UNKNOWN, never as clear. Forecast visibility is not a direct road observation.</div>
      </aside>
    </main>
  </div>;
}
