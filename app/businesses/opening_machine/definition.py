from app.businesses.definitions import BusinessDefinition, InitialEntry

from .operations import CALLBACK_OPERATIONS

DEFINITION = BusinessDefinition(
    code="opening_machine",
    display_name="开箱机",
    initial_entries=tuple(
        InitialEntry(kind="wms_callback", name=name) for name in CALLBACK_OPERATIONS
    ),
)
