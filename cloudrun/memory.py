"""In-memory tables that speak the same expression dialect as ``DetectStore``.

The Cloud Run demo never talks to DynamoDB. These tables implement the
``get_item`` / ``put_item`` / ``update_item`` / ``query`` / ``scan`` calls
``gnssiw.store.DetectStore`` actually sends, including ``Decimal`` round-trips.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

_ASSIGNMENT = re.compile(r"\s*(?P<target>[#\w]+)\s*=\s*(?P<value>:\w+)\s*")


def as_stored(value: Any) -> Any:
    """Numbers to ``Decimal``, recursively, as a DynamoDB round trip would."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int | float):
        return Decimal(str(value))
    if isinstance(value, Mapping):
        return {key: as_stored(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [as_stored(item) for item in value]
    return value


class MemoryTable:
    """One table. ``key`` is the key schema, e.g. ``("pk", "date")``."""

    def __init__(self, *key: str) -> None:
        if not key:
            raise ValueError("a table needs at least a partition key")
        self.key = key
        self.items: dict[tuple[Any, ...], dict[str, Any]] = {}

    def _key_of(self, item: Mapping[str, Any]) -> tuple[Any, ...]:
        try:
            return tuple(item[name] for name in self.key)
        except KeyError as exc:
            raise KeyError(f"item is missing key attribute {exc}") from exc

    def put_item(self, **kwargs: Any) -> dict[str, Any]:
        item = as_stored(dict(kwargs["Item"]))
        self.items[self._key_of(item)] = item
        return {}

    def get_item(self, **kwargs: Any) -> dict[str, Any]:
        item = self.items.get(self._key_of(kwargs["Key"]))
        return {} if item is None else {"Item": dict(item)}

    def update_item(self, **kwargs: Any) -> dict[str, Any]:
        expression = str(kwargs["UpdateExpression"]).strip()
        if not expression.upper().startswith("SET "):
            raise ValueError(f"only SET updates are supported: {expression!r}")
        names = kwargs.get("ExpressionAttributeNames") or {}
        values = kwargs.get("ExpressionAttributeValues") or {}
        item_key = self._key_of(kwargs["Key"])
        item = dict(self.items.get(item_key) or as_stored(dict(kwargs["Key"])))
        for clause in expression[4:].split(","):
            match = _ASSIGNMENT.fullmatch(clause)
            if match is None:
                raise ValueError(f"cannot parse assignment {clause!r}")
            target = match.group("target")
            attribute = names.get(target, target)
            item[attribute] = as_stored(values[match.group("value")])
        self.items[item_key] = item
        return {}

    def query(self, **kwargs: Any) -> dict[str, Any]:
        values = kwargs.get("ExpressionAttributeValues") or {}
        hash_name = self.key[0]
        hash_value = values[f":{hash_name}"]
        start = values.get(":start")
        end = values.get(":end")
        matched = []
        for item in self.items.values():
            if item.get(hash_name) != hash_value:
                continue
            if start is not None and len(self.key) > 1:
                sort_value = item.get(self.key[1])
                if sort_value is None or not start <= sort_value <= end:
                    continue
            matched.append(dict(item))
        if len(self.key) > 1:
            matched.sort(key=lambda item: item[self.key[1]])
        return {"Items": matched}

    def scan(self, **kwargs: Any) -> dict[str, Any]:
        condition = str(kwargs.get("FilterExpression") or "")
        items = [dict(item) for item in self.items.values()]
        if condition:
            names = kwargs.get("ExpressionAttributeNames") or {}
            values = kwargs.get("ExpressionAttributeValues") or {}
            match = re.fullmatch(
                r"\s*(?P<target>[#\w]+)\s+IN\s*\((?P<values>[^)]*)\)\s*", condition
            )
            if match is None:
                raise ValueError(f"cannot parse filter {condition!r}")
            attribute = names.get(match.group("target"), match.group("target"))
            allowed = {values[name.strip()] for name in match.group("values").split(",")}
            items = [item for item in items if item.get(attribute) in allowed]
        return {"Items": items}


def memory_store():
    """A :class:`gnssiw.store.DetectStore` over five in-memory tables."""
    from gnssiw.store import DetectStore

    return DetectStore(
        regions=MemoryTable("regionId"),
        daily_counts=MemoryTable("pk", "date"),
        anomalies=MemoryTable("date", "sk"),
        jobs=MemoryTable("jobId"),
        subscriptions=MemoryTable("subscriptionId"),
    )
