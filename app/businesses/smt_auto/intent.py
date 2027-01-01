"""Stable AUTO intent identities across fresh transaction attempts."""

from app.core.identifiers import uuid7
from app.core.strict_json import canonical_digest
from app.transactions import retry_value


def intent_id(session, stage, subject, payload, previous=None):
    key = ("smt_auto", stage, subject, previous, canonical_digest(payload))
    return retry_value(session, key, lambda: str(uuid7()))
