import asyncio as _asyncio
import logging as _logging
import random as _random
import re as _re
from typing import Literal, Union

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

# Mock settings, changed with POST /__mock/config, for example
#   {"delay_ms": 200, "error_rate": 0.1, "error_status": 503, "seed": 1}
# One request can ask for an error or a delay with the headers
#   X-Mock-Status: 503, Prefer: code=404, X-Mock-Delay: 300 (ms).
# Responses are checked against their schema: a mismatch adds the header
# X-Mock-Schema-Violation and a warning in the log.
_MOCK_CONFIG = {"delay_ms": 0.0, "error_rate": 0.0, "error_status": 500, "seed": None,
                "check_responses": True}
_RESPONSE_CHECKS: dict = {}     # handler name -> TypeAdapter (filled at the end of this block)
_mock_log = _logging.getLogger("mock_service")
_mock_rng = _random.Random()
_MOCK_SERVICE_PATHS = ("/__mock/", "/docs", "/redoc", "/openapi.json")


def _payload(body: Any) -> dict:
    """The request body as a plain dict (from a model, a dict or nothing)."""
    if body is None:
        return {}
    if isinstance(body, BaseModel):
        return body.model_dump(by_alias=True, exclude_unset=True)
    return body


def _error_status(value) -> int | None:
    try:
        code = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return code if 400 <= code <= 599 else None


def _simulated_error(request: Request) -> int | None:
    status = _error_status(request.headers.get("x-mock-status"))
    if status is None:
        m = _re.search(r"code=(\d{3})", request.headers.get("prefer", ""))
        status = _error_status(m.group(1)) if m else None
    if status is None and _mock_rng.random() < float(_MOCK_CONFIG["error_rate"]):
        status = int(_MOCK_CONFIG["error_status"])
    return status


async def _checked(request: Request, response):
    """Checks a success response against its schema (the response itself is not changed)."""
    check = _RESPONSE_CHECKS.get(getattr(request.scope.get("endpoint"), "__name__", ""))
    if check is None or not _MOCK_CONFIG["check_responses"] or not 200 <= response.status_code < 300:
        return response
    body = b"".join([chunk async for chunk in response.body_iterator])
    headers = dict(response.headers)
    try:
        check.validate_json(body)
    except ValidationError as exc:
        err = exc.errors()[0]
        problem = f"{'.'.join(str(x) for x in err['loc']) or '<body>'}: {err['msg']}"
        headers["x-mock-schema-violation"] = problem.encode("ascii", "backslashreplace").decode()[:300]
        _mock_log.warning("%s %s: response does not match the schema: %s",
                          request.method, request.url.path, problem)
    return Response(content=body, status_code=response.status_code, headers=headers)


@app.middleware("http")
async def _mock_control(request: Request, call_next):
    if request.url.path.startswith(_MOCK_SERVICE_PATHS):
        return await call_next(request)
    try:
        delay = float(request.headers.get("x-mock-delay", _MOCK_CONFIG["delay_ms"]))
    except ValueError:
        delay = float(_MOCK_CONFIG["delay_ms"])
    if delay > 0:
        await _asyncio.sleep(min(delay, 60_000) / 1000)
    status = _simulated_error(request)
    if status is not None:
        return JSONResponse({"detail": "Simulated error", "status": status}, status_code=status)
    return await _checked(request, await call_next(request))


@app.get("/__mock/config", include_in_schema=False)
async def _mock_get_config() -> dict:
    return dict(_MOCK_CONFIG)


@app.post("/__mock/config", include_in_schema=False)
async def _mock_set_config(config: dict[str, Any]) -> dict:
    for key, value in config.items():
        if key not in _MOCK_CONFIG:
            raise HTTPException(status_code=422, detail=f"unknown setting '{key}'")
        if key == "error_status" and _error_status(value) is None:
            raise HTTPException(status_code=422, detail="error_status must be 400..599")
        if key == "error_rate" and not 0 <= float(value) <= 1:
            raise HTTPException(status_code=422, detail="error_rate must be 0..1")
        _MOCK_CONFIG[key] = value
    if "seed" in config:
        _mock_rng.seed(config["seed"])
    return dict(_MOCK_CONFIG)
