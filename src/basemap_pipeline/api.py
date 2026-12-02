"""HTTP API: a bounding box in, a validated geometry document out.

    uvicorn basemap_pipeline.api:app          # or: basemap-api
    BASEMAP_ALLOW_MOCK=1 basemap-api          # let clients ask for hand-made vectors

Endpoints (full reference in docs/api.md):
    POST /v1/geometry   {bbox, epsg?, snap_tolerance_ft?, mock?} -> geometry document
    GET  /v1/schema     the JSON Schema every document is validated against
    GET  /v1/health     liveness plus what this deployment can do

Every error uses one envelope: {"error": {"code", "message", "details"}}.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

import basemap_pipeline
from basemap_pipeline.core import (
    DEFAULT_EPSG,
    PIPELINE_INTEGRATED,
    BBox,
    DocumentValidationError,
    InvalidCRSError,
    check_epsg,
    generate_basemap,
)
from basemap_pipeline.validate import load_schema

log = logging.getLogger("basemap_pipeline.api")

DEFAULT_MAX_BBOX_DEG = 0.05  # about 5.5 km north-south; a guess, set BASEMAP_MAX_BBOX_DEG


def max_bbox_degrees() -> float:
    return float(os.environ.get("BASEMAP_MAX_BBOX_DEG", DEFAULT_MAX_BBOX_DEG))


def mock_allowed() -> bool:
    return os.environ.get("BASEMAP_ALLOW_MOCK", "").lower() in {"1", "true", "yes"}


class ApiError(Exception):
    """An error we chose to return, with a stable machine-readable code."""

    def __init__(self, status: int, code: str, message: str, details: Any = None) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details


class BBoxIn(BaseModel):
    """Bounding box in WGS84 decimal degrees."""

    model_config = ConfigDict(extra="forbid")

    min_lon: float = Field(ge=-180, le=180, allow_inf_nan=False)
    min_lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    max_lon: float = Field(ge=-180, le=180, allow_inf_nan=False)
    max_lat: float = Field(ge=-90, le=90, allow_inf_nan=False)


class GeometryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bbox: BBoxIn
    epsg: int = Field(
        default=DEFAULT_EPSG,
        ge=1,
        description="Local projected CRS for the output; must be in U.S. survey feet.",
    )
    snap_tolerance_ft: float | None = Field(
        default=None, gt=0, allow_inf_nan=False, description="Prior snapping tolerance in feet."
    )
    mock: bool = Field(
        default=False,
        description="Use hand-made vectors and priors (development only; the server must allow it).",
    )


class ErrorBody(BaseModel):
    code: str
    message: str
    details: Any = None


class ErrorResponse(BaseModel):
    error: ErrorBody


_ERRORS: dict[int | str, dict[str, Any]] = {
    code: {"model": ErrorResponse, "description": text}
    for code, text in {
        403: "mock_disabled: mock output requested but this server does not allow it",
        422: "invalid_request, invalid_bbox, bbox_too_large or invalid_crs",
        500: "output_validation_failed or internal_error",
        501: "pipeline_not_available: the real pipeline is not wired in yet",
    }.items()
}


def _error(status: int, code: str, message: str, details: Any = None) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"code": code, "message": message, "details": details}},
    )


def create_app() -> FastAPI:
    app = FastAPI(
        title="Basemap geometry API",
        version=basemap_pipeline.__version__,
        description="Send a bounding box, get back a geometry document of classified, "
        "confidence-scored road features in a local projected CRS (US survey feet).",
    )

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return _error(exc.status, exc.code, exc.message, exc.details)

    @app.exception_handler(RequestValidationError)
    async def _bad_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        details = [
            {"field": ".".join(str(p) for p in e["loc"][1:]) or "<body>", "message": e["msg"]}
            for e in exc.errors()
        ]
        return _error(422, "invalid_request", "Request body is not valid.", details)

    @app.exception_handler(Exception)
    async def _unexpected(_: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled error", exc_info=exc)
        return _error(500, "internal_error", "Unexpected server error.")

    @app.get("/v1/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": basemap_pipeline.__version__,
            "pipeline_integrated": PIPELINE_INTEGRATED,
            "mock_allowed": mock_allowed(),
            "max_bbox_degrees": max_bbox_degrees(),
        }

    @app.get("/v1/schema")
    def schema() -> dict[str, Any]:
        return load_schema()

    @app.post("/v1/geometry", responses=_ERRORS)
    def create_geometry(req: GeometryRequest) -> JSONResponse:
        """Generate a geometry document for a bounding box (the body of the 200 response)."""
        bbox = BBox(**req.bbox.model_dump())
        try:
            bbox.validate()
        except ValueError as exc:
            raise ApiError(422, "invalid_bbox", str(exc)) from exc

        limit = max_bbox_degrees()
        width, height = bbox.max_lon - bbox.min_lon, bbox.max_lat - bbox.min_lat
        if width > limit or height > limit:
            raise ApiError(
                422,
                "bbox_too_large",
                f"Bounding box must be at most {limit} degrees on each side.",
                {"width_degrees": round(width, 6), "height_degrees": round(height, 6),
                 "max_degrees": limit},
            )

        try:
            check_epsg(req.epsg)
        except InvalidCRSError as exc:
            raise ApiError(422, "invalid_crs", str(exc)) from exc

        if req.mock and not mock_allowed():
            raise ApiError(
                403, "mock_disabled", "This server does not allow mock output (set BASEMAP_ALLOW_MOCK=1)."
            )

        try:
            result = generate_basemap(
                bbox,
                use_mock=req.mock,
                epsg=req.epsg,
                snap_tolerance_ft=req.snap_tolerance_ft,
            )
        except NotImplementedError as exc:
            raise ApiError(
                501,
                "pipeline_not_available",
                "The imagery -> model -> vectorizer pipeline is not wired in yet.",
            ) from exc
        except DocumentValidationError as exc:
            log.error("emitted document failed validation: %s", exc)
            raise ApiError(
                500, "output_validation_failed", "Generated geometry failed validation; not returned."
            ) from exc

        document = result.document or {}
        return JSONResponse(document, headers={"X-Run-Id": str(document.get("run_id", ""))})

    return app


app = create_app()


def serve() -> None:
    """Console entry point: HOST (default 127.0.0.1) and PORT (default 8000) from the environment."""
    import uvicorn

    uvicorn.run(
        "basemap_pipeline.api:app",
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8000")),
    )
