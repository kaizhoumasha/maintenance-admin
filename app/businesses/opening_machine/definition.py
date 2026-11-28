from app.businesses.definitions import BusinessDefinition, DeviceRole, InitialEntry

from .operations import CALLBACK_OPERATIONS

DEFINITION = BusinessDefinition(
    code="opening_machine",
    display_name="开箱机",
    device_roles=(
        DeviceRole(role_key="ARM01", display_name="供箱机械臂"),
        DeviceRole(role_key="ARM02", display_name="开箱机械臂"),
        DeviceRole(role_key="ARM03", display_name="取料机械臂"),
    ),
    initial_entries=tuple(
        InitialEntry(kind="wms_callback", name=name) for name in CALLBACK_OPERATIONS
    ),
)
