from app.core.ecs_callback_auth import authorized_owner


def test_opening_machine_owner_uses_workline_binding():
    assert authorized_owner("opening_machine", "OP-ARM01") is True
