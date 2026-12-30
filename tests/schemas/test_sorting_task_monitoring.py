import pytest
from pydantic import ValidationError

from app.schemas.sorting_task_monitoring import SortingTaskHistoryParams, SortingTaskListParams


def test_sorting_task_list_params_use_active_window_by_default():
    params = SortingTaskListParams()

    assert (params.start, params.end) == (1, 20)
    assert params.status is None


def test_sorting_task_list_params_restrict_status_values():
    with pytest.raises(ValidationError):
        SortingTaskListParams(status="UNKNOWN")


def test_sorting_task_history_params_bound_page_size():
    assert SortingTaskHistoryParams(limit=200).limit == 200
    with pytest.raises(ValidationError):
        SortingTaskHistoryParams(limit=201)
