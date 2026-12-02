FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# System deps for common geospatial libs (uncomment as needed once real
# dependencies like rasterio/gdal are added to pyproject.toml):
# RUN apt-get update && apt-get install -y --no-install-recommends \
#     gdal-bin libgdal-dev && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install ".[api]"

COPY tests ./tests

# Default: the CLI. To run the API instead:
#   docker run -p 8000:8000 -e HOST=0.0.0.0 -e BASEMAP_ALLOW_MOCK=1 \
#     --entrypoint basemap-api basemap-pipeline
EXPOSE 8000
ENTRYPOINT ["generate-basemap"]
CMD ["--help"]
