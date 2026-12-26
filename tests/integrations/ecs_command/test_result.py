import json

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select

from app.core.strict_json import canonical_digest
from app.integrations import history as history_records
from app.integrations.ecs_command.result import receive_ecs_result
from tests.helpers import EcsMove


def test_result_requires_barcode_identity():
    from app.businesses.xray.ecs_command import MaterialCounted

    result = MaterialCounted.model_validate(
        {
            "reel_id": "b8fc8936-8c1f-44e4-8196-4b570d0a904d",
            "old_barcode": "OLD",
            "qty": 1,
            "decision": "COUNT_REQUIRED",
        }
    )
    assert result.old_barcode == "OLD"

    with pytest.raises(ValidationError):
        MaterialCounted.model_validate(
            {
                "reel_id": "b8fc8936-8c1f-44e4-8196-4b570d0a904d",
                "barcode": "OLD",
                "qty": 1,
                "decision": "COUNT_REQUIRED",
            }
        )

    with pytest.raises(ValidationError):
        MaterialCounted.model_validate(
            {
                "reel_id": "b8fc8936-8c1f-44e4-8196-4b570d0a904d",
                "qty": 1,
                "decision": "COUNT_REQUIRED",
            }
        )


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {"command_code": "x"},
        {"command_code": "x", "device_code": "D", "result": "SUCCESS", "finish_time": True},
        {
            "command_code": "x",
            "device_code": "D",
            "result": "SUCCESS",
            "finish_time": 1,
            "data": None,
        },
        {
            "command_code": "x",
            "device_code": "D",
            "result": "FAILED",
            "finish_time": 1,
            "error_detail": {"code": "X", "msg": 1, "secret": "s"},
        },
    ],
)
async def test_invalid_result_has_no_evidence(ecs, payload):
    async with ecs.factory.begin() as session:
        reply = await receive_ecs_result(session, json.dumps(payload).encode(), ecs.service)
        assert reply.status_code == 400
        assert "secret" not in json.dumps(reply.body)


async def test_unknown_result_does_not_negative_cache(ecs):
    raw = b'{"command_code":"x","device_code":"D","result":"SUCCESS","finish_time":1}'
    from app.models import CallbackReceipt

    receipt_count = select(func.count()).select_from(CallbackReceipt)
    async with ecs.factory.begin() as session:
        before = await session.scalar(receipt_count)
        assert (await receive_ecs_result(session, raw, ecs.service)).status_code == 404
        assert await session.scalar(receipt_count) == before


async def test_result_receipts_keep_device_for_applied_and_conflicting_results(ecs):
    from app.integrations.ecs_command.lifecycle import EcsLifecycle
    from app.integrations.ecs_command.protocol import PROTOCOL
    from app.models import EcsResultEvidence
    from app.reliable.store import MessageStore

    async with ecs.factory.begin() as session:
        command = await ecs.service.create(
            session,
            owner=ecs.owner,
            call_key="device-receipt",
            device_code="D1",
            timeout_ms=1000,
            command=EcsMove(qty=1),
        )
    store = MessageStore(
        ecs.factory, lifecycles={PROTOCOL: EcsLifecycle(ecs.service)}, records=history_records
    )
    claim = (await store.claim(1, ecs.targets))[0]
    await store.before_send(claim, ecs.targets["ecs"])
    body = dict(
        command_code=command.command_code,
        device_code="D1",
        result="SUCCESS",
        finish_time=1,
        data={"qty": 1},
    )
    for changes, status in (({}, 200), ({"finish_time": 2}, 409), ({}, 200)):
        async with ecs.factory.begin() as session:
            result = await receive_ecs_result(
                session, json.dumps(body | changes).encode(), ecs.service
            )
            assert result.status_code == status
    async with ecs.factory() as session:
        rows = list(
            await session.scalars(
                select(EcsResultEvidence).where(
                    EcsResultEvidence.command_code == command.command_code
                )
            )
        )
        assert len(rows) == 2
        assert {row.http_status for row in rows} == {200, 409}


@pytest.mark.parametrize("extension_on_first_delivery", [False, True])
async def test_failed_result_ignores_error_notes_and_replays_original_digest(
    ecs, extension_on_first_delivery
):
    from app.integrations.ecs_command.lifecycle import EcsLifecycle
    from app.integrations.ecs_command.protocol import PROTOCOL
    from app.reliable.store import MessageStore

    async with ecs.factory.begin() as session:
        command = await ecs.service.create(
            session,
            owner=ecs.owner,
            call_key="failure-details",
            device_code="D1",
            timeout_ms=1000,
            command=EcsMove(qty=1),
        )
    store = MessageStore(
        ecs.factory, lifecycles={PROTOCOL: EcsLifecycle(ecs.service)}, records=history_records
    )
    claim = (await store.claim(1, ecs.targets))[0]
    await store.before_send(claim, ecs.targets["ecs"])
    original = dict(
        command_code=command.command_code,
        device_code="D1",
        result="FAILED",
        finish_time=1,
        data={"qty": 1},
        error_detail={"code": "E", "msg": "original failure"},
    )

    async def receive(body):
        async with ecs.factory.begin() as session:
            return await receive_ecs_result(session, json.dumps(body).encode(), ecs.service)

    def extended(note):
        return original | {"error_detail": original["error_detail"] | {"diagnostic_note": note}}

    first = await receive(extended("initial") if extension_on_first_delivery else original)
    original_digest = canonical_digest(original)
    assert (first.status_code, first.digest) == (200, original_digest)
    for replay_body in (extended("first"), extended("changed"), original):
        replay = await receive(replay_body)
        assert (replay.pure_replay, replay.digest, replay.prepared_body) == (
            True,
            original_digest,
            first.prepared_body,
        )
    assert (await receive(extended("note") | {"result": "SUCCESS"})).status_code == 400
    different = original | {"error_detail": {"code": "E", "msg": "different failure"}}
    assert (await receive(different)).status_code == 409
    from app.models import EcsCommand, EcsResultEvidence

    async with ecs.factory() as session:
        view = await ecs.service.get_command(
            session, owner=ecs.owner, command_code=command.command_code
        )
        assert view.result == original
        evidence = await session.scalar(
            select(EcsResultEvidence).where(
                EcsResultEvidence.command_code == command.command_code,
                EcsResultEvidence.semantic_digest == original_digest,
            )
        )
        persisted = await session.get(EcsCommand, command.command_code)
        assert evidence is not None
        assert evidence.applied is True
        assert evidence.effective_payload["error_detail"] == original["error_detail"]
        assert persisted.status == "FAILED"


async def test_failed_result_callback_is_concurrent_idempotent(ecs):
    import asyncio

    from app.integrations.ecs_command.lifecycle import EcsLifecycle
    from app.integrations.ecs_command.protocol import PROTOCOL
    from app.models import EcsResultEvidence
    from app.reliable.store import MessageStore

    async with ecs.factory.begin() as session:
        command = await ecs.service.create(
            session,
            owner=ecs.owner,
            call_key="k3",
            device_code="D1",
            timeout_ms=1000,
            command=EcsMove(qty=1),
        )
    store = MessageStore(
        ecs.factory, lifecycles={PROTOCOL: EcsLifecycle(ecs.service)}, records=history_records
    )
    claim = (await store.claim(1, ecs.targets))[0]
    await store.before_send(claim, ecs.targets["ecs"])
    body = {
        "command_code": command.command_code,
        "device_code": "D1",
        "result": "FAILED",
        "finish_time": 1,
        "data": {"qty": 1},
        "error_detail": {"code": "BUFFER_NOT_READY", "msg": "buffer is occupied"},
    }

    async def receive():
        async with ecs.factory.begin() as session:
            return await receive_ecs_result(session, json.dumps(body).encode(), ecs.service)

    if ecs.engine.dialect.name == "postgresql":
        replies = await asyncio.gather(receive(), receive())
        assert [reply.status_code for reply in replies] == [200, 200]
    else:
        assert (await receive()).status_code == 200
        assert (await receive()).status_code == 200

    async with ecs.factory() as session:
        evidence = list(
            await session.scalars(
                select(EcsResultEvidence).where(
                    EcsResultEvidence.command_code == command.command_code
                )
            )
        )
        assert len(evidence) == 1
        assert evidence[0].effective_payload["error_detail"]["code"] == "BUFFER_NOT_READY"


async def test_failed_result_rejects_success_correction_and_keeps_reconciliation(ecs):
    from app.integrations.ecs_command.lifecycle import EcsLifecycle
    from app.integrations.ecs_command.protocol import PROTOCOL
    from app.models import EcsCommand, EcsResultEvidence
    from app.reliable.store import MessageStore

    async with ecs.factory.begin() as session:
        command = await ecs.service.create(
            session,
            owner=ecs.owner,
            call_key="k4",
            device_code="D1",
            timeout_ms=1000,
            command=EcsMove(qty=1),
        )
    store = MessageStore(
        ecs.factory, lifecycles={PROTOCOL: EcsLifecycle(ecs.service)}, records=history_records
    )
    claim = (await store.claim(1, ecs.targets))[0]
    await store.before_send(claim, ecs.targets["ecs"])

    async def receive(body):
        async with ecs.factory.begin() as session:
            return await receive_ecs_result(session, json.dumps(body).encode(), ecs.service)

    failed = {
        "command_code": command.command_code,
        "device_code": "D1",
        "result": "FAILED",
        "finish_time": 1,
        "data": {"qty": 1},
        "error_detail": {"code": "BUFFER_NOT_READY", "msg": "buffer is occupied"},
    }
    assert (await receive(failed)).status_code == 200
    corrected = failed | {"result": "SUCCESS", "finish_time": 2}
    corrected.pop("error_detail")
    correction = await receive(corrected)
    assert correction.status_code == 409
    async with ecs.factory() as session:
        persisted = await session.get(EcsCommand, command.command_code)
        evidence = list(
            await session.scalars(
                select(EcsResultEvidence).where(
                    EcsResultEvidence.command_code == command.command_code
                )
            )
        )
        assert persisted.status == "FAILED"
        assert persisted.needs_reconciliation is True
        assert len(evidence) == 2
        assert sum(row.applied for row in evidence) == 1


async def test_result_transaction_rollback_removes_evidence_and_projection(ecs):
    from app.integrations.ecs_command.lifecycle import EcsLifecycle
    from app.integrations.ecs_command.protocol import PROTOCOL
    from app.models import EcsCommand, EcsResultEvidence
    from app.reliable.store import MessageStore

    async with ecs.factory.begin() as session:
        command = await ecs.service.create(
            session,
            owner=ecs.owner,
            call_key="call",
            device_code="D1",
            timeout_ms=1,
            command=EcsMove.model_validate({"qty": 1}),
        )
    store = MessageStore(
        ecs.factory, lifecycles={PROTOCOL: EcsLifecycle(ecs.service)}, records=history_records
    )
    claim = (await store.claim(1, ecs.targets))[0]
    await store.before_send(claim, ecs.targets["ecs"])
    async with ecs.factory() as session:
        raw = json.dumps(
            dict(
                command_code=command.command_code,
                device_code="D1",
                result="SUCCESS",
                finish_time=1,
                data={"qty": 1},
            )
        ).encode()
        assert (await receive_ecs_result(session, raw, ecs.service)).status_code == 200
        await session.rollback()
        evidence_table = EcsResultEvidence
        command_table = EcsCommand
        assert (
            await session.scalar(
                select(func.count())
                .select_from(evidence_table)
                .where(evidence_table.command_code == command.command_code)
            )
            == 0
        )
        assert (
            await session.scalar(
                select(command_table).where(command_table.command_code == command.command_code)
            )
        ).status == "DISPATCHING"


async def test_nonfinite_result_extension_is_400_before_lookup(ecs):
    raw = b'{"command_code":"x","device_code":"D","result":"SUCCESS","finish_time":1,"extra":1e400}'
    async with ecs.factory.begin() as session:
        assert (await receive_ecs_result(session, raw, ecs.service)).status_code == 400


async def test_annex_error_validation_points_to_error_detail(ecs):
    from typing import Literal

    from app.integrations.ecs_command import compile_commands, ecs_command
    from app.integrations.ecs_command.contracts import ErrorDetail

    class KnownError(ErrorDetail):
        code: Literal["ALLOWED"]

    @ecs_command(
        "MOVE",
        device_roles=("SCAN1",),
        annex_id="test",
        annex_version="1",
        result=EcsMove,
        error=KnownError,
        timeout_min_ms=1,
        timeout_max_ms=60000,
    )
    class Move(EcsMove):
        pass

    ecs.service.annexes = compile_commands(Move)[1]
    async with ecs.factory.begin() as session:
        command = await ecs.service.create(
            session,
            owner=ecs.owner,
            call_key="call",
            device_code="D1",
            timeout_ms=1,
            command=Move(qty=1),
        )
    raw = json.dumps(
        dict(
            command_code=command.command_code,
            device_code="D1",
            result="FAILED",
            finish_time=1,
            data={"qty": 1},
            error_detail={"code": "UNKNOWN", "msg": "x", "diagnostic_note": "extension"},
        )
    ).encode()
    async with ecs.factory.begin() as session:
        response = await receive_ecs_result(session, raw, ecs.service)
        assert response.status_code == 400
        assert response.body["error_detail"]["issues"][0]["field"] == "error_detail.code"


async def test_storage_incompatible_identity_is_invalid_before_database_lookup(ecs):
    raw = json.dumps(
        dict(command_code="x\u0000", device_code="D", result="SUCCESS", finish_time=1)
    ).encode()
    async with ecs.factory.begin() as session:
        assert (await receive_ecs_result(session, raw, ecs.service)).status_code == 400


async def test_shared_permissive_models_keep_original_result_contract(ecs):
    from fastapi import FastAPI

    from app.integrations.ecs_callback import CallbackPayload
    from app.integrations.ecs_command import compile_commands, ecs_command
    from app.integrations.ecs_command.contracts import ErrorDetail
    from app.integrations.ecs_command.dev import configure_local_ecs
    from app.integrations.ecs_command.lifecycle import EcsLifecycle
    from app.integrations.ecs_command.protocol import PROTOCOL
    from app.models import EcsCommand
    from app.reliable.store import MessageStore

    class LegacyData(CallbackPayload):
        qty: int

    ecs_command(
        "MOVE",
        device_roles=("SCAN1",),
        annex_id="test",
        annex_version="1",
        result=LegacyData,
        error=ErrorDetail,
        timeout_min_ms=1,
        timeout_max_ms=60000,
    )(LegacyData)
    annex = compile_commands(LegacyData)[1]["test", "1"]
    ecs.service.annexes = {("test", "1"): annex}
    command_table = EcsCommand
    params = {"qty": 1, "vendor_extension": {"station": "旧站点"}}
    async with ecs.factory.begin() as session:
        command = await ecs.service.create(
            session,
            owner=ecs.owner,
            call_key="legacy",
            device_code="D1",
            timeout_ms=30000,
            command=LegacyData.model_validate(params),
        )
        row = await session.scalar(
            select(command_table).where(command_table.command_code == command.command_code)
        )
        raw = row.request_wire
        assert json.loads(raw)["params"] == {"qty": 1}
        frozen = (
            raw,
            dict(row.route),
            row.expires_at,
        )

    store = MessageStore(
        ecs.factory, lifecycles={PROTOCOL: EcsLifecycle(ecs.service)}, records=history_records
    )
    claim = (await store.claim(1, ecs.targets))[0]
    assert await store.before_send(claim, ecs.targets["ecs"])
    retained = configure_local_ecs(
        FastAPI(), environment="local", history_annexes={("test", "1"): annex}
    )
    assert retained.annexes["test", "1"] is annex
    assert annex.params_model is annex.result_model is LegacyData
    assert LegacyData.model_config["strict"] is True
    assert LegacyData.model_config["extra"] == "ignore"
    result = dict(
        command_code=command.command_code,
        device_code="D1",
        result="SUCCESS",
        finish_time=1,
        data={"qty": 1, "vendor_extension": ["accepted", None]},
        extension="ignored",
    )
    async with ecs.factory.begin() as session:
        invalid = {**result, "data": {"qty": "1"}}
        assert (
            await receive_ecs_result(session, json.dumps(invalid).encode(), retained)
        ).status_code == 400
        assert (
            await retained.get_command(session, owner=ecs.owner, command_code=command.command_code)
        ).result is None
    async with ecs.factory.begin() as session:
        assert (
            await receive_ecs_result(session, json.dumps(result).encode(), retained)
        ).status_code == 200
    async with ecs.factory.begin() as session:
        changed = result | {"data": result["data"] | {"vendor_extension": "other"}}
        conflict = await receive_ecs_result(session, json.dumps(changed).encode(), retained)
        assert conflict.status_code == 409
        assert conflict.digest == canonical_digest(
            {key: value for key, value in changed.items() if key != "extension"}
            | {"error_detail": None}
        )
    async with ecs.factory() as session:
        view = await retained.get_command(
            session, owner=ecs.owner, command_code=command.command_code
        )
        assert view.status == "SUCCEEDED" and view.result["data"] == result["data"]
        assert "extension" not in view.result
        row = await session.scalar(
            select(command_table).where(command_table.command_code == command.command_code)
        )
        raw = row.request_wire
        assert (
            raw,
            row.route,
            row.expires_at,
        ) == frozen
        assert row.route["annex_version"] == "1"
