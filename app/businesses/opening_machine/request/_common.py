from typing import Annotated

from pydantic import Field

from app.integrations.wms_request import Endpoint, request_operation

Nonempty = Annotated[str, Field(min_length=1)]


def register(name: str, endpoint: Endpoint):
    return request_operation(name, endpoint)
