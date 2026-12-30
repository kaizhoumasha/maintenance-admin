from types import SimpleNamespace


async def test_force_close_unknown_task_returns_not_found(client, admin, monkeypatch):
    from app.main import app

    class EmptyTaskComponent:
        async def read_task_owner(self, session, *, task_id):
            return None

    monkeypatch.setattr(
        app.state,
        "business_runtime",
        SimpleNamespace(
            services={"test": SimpleNamespace(components={"sorting_task": EmptyTaskComponent()})}
        ),
        raising=False,
    )
    response = await client.post(
        "/api/v1/sorting-tasks/unknown-task/force-close",
        headers=admin,
        json={"reason": "manual", "source": "operator", "evidence": {}},
    )

    assert response.status_code == 404, response.text


async def test_force_ng_requires_own_permission_and_audits_once(client, admin, monkeypatch):
    from sqlalchemy import select

    from app.main import app
    from app.models import AuditLog
    from tests.helpers import bearer, make_user_with_perms

    factory = app.state.audit_session_factory

    async def force(session, *, task_id, bin_work_id, operator, reason, now_ms):
        if task_id != "T":
            raise ValueError("wrong task")
        return dict(
            task_id=task_id,
            bin_work_id=bin_work_id,
            bin_code="B",
            idempotent=False,
            release_state="RELEASING",
            release_command_code="cmd",
            report={"operation_id": "op"},
        )

    service = SimpleNamespace(
        capabilities=SimpleNamespace(session_factory=factory), force_ng_and_resume=force
    )
    monkeypatch.setattr(
        app.state,
        "business_runtime",
        SimpleNamespace(services={"smt_auto": service}),
        raising=False,
    )
    path = "/api/v1/sorting-tasks/T/bins/13/force-ng-and-resume"
    body = {"reason": "manual NG"}
    uid = await make_user_with_perms(client, admin, ["sorting:task:force_close"])
    assert (await client.post(path, headers=bearer(uid), json=body)).status_code == 403
    assert (await client.post(path, headers=admin, json={"reason": "  "})).status_code == 400
    assert (
        await client.post(path.replace("/T/", "/X/"), headers=admin, json=body)
    ).status_code == 409
    response = await client.post(path, headers=admin, json=body)
    assert response.status_code == 200, response.text
    assert response.json()["release_command_code"] == "cmd"
    async with factory() as session:
        (row,) = await session.scalars(
            select(AuditLog).where(AuditLog.action == "sorting:bin:force_ng_and_resume")
        )
        assert row.user_id and row.resource_id == 13 and row.detail["reason"] == "manual NG"
        assert row.detail["report"]["operation_id"] == "op"
