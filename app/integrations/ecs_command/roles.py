"""Static role contracts with injected runtime bindings and current-route authorization."""

import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict, fields

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identifiers import validate_uuid7
from app.core.strict_json import canonical_digest
from app.integrations.ecs_callback.binding import BindingResolver, DeviceBinding
from app.integrations.ecs_command.contracts import (
    PROTOCOL_RETRY_WINDOW,
    CommandBinding,
    DeviceAnnex,
    merge_annexes,
)
from app.integrations.ecs_command.routing import (
    RouteAuthorization,
    RouteSnapshot,
    normalize_origin,
)


def _bound_device_version(binding):
    """Identity of a device on its workline, without consulting its role."""
    return "2:" + canonical_digest(
        {
            "device_id": binding.device_id,
            "device_version": binding.device_version,
            "work_line_id": binding.work_line_id,
            "work_line_version": binding.work_line_version,
        }
    )


def _validate_route_id(route_id):
    if not isinstance(route_id, str) or not route_id.startswith("device.route."):
        raise ValueError("ECS role route_id must be device.route.<UUIDv7>")
    validate_uuid7(route_id.removeprefix("device.route."))


class RoleRoutes:
    def __init__(
        self,
        bindings=(),
        *,
        annexes=None,
        resolve_binding: BindingResolver,
        resolve_route: Callable[[AsyncSession, DeviceBinding], Awaitable[tuple[str, str]]],
    ):
        self._resolve_binding = resolve_binding
        self._resolve_route = resolve_route
        self.annexes = dict(annexes or {})
        self.bindings = {}
        for entry in bindings:
            if not isinstance(entry, CommandBinding):
                raise TypeError("Declare CommandBinding entries by device_role and task_type")
            key = (entry.device_role, entry.task_type)
            if key in self.bindings:
                raise ValueError(
                    f"duplicate command binding {key}: "
                    f"{self.bindings[key].registration_source.location} and "
                    f"{entry.registration_source.location}; 修复: 每个角色/任务只声明一次"
                )
            if not isinstance(
                (annexes or {}).get((entry.annex_id, entry.annex_version)), DeviceAnnex
            ):
                raise ValueError(f"{entry.registration_source.location}: confirmed annex required")
            self.bindings[key] = entry

    async def _snapshot(self, session, binding, entry: CommandBinding) -> RouteSnapshot:
        origin, route_id = await self._resolve_route(session, binding)
        _validate_route_id(route_id)
        version = (
            binding.revision if entry.device_role is not None else _bound_device_version(binding)
        )
        return RouteSnapshot(
            binding.device_code,
            origin,
            route_id,
            version,
            entry.annex_id,
            entry.annex_version,
            (entry.task_type,),
            PROTOCOL_RETRY_WINDOW,
        )

    async def resolve_declared(self, session, device_code, declaration) -> RouteSnapshot:
        binding = await self._resolve_binding(session, device_code)
        if binding is None:
            raise ValueError("Current device role is not configured")
        if declaration.any_device_role:
            expected = next(
                (entry for entry in declaration.bindings if entry.device_role is None), None
            )
            entry = None if expected is None else self.bindings.get((None, expected.task_type))
        else:
            expected = next(
                (
                    entry
                    for entry in declaration.bindings
                    if entry.device_role == binding.device_role
                ),
                None,
            )
            entry = (
                None
                if expected is None
                else self.bindings.get((binding.device_role, expected.task_type))
            )
        if binding.device_code != device_code or expected is None:
            raise ValueError("Declared command does not match current device role")
        if entry is None or (entry.annex_id, entry.annex_version) != (
            expected.annex_id,
            expected.annex_version,
        ):
            raise ValueError("Declared command annex is not active for device role")
        key = (entry.annex_id, entry.annex_version)
        models = self.annexes[key]
        merge_annexes({key: models}, {key: declaration.annex}, source="declared role route")
        return await self._snapshot(session, binding, entry)

    async def authorize_frozen(self, session, frozen):
        try:
            if not isinstance(frozen, dict) or set(frozen) != {
                f.name for f in fields(RouteSnapshot)
            }:
                return RouteAuthorization.UNKNOWN
            key = frozen["route_id"]
            _validate_route_id(key)
            version = frozen["version"]
            commands = frozen["commands"]
            if (
                not isinstance(version, str)
                or not re.fullmatch(r"2:[0-9a-f]{64}", version)
                or not isinstance(commands, (tuple, list))
                or len(commands) != 1
                or not isinstance(commands[0], str)
                or not re.fullmatch(r"[A-Z][A-Z0-9_]*", commands[0])
                or any(
                    not isinstance(frozen[name], str) or not frozen[name]
                    for name in ("device_code", "origin", "annex_id", "annex_version")
                )
                or type(frozen["retry_window"]) not in (int, float)
                or frozen["retry_window"] != PROTOCOL_RETRY_WINDOW.total_seconds()
            ):
                return RouteAuthorization.UNKNOWN
            if normalize_origin(frozen["origin"]) != frozen["origin"]:
                return RouteAuthorization.UNKNOWN
        except (KeyError, TypeError, ValueError, AttributeError, httpx.InvalidURL):
            return RouteAuthorization.UNKNOWN
        binding = await self._resolve_binding(session, frozen["device_code"])
        if binding is None:
            return RouteAuthorization.REVOKED
        if binding.device_code != frozen["device_code"]:
            return RouteAuthorization.UNKNOWN
        universal = self.bindings.get((None, commands[0]))
        if (
            universal is not None
            and frozen["annex_id"] == universal.annex_id
            and frozen["annex_version"] == universal.annex_version
        ):
            entry = universal
        else:
            entry = self.bindings.get((binding.device_role, commands[0]))
        if entry is None:
            return RouteAuthorization.REVOKED
        expected = asdict(await self._snapshot(session, binding, entry))
        expected["retry_window"] = PROTOCOL_RETRY_WINDOW.total_seconds()
        if {**frozen, "commands": tuple(commands)} != expected:
            return RouteAuthorization.REVOKED
        return RouteAuthorization.ALLOW
