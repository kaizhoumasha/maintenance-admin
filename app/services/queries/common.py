"""Shared read-only query primitives for monitoring endpoints."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Request
from sqlalchemy import Select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError, ErrorCode
from app.database import SCHEMA

CURSOR_VERSION = 1
CURSOR_MAX_BYTES = 2048
CURSOR_DOMAIN = b"maintenance-admin:monitoring-cursor:v1"
MAX_WINDOW = timedelta(days=90)


def utc_now() -> datetime:
    return datetime.now(UTC)


def as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def normalize_window(
    from_at: datetime | None, until_at: datetime | None, *, observed_at: datetime | None = None
) -> tuple[datetime, datetime, datetime]:
    if (from_at is None) != (until_at is None):
        raise AppError(ErrorCode.INVALID_REQUEST, "from_at 和 until_at 必须同时提供")
    observed = as_utc(observed_at) or utc_now()
    if until_at is None:
        until = observed
        since = until - MAX_WINDOW
    else:
        since, until = as_utc(from_at), as_utc(until_at)
        if since is None or until is None or not timedelta(0) < until - since <= MAX_WINDOW:
            raise AppError(
                ErrorCode.INVALID_REQUEST, "时间范围必须在 90 天内且 from_at 小于 until_at"
            )
    return since, until, observed


def _json_default(value: Any) -> str:
    if isinstance(value, datetime):
        return as_utc(value).isoformat()
    return str(value)


def filter_fingerprint(filters: dict[str, Any]) -> str:
    raw = json.dumps(filters, sort_keys=True, separators=(",", ":"), default=_json_default)
    return hashlib.sha256(raw.encode()).hexdigest()


class CursorCodec:
    """Signed, query-bound cursor. It is deliberately separate from auth tokens."""

    @staticmethod
    def _key() -> bytes:
        return get_settings().JWT_SECRET_KEY.encode()

    @classmethod
    def encode(
        cls,
        *,
        query_kind: str,
        filters: dict[str, Any],
        since: datetime,
        until: datetime,
        observed_upper_bound: datetime,
        sort_version: str,
        sort_at: datetime,
        stable_id: str,
        time_basis: str,
    ) -> str:
        payload = {
            "v": CURSOR_VERSION,
            "query_kind": query_kind,
            "filter": filter_fingerprint(filters),
            "from_at": as_utc(since).isoformat(),
            "until_at": as_utc(until).isoformat(),
            "observed_upper_bound": as_utc(observed_upper_bound).isoformat(),
            "sort_version": sort_version,
            "sort_at": as_utc(sort_at).isoformat(),
            "stable_id": stable_id,
            "time_basis": time_basis,
        }
        body = (
            base64.urlsafe_b64encode(
                json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
            )
            .decode()
            .rstrip("=")
        )
        signature = hmac.new(
            cls._key(), CURSOR_DOMAIN + b"\0" + body.encode(), hashlib.sha256
        ).digest()
        cursor = f"{body}.{base64.urlsafe_b64encode(signature).decode().rstrip('=')}"
        if len(cursor.encode("ascii")) > CURSOR_MAX_BYTES:
            raise AppError(ErrorCode.DATABASE_UNAVAILABLE, "cursor 编码超出限制")
        return cursor

    @classmethod
    def _decode_payload(cls, cursor: str) -> dict[str, Any]:
        try:
            if len(cursor.encode("ascii")) > CURSOR_MAX_BYTES or cursor.count(".") != 1:
                raise ValueError
            body, encoded_signature = cursor.split(".")
            expected = hmac.new(
                cls._key(), CURSOR_DOMAIN + b"\0" + body.encode(), hashlib.sha256
            ).digest()
            supplied = base64.urlsafe_b64decode(
                encoded_signature + "=" * (-len(encoded_signature) % 4)
            )
            if not hmac.compare_digest(expected, supplied):
                raise ValueError
            payload = json.loads(
                base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode()
            )
            if payload.get("v") != CURSOR_VERSION:
                raise ValueError
            payload["sort_at"] = datetime.fromisoformat(payload["sort_at"])
            payload["observed_upper_bound"] = datetime.fromisoformat(
                payload["observed_upper_bound"]
            )
            payload["from_at"] = datetime.fromisoformat(payload["from_at"])
            payload["until_at"] = datetime.fromisoformat(payload["until_at"])
            return payload
        except (UnicodeError, ValueError, TypeError, json.JSONDecodeError, KeyError):
            raise AppError(ErrorCode.INVALID_REQUEST, "cursor 无效或与查询条件不匹配") from None

    @classmethod
    def decode(
        cls,
        cursor: str,
        *,
        query_kind: str,
        filters: dict[str, Any],
        since: datetime,
        until: datetime,
        sort_version: str,
    ) -> dict[str, Any]:
        payload = cls._decode_payload(cursor)
        if (
            payload.get("query_kind") != query_kind
            or payload.get("filter") != filter_fingerprint(filters)
            or as_utc(payload["from_at"]).isoformat() != as_utc(since).isoformat()
            or as_utc(payload["until_at"]).isoformat() != as_utc(until).isoformat()
            or payload.get("sort_version") != sort_version
        ):
            raise AppError(ErrorCode.INVALID_REQUEST, "cursor 无效或与查询条件不匹配")
        return payload


class Completeness:
    def __init__(self, state: str = "COMPLETE", limitations: list[str] | None = None):
        self.state = state
        self.limitations = limitations or []

    def add(self, limitation: str, state: str = "PARTIAL") -> None:
        if limitation not in self.limitations:
            self.limitations.append(limitation)
        order = {"COMPLETE": 0, "PARTIAL": 1, "UNKNOWN": 2, "NOT_RECORDED": 3, "CONFLICT": 4}
        if order.get(state, 1) > order.get(self.state, 0):
            self.state = state

    def as_dict(self) -> dict[str, Any]:
        return {"state": self.state, "limitations": self.limitations}


async def paginate_select(
    session: AsyncSession,
    statement: Select,
    *,
    query_kind: str,
    filters: dict[str, Any],
    sort_at,
    stable_id,
    visibility_at,
    params,
    mapper,
    sort_version: str = "1",
) -> dict[str, Any]:
    cursor_window = (
        CursorCodec._decode_payload(params.cursor)
        if params.cursor and params.from_at is None and params.until_at is None
        else None
    )
    since, until, observed = normalize_window(
        cursor_window["from_at"] if cursor_window else params.from_at,
        cursor_window["until_at"] if cursor_window else params.until_at,
        observed_at=cursor_window["observed_upper_bound"] if cursor_window else None,
    )
    statement = statement.where(
        sort_at.is_not(None),
        sort_at >= since,
        sort_at <= until,
        visibility_at <= observed,
    )
    cursor_payload = None
    if params.cursor:
        cursor_payload = CursorCodec.decode(
            params.cursor,
            query_kind=query_kind,
            filters=filters,
            since=since,
            until=until,
            sort_version=sort_version,
        )
        observed = cursor_payload["observed_upper_bound"]
        statement = statement.where(visibility_at <= observed)
        last_sort = cursor_payload["sort_at"]
        last_id = cursor_payload["stable_id"]
        statement = statement.where(
            (sort_at < last_sort) | ((sort_at == last_sort) & (stable_id < last_id))
        )
    rows = list(
        (
            await session.execute(
                statement.add_columns(
                    sort_at.label("_sort_at"), visibility_at.label("_visibility_at")
                )
                .order_by(sort_at.desc(), stable_id.desc())
                .limit(params.limit + 1)
            )
        ).all()
    )
    has_more = len(rows) > params.limit
    rows = rows[: params.limit]
    items = [mapper(row[0], row._mapping) for row in rows]
    next_cursor = None
    if has_more and rows:
        last = rows[-1]._mapping
        last_item = items[-1]
        next_cursor = CursorCodec.encode(
            query_kind=query_kind,
            filters=filters,
            since=since,
            until=until,
            observed_upper_bound=observed,
            sort_version=sort_version,
            sort_at=last["_sort_at"],
            stable_id=str(last_item["stable_id"]),
            time_basis=str(last_item.get("time_basis", "ROW_CREATED_AT")),
        )
    return {
        "items": items,
        "summary": {"count": len(items), "unknown_time_count": 0},
        "page": {"next_cursor": next_cursor, "has_more": has_more},
        "observed_at": observed,
        "completeness": {"state": "COMPLETE", "limitations": []},
    }


async def paginate_items(
    items: list[dict[str, Any]],
    *,
    query_kind: str,
    filters: dict[str, Any],
    params,
    observed_at: datetime | None = None,
) -> dict[str, Any]:
    cursor_window = (
        CursorCodec._decode_payload(params.cursor)
        if params.cursor and params.from_at is None and params.until_at is None
        else None
    )
    since, until, observed = normalize_window(
        cursor_window["from_at"] if cursor_window else params.from_at,
        cursor_window["until_at"] if cursor_window else params.until_at,
        observed_at=cursor_window["observed_upper_bound"]
        if cursor_window
        else observed_at,
    )
    visible = [
        item
        for item in items
        if item.get("sort_at") is not None
        and since <= item["sort_at"] <= until
        and item.get("visibility_at", item["sort_at"]) <= observed
    ]
    visible.sort(key=lambda item: (item["sort_at"], str(item["stable_id"])), reverse=True)
    if params.cursor:
        payload = CursorCodec.decode(
            params.cursor,
            query_kind=query_kind,
            filters=filters,
            since=since,
            until=until,
            sort_version="1",
        )
        observed = payload["observed_upper_bound"]
        visible = [
            item
            for item in visible
            if item.get("visibility_at", item["sort_at"]) <= observed
            and (item["sort_at"], str(item["stable_id"]))
            < (payload["sort_at"], payload["stable_id"])
        ]
    has_more = len(visible) > params.limit
    page_items = visible[: params.limit]
    next_cursor = None
    if has_more and page_items:
        last = page_items[-1]
        next_cursor = CursorCodec.encode(
            query_kind=query_kind,
            filters=filters,
            since=since,
            until=until,
            observed_upper_bound=observed,
            sort_version="1",
            sort_at=last["sort_at"],
            stable_id=str(last["stable_id"]),
            time_basis=last.get("time_basis", "ROW_CREATED_AT"),
        )
    for item in page_items:
        item.pop("sort_at", None)
        item.pop("visibility_at", None)
    return {
        "items": page_items,
        "summary": {"count": len(page_items), "unknown_time_count": 0},
        "page": {"next_cursor": next_cursor, "has_more": has_more},
        "observed_at": observed,
        "completeness": {"state": "COMPLETE", "limitations": []},
    }


@asynccontextmanager
async def readonly_session(request: Request):
    factory = request.app.state.integration_history_session_factory
    async with factory() as session, session.begin():
        if session.get_bind().dialect.name == "postgresql":
            await session.execute(
                text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            )
        else:
            await session.connection(execution_options={"schema_translate_map": {SCHEMA: None}})
        yield session
