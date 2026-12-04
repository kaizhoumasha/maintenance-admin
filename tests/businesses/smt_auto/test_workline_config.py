from types import SimpleNamespace


def test_physical_settings_are_loaded_from_workline_fields():
    from app.businesses.smt_auto.inbound import PhysicalSettings

    line = SimpleNamespace(
        id=7,
        version=3,
        position_bindings={"INBOUND_LEFT": "OUT01", "INBOUND_RIGHT": "OUT02"},
    )

    settings = PhysicalSettings.from_workline(line)

    assert settings.work_line_id == 7
    assert settings.work_line_version == 3
    assert settings.source_locations == (("OUT01", "STATION_A"), ("OUT02", "STATION_B"))


def test_missing_smt_auto_configuration_is_unconfigured():
    from app.businesses.smt_auto.inbound import PhysicalSettings

    line = SimpleNamespace(
        id=7,
        version=3,
        position_bindings={},
    )

    assert PhysicalSettings.from_workline(line) is None
