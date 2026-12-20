# FogRoute backend (FastAPI). Build context: backend/
#   docker build -t fogroute-backend backend/
#
# Large data is NOT baked into the image. It is provided at runtime under /data:
#   /data/stores/india-northern.v2.sqlite         road store (required for routing)
#   /data/observations/METAR_2025_2026.csv        METAR observations (station model)
#   /data/observations/north_india_stations.csv   station roster (station model)
# Locally: bind-mount a directory. On AWS: set FOGROUTE_DATA_BUCKET and
# fetch_data.py downloads them from S3 at container start.
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Dependencies first so this layer is cached when only code changes.
# requirements-station.txt includes requirements.txt plus pandas/xgboost/h5py.
COPY requirements.txt requirements-station.txt requirements-aws.txt ./
RUN pip install -r requirements-station.txt -r requirements-aws.txt

COPY . .

# Non-root user; /cache is writable scratch for weather.sqlite, /data is read-only data.
RUN useradd --create-home --uid 1000 fogroute \
    && mkdir -p /cache /data \
    && chown fogroute:fogroute /cache /data \
    && chmod +x docker-entrypoint.sh
USER fogroute

# Non-sensitive defaults. Override at run time (ECS task definition / docker run -e).
ENV FOGROUTE_DATA_DIR=/data \
    FOGROUTE_CACHE_DIR=/cache \
    FOGROUTE_METAR_CSV=/data/observations/METAR_2025_2026.csv \
    FOGROUTE_STATION_ROSTER_CSV=/data/observations/north_india_stations.csv \
    FOGROUTE_DEFAULT_EXPOSURE_MODEL=station_model \
    FOGROUTE_ALLOW_SYNTHETIC_EXPOSURE=0

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/', timeout=4)" || exit 1

# Optional: with FOGROUTE_DATA_BUCKET set, data is downloaded from S3 first.
ENTRYPOINT ["./docker-entrypoint.sh"]

# One worker: the Open-Meteo call budget and forecast cache live in one SQLite file.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
