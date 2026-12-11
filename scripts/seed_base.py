"""Idempotently seed stable platform configuration after a database rebuild."""

import argparse
import asyncio
import json
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import session_factory
from app.models import Device, DeviceRoute, Menu, Permission, Role, WorkLine, WorkLinePosition
from scripts.seed_data import (
    INITIAL_MENUS,
    INITIAL_PERMISSIONS,
    INTEGRATION_DEVICE_ROUTES,
    INTEGRATION_DEVICES,
    INTEGRATION_SITE_CONFIG,
    INTEGRATION_WORKLINE_POSITIONS,
    INTEGRATION_WORKLINES,
)


async def _seed_integration_configuration(session: AsyncSession) -> None:
    for values in INTEGRATION_DEVICE_ROUTES:
        if await session.get(DeviceRoute, values["id"]) is None:
            session.add(DeviceRoute(**values))
    for values in INTEGRATION_WORKLINES:
        if await session.get(WorkLine, values["id"]) is None:
            session.add(WorkLine(**values))
    for values in INTEGRATION_WORKLINE_POSITIONS:
        if await session.get(WorkLinePosition, values["id"]) is None:
            session.add(WorkLinePosition(**values))
    for values in INTEGRATION_DEVICES:
        if await session.get(Device, values["id"]) is None:
            session.add(Device(**values))
    await session.flush()
    if session.bind.dialect.name == "postgresql":
        for table in ("work_lines", "workline_positions", "devices"):
            await session.execute(
                text(
                    "SELECT setval(pg_get_serial_sequence(:table_name, 'id'), "
                    "GREATEST(COALESCE((SELECT MAX(id) FROM enterprise_backend."
                    + table
                    + "), 1), 1), true)"
                ),
                {"table_name": f"enterprise_backend.{table}"},
            )


async def seed_base(session: AsyncSession) -> None:
    permissions = {item.code: item for item in await session.scalars(select(Permission))}
    for code, name in INITIAL_PERMISSIONS.items():
        permission = permissions.get(code)
        if permission is None:
            permission = Permission(code=code, name=name)
            session.add(permission)
            permissions[code] = permission

    role = await session.scalar(
        select(Role).where(Role.name == "admin").options(selectinload(Role.permissions))
    )
    if role is None:
        role = Role(name="admin")
        session.add(role)
    role.permissions = list(permissions.values())

    menus = {menu.name: menu for menu in await session.scalars(select(Menu))}
    for item in INITIAL_MENUS:
        if item["name"] in menus:
            continue
        parent = menus.get(item.get("parent"))
        fields = {key: value for key, value in item.items() if key not in {"parent", "permission"}}
        menu = Menu(
            **fields,
            parent_id=parent.id if parent else None,
            permission_code=item.get("permission"),
        )
        session.add(menu)
        await session.flush()
        menus[menu.name] = menu

    await _seed_integration_configuration(session)


def _write_site_config(path: str) -> None:
    lines = [
        "# Generated from the integration seed snapshot. No credentials are included.",
    ]
    for name, value in INTEGRATION_SITE_CONFIG.items():
        lines.append(
            f"{name.upper()}={json.dumps(value, ensure_ascii=False, separators=(',', ':'))}"
        )
    Path(path).write_text("\n".join(lines) + "\n")


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--write-site-env")
    args = parser.parse_args()
    async with session_factory() as session:
        await seed_base(session)
        await session.commit()
    if args.write_site_env:
        _write_site_config(args.write_site_env)


if __name__ == "__main__":
    asyncio.run(main())
