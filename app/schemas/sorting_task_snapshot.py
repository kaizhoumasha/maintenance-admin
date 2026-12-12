from typing import Annotated, Literal

from pydantic import Field

from app.schemas.smt_auto_snapshot import SmtAutoSnapshotFields
from app.schemas.smt_manual import SmtManualSortingTaskSnapshot
from app.schemas.sorting_task import SortingTaskSnapshot


class SmtAutoSortingTaskSnapshot(SortingTaskSnapshot, SmtAutoSnapshotFields):
    business_code: Literal["smt_auto"]


SortingTaskSnapshotResponse = Annotated[
    SmtManualSortingTaskSnapshot | SmtAutoSortingTaskSnapshot,
    Field(discriminator="business_code"),
]
