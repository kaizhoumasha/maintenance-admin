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
