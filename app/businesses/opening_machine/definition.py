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
        DeviceRole(role_key="CARTON_SCAN", display_name="纸箱扫码站", required=False),
        DeviceRole(role_key="BEFORE_WORK", display_name="滚筒过渡位", required=False),
        DeviceRole(role_key="COMPLETION", display_name="整单完成设备", required=False),
        DeviceRole(role_key="NG_BUFFER", display_name="退箱确认位", required=False),
        *(
            DeviceRole(
                role_key=f"STATION_{letter}", display_name=f"开箱工位 {letter}", required=False
            )
            for letter in "ABCDEF"
        ),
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
        *(
            InitialEntry(kind="ecs_event", name=name, device_role=f"STATION_{letter}")
            for name, letters in (
                ("PALLETS_EMPTY", "AB"),
                ("PALLETS_FULL", "CD"),
                ("WASTE_FULL", "EF"),
            )
            for letter in letters
        ),
        InitialEntry(kind="ecs_event", name="SCAN_COMPLETED", device_role="ARM02"),
        InitialEntry(kind="ecs_event", name="SCAN_COMPLETED", device_role="CARTON_SCAN"),
        InitialEntry(kind="ecs_event", name="CARTON_ARRIVED", device_role="BEFORE_WORK"),
        InitialEntry(kind="ecs_event", name="REJECTED_CARTON_REMOVED", device_role="NG_BUFFER"),
        InitialEntry(kind="ecs_event", name="CARTON_ARRIVED", device_role="WORK"),
        InitialEntry(kind="ecs_event", name="CARTON_ARRIVED", device_role="REMAINING_BUFFER"),
    ),
)
