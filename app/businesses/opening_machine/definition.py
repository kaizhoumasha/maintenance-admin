from app.businesses.definitions import BusinessDefinition, DeviceRole, InitialEntry, PositionSlot

POSITION_ROLES = (
    ("UPPER_SOURCE", "上盖纸箱来源"),
    ("LOWER_SOURCE", "下盖纸箱来源"),
    ("CARTON_INLET", "纸箱上料位"),
    ("CARTON_SCAN", "纸箱扫码位"),
    ("WORK_POSITION", "人工工作位"),
    ("REMAINING_BUFFER", "余箱缓存位"),
    ("NG_BUFFER", "异常缓存位"),
)

DEFINITION = BusinessDefinition(
    code="opening_machine",
    display_name="开箱机",
    device_roles=(
        DeviceRole(role_key="ARM01", display_name="供箱机械臂"),
        DeviceRole(role_key="ARM02", display_name="开箱机械臂"),
        DeviceRole(role_key="WORK", display_name="人工工作位"),
        DeviceRole(role_key="REMAINING_BUFFER", display_name="余料缓存位"),
    ),
    position_slots=tuple(
        PositionSlot(
            position_type="HANDOFF_POSITION",
            slot_key=key,
            display_name=display_name,
        )
        for key, display_name in POSITION_ROLES
    ),
    initial_entries=tuple(
        InitialEntry(kind="wms_callback", name=name)
        for name in (
            "opening_machine.task.issued@v1",
            "opening_machine.task.quantity_updated@v1",
            "opening_machine.task.cancelled@v1",
            "opening_machine.task.completed@v1",
        )
    )
    + (
        InitialEntry(kind="ecs_event", name="SCAN_COMPLETED", device_role="ARM02"),
        InitialEntry(kind="ecs_event", name="CARTON_ARRIVED", device_role="WORK"),
        InitialEntry(kind="ecs_event", name="CARTON_ARRIVED", device_role="REMAINING_BUFFER"),
    ),
)
