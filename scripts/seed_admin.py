"""写入初始权限、确保 admin 角色拥有表里全部权限,并创建/授权一个管理员用户。可重复执行。

用法: uv run python -m scripts.seed_admin <username> <email>
密码取自环境变量 ADMIN_PASSWORD,未设置则交互式 getpass 输入(不进 shell 历史)。
"""

import asyncio
import getpass
import os
import sys

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core import hash_password
from app.core.database import session_factory
from app.models import Role, User
from app.schemas.user import UserCreate
from scripts.seed_base import seed_base
from scripts.seed_data import INITIAL_MENUS, INITIAL_PERMISSIONS  # noqa: F401


# 仅是初始数据;之后新权限走 POST /permissions,不必改这里
async def seed_admin(session: AsyncSession, username: str, email: str, password: str) -> None:
    UserCreate(username=username, email=email, password=password)
    await seed_base(session)
    role = await session.scalar(
        select(Role).where(Role.name == "admin").options(selectinload(Role.permissions))
    )

    user = await session.scalar(
        select(User).where(User.username == username).options(selectinload(User.roles))
    )
    if user is None:
        user = User(
            username=username,
            email=email,
            hashed_password=await asyncio.to_thread(hash_password, password),
        )
        session.add(user)
    user.allow_multi_login = True
    if role not in user.roles:
        user.roles.append(role)
    await session.commit()


async def main(username: str, email: str, password: str) -> None:
    async with session_factory() as session:
        await seed_admin(session, username, email, password)


if __name__ == "__main__":
    password = os.environ.get("ADMIN_PASSWORD") or getpass.getpass("Admin password: ")
    try:
        asyncio.run(main(sys.argv[1], sys.argv[2], password))
    except ValidationError as exc:
        reasons = "; ".join(
            f"{'.'.join(map(str, error['loc']))}: {error['msg']}"
            for error in exc.errors(include_input=False)
        )
        sys.exit(f"管理员参数无效: {reasons}")
