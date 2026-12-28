"""Loopback-only opening ECS peer. Run with uv run python -m scripts.opening_ecs_mock."""

import argparse
from datetime import UTC, datetime
from ipaddress import ip_address
from typing import Literal

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.businesses._shared.exception_notify import ExceptionNotify, ExceptionNotifyResult
from app.businesses.opening_machine.ecs_command import (
    CartonLoadRequest,
    MoveBackward,
    OpenCarton,
    PickAndPut,
    TaskCompleted,
)
from app.businesses.opening_machine.ecs_event.carton_arrived import (
    CartonArrivedData,
    TransitArrival,
)
from app.businesses.opening_machine.ecs_event.scan_completed import ScanCompletedData
from app.core.clock import unix_ms
from app.integrations.ecs_command.contracts import CommandEnvelope, ErrorDetail
from app.integrations.ecs_command.declaration import command_declaration
from app.services.opening_mock import DEVICES


class Outcome(BaseModel):
    model_config = ConfigDict(extra="forbid")
    result: Literal["SUCCESS", "FAILED"]
    error_detail: ErrorDetail | None = None
    data: dict = Field(default_factory=dict)
    clearance: ExceptionNotifyResult | None = None


class Arrival(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device_code: str
    data: CartonArrivedData | TransitArrival | ScanCompletedData


def create_app(wes_port: int = 8000):
    if not 1 <= wes_port <= 65535:
        raise ValueError("Invalid WES port")
    app = FastAPI(title="Opening ECS MOCK")
    wes = f"http://127.0.0.1:{wes_port}"
    commands = {}
    callbacks = {}
    available = True
    contracts = {
        command_declaration(model).bindings[0].task_type: model
        for model in (
            PickAndPut,
            OpenCarton,
            CartonLoadRequest,
            MoveBackward,
            TaskCompleted,
            ExceptionNotify,
        )
    }

    @app.middleware("http")
    async def loopback(request: Request, call_next):
        try:
            local = request.client and ip_address(request.client.host).is_loopback
        except ValueError:
            local = False
        if not local:
            return Response(status_code=403)
        return await call_next(request)

    @app.put("/mock/available")
    async def set_available(value: bool):
        nonlocal available
        available = value
        return {"available": value}

    @app.post("/api/v1/device/command")
    async def accept(body: CommandEnvelope):
        if not available:
            return JSONResponse({"code": 503, "message": "TEMPORARILY_UNAVAILABLE"}, 503)
        model = contracts.get(body.task_type)
        if model is None:
            return JSONResponse({"code": 404, "message": "DEVICE_NOT_FOUND"}, 404)
        declaration = command_declaration(model)
        if body.device_code not in DEVICES.values() or not (
            declaration.any_device_role
            or any(DEVICES.get(b.device_role) == body.device_code for b in declaration.bindings)
        ):
            return JSONResponse({"code": 404, "message": "DEVICE_NOT_FOUND"}, 404)
        annex = declaration.annex
        if not annex.timeout_min_ms <= body.timeout <= annex.timeout_max_ms:
            return JSONResponse({"code": 422, "message": "ANNEX_VALIDATION_FAILED"}, 422)
        try:
            model.model_validate(body.params)
        except ValidationError:
            return JSONResponse({"code": 422, "message": "ANNEX_VALIDATION_FAILED"}, 422)
        original = commands.setdefault(body.command_code, body)
        if original != body:
            return JSONResponse({"code": 409, "message": "IDEMPOTENCY_CONFLICT"}, 409)
        return {"code": 200, "message": "ACK"}

    @app.get("/mock/commands")
    async def received():
        return list(commands.values())

    def command(code):
        if code not in commands:
            raise HTTPException(404, "Unknown command")
        return commands[code]

    async def post(path, body):
        try:
            async with httpx.AsyncClient(base_url=wes, trust_env=False) as client:
                response = await client.post("/api/v1/callback/" + path, json=body)
        except httpx.HTTPError:
            raise HTTPException(503, "WES callback unavailable") from None
        return Response(
            response.content, status_code=response.status_code, media_type="application/json"
        )

    @app.post("/mock/commands/{code}/result")
    async def result(code: str, body: Outcome):
        original = command(code)
        if (body.result == "FAILED") != (body.error_detail is not None):
            raise HTTPException(422, "Only FAILED requires error_detail")
        if (original.task_type == "EXCEPTION_NOTIFY" and body.result == "SUCCESS") != (
            body.clearance is not None
        ):
            raise HTTPException(422, "Only successful EXCEPTION_NOTIFY requires clearance")
        wire = dict(
            command_code=code,
            device_code=original.device_code,
            **body.model_dump(exclude_none=True, exclude={"clearance", "data"}),
            data=body.clearance.model_dump() if body.clearance else body.data,
        )
        # Identical retries retain their original finish time, including after a lost ACK.
        key = (code, "result", body.model_dump_json())
        wire = callbacks.setdefault(key, dict(**wire, finish_time=unix_ms(datetime.now(UTC))))
        return await post("result", wire)

    @app.post("/mock/commands/{code}/event")
    async def event(code: str, body: Arrival):
        original = command(code)
        if body.data.source_command_code != code and (
            original.task_type == "PICK_AND_PUT"
            or command(body.data.source_command_code).task_type != "PICK_AND_PUT"
        ):
            raise HTTPException(409, "Mismatched event source")
        kind = "SCAN_COMPLETED" if isinstance(body.data, ScanCompletedData) else "CARTON_ARRIVED"
        if (original.task_type == "PICK_AND_PUT") != (
            kind == "SCAN_COMPLETED"
        ) or original.task_type in {"TASK_COMPLETED", "EXCEPTION_NOTIFY"}:
            raise HTTPException(422, "Unexpected event type")
        key = (code, "event", body.model_dump_json())
        wire = callbacks.setdefault(
            key,
            dict(
                event_type=kind,
                timestamp=unix_ms(datetime.now(UTC)),
                **body.model_dump(exclude_none=True),
            ),
        )
        return await post("event", wire)

    return app


async def setup(port):
    from app.core import get_settings
    from app.core.database import engine, session_factory
    from app.services.opening_mock import prepare_line

    if get_settings().ENVIRONMENT != "local":
        raise RuntimeError("Only local databases may be provisioned")
    try:
        async with session_factory.begin() as session:
            await prepare_line(session, port)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    import asyncio

    import uvicorn

    parser = argparse.ArgumentParser()
    parser.add_argument("--wes-port", type=int, default=8000)
    parser.add_argument("--port", type=int, default=18081)
    parser.add_argument("--prepare-line", action="store_true")
    args = parser.parse_args()
    if args.prepare_line:
        asyncio.run(setup(args.port))
    uvicorn.run(create_app(args.wes_port), host="127.0.0.1", port=args.port, proxy_headers=False)
