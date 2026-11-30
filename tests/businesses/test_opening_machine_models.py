import pytest
from sqlalchemy import MetaData, create_engine
from sqlalchemy.exc import IntegrityError

from app.businesses.opening_machine.models import OpeningCarton, OpeningSupplyEntry, OpeningTask


@pytest.fixture
def database():
    engine = create_engine("sqlite://")
    metadata = MetaData()
    tables = {
        model.__tablename__: model.__table__.to_metadata(metadata, schema=None)
        for model in (OpeningTask, OpeningCarton, OpeningSupplyEntry)
    }
    metadata.create_all(engine)
    try:
        yield engine, tables
    finally:
        engine.dispose()


def test_business_tables_enforce_keys_and_supply_counts(database):
    engine, tables = database
    task = tables[OpeningTask.__tablename__]
    supply = tables[OpeningSupplyEntry.__tablename__]
    with engine.begin() as connection:
        connection.execute(
            task.insert(),
            {
                "id": "task-1",
                "task_id": "OPEN-001",
                "workline_code": "OPEN-LINE-01",
                "product_code": "548",
                "task_version": 1,
                "requested_sets": 5,
                "dispatch_sequence": 1,
            },
        )
        with pytest.raises(IntegrityError):
            connection.execute(
                task.insert(),
                {
                    "id": "task-2",
                    "task_id": "OPEN-001",
                    "workline_code": "OPEN-LINE-01",
                    "product_code": "548",
                    "task_version": 1,
                    "requested_sets": 5,
                    "dispatch_sequence": 2,
                },
            )
        with pytest.raises(IntegrityError):
            connection.execute(
                supply.insert(),
                {
                    "id": "entry-1",
                    "task_id": "OPEN-001",
                    "carton_id": "U001",
                    "product_code": "548",
                    "cover_type": "UPPER",
                    "sequence_no": 1,
                    "drawn_pcs": 8,
                    "success_pcs": 7,
                    "ng_pcs": 0,
                    "payload": {},
                },
            )
