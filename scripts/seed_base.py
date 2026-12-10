"""Idempotently seed stable platform configuration after a database rebuild."""

import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import session_factory
from app.models import Menu, Permission, Role
from scripts.seed_data import INITIAL_MENUS, INITIAL_PERMISSIONS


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


async def main() -> None:
    async with session_factory() as session:
        await seed_base(session)
        await session.commit()


if __name__ == "__main__":
    asyncio.run(main())
