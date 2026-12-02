"""In-memory stand-ins for the AWS surfaces the handlers call.

``gnssiw.store`` writes its key conditions and updates as expression strings
and never imports boto3 outside :func:`gnssiw.store.dynamodb_resource`, so a
dict-backed table is enough to exercise the real code paths. The fake stores
numbers as :class:`~decimal.Decimal`, the way DynamoDB returns them, which is
what makes ``from_dynamo`` worth testing.

:class:`FakeTextStore`, :class:`FakeSns`, and :class:`FakeBedrock` stand in
for the GPSJam cache, ``sns.publish`` / ``sns.subscribe``, and Bedrock
``converse``. None of them import boto3.

Only the expression shapes ``gnssiw.store`` actually sends are supported:

* ``query``: ``<hash> = :<hash>`` with an optional
  ``#<range> BETWEEN :start AND :end``.
* ``update_item``: a single ``SET a = :a, #b = :b`` clause.
* ``scan``: everything, or ``#status IN (:status0, ...)``.
"""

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


class FakeTable:
    """One table. ``key`` is the key schema, e.g. ``("pk", "date")``."""

    def __init__(self, *key: str, items: list[dict[str, Any]] | None = None) -> None:
        if not key:
            raise ValueError("a table needs at least a partition key")
        self.key = key
        self.items: dict[tuple[Any, ...], dict[str, Any]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        for item in items or []:
            self.put_item(Item=item)
        self.calls.clear()

    # --- helpers ---------------------------------------------------------

    def _key_of(self, item: Mapping[str, Any]) -> tuple[Any, ...]:
        try:
            return tuple(item[name] for name in self.key)
        except KeyError as exc:
            raise AssertionError(f"item is missing key attribute {exc}") from exc

    def rows(self) -> list[dict[str, Any]]:
        """Stored items, sorted by key. Handy in assertions."""
        return [self.items[key] for key in sorted(self.items, key=repr)]

    def calls_named(self, name: str) -> list[dict[str, Any]]:
        return [kwargs for called, kwargs in self.calls if called == name]

    # --- the boto3 Table surface we use ----------------------------------

    def put_item(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("put_item", kwargs))
        item = as_stored(dict(kwargs["Item"]))
        self.items[self._key_of(item)] = item
        return {}

    def get_item(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("get_item", kwargs))
        item = self.items.get(self._key_of(kwargs["Key"]))
        return {} if item is None else {"Item": dict(item)}

    def update_item(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("update_item", kwargs))
        expression = str(kwargs["UpdateExpression"]).strip()
        if not expression.upper().startswith("SET "):
            raise AssertionError(f"only SET updates are supported: {expression!r}")
        names = kwargs.get("ExpressionAttributeNames") or {}
        values = kwargs.get("ExpressionAttributeValues") or {}
        item_key = self._key_of(kwargs["Key"])
        item = dict(self.items.get(item_key) or as_stored(dict(kwargs["Key"])))
        for clause in expression[4:].split(","):
            match = _ASSIGNMENT.fullmatch(clause)
            if match is None:
                raise AssertionError(f"cannot parse assignment {clause!r}")
            target = match.group("target")
            attribute = names.get(target, target)
            item[attribute] = as_stored(values[match.group("value")])
        self.items[item_key] = item
        return {}

    def query(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("query", kwargs))
        values = kwargs.get("ExpressionAttributeValues") or {}
        hash_name = self.key[0]
        try:
            hash_value = values[f":{hash_name}"]
        except KeyError as exc:  # pragma: no cover - a bug in the caller
            raise AssertionError(f"query must bind :{hash_name}, got {sorted(values)}") from exc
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
        self.calls.append(("scan", kwargs))
        condition = str(kwargs.get("FilterExpression") or "")
        items = [dict(item) for item in self.items.values()]
        if condition:
            names = kwargs.get("ExpressionAttributeNames") or {}
            values = kwargs.get("ExpressionAttributeValues") or {}
            match = re.fullmatch(
                r"\s*(?P<target>[#\w]+)\s+IN\s*\((?P<values>[^)]*)\)\s*", condition
            )
            if match is None:
                raise AssertionError(f"cannot parse filter {condition!r}")
            attribute = names.get(match.group("target"), match.group("target"))
            allowed = {values[name.strip()] for name in match.group("values").split(",")}
            items = [item for item in items if item.get(attribute) in allowed]
        return {"Items": items}


def detect_store(
    *,
    regions: list[dict[str, Any]] | None = None,
    counts: list[dict[str, Any]] | None = None,
    anomalies: list[dict[str, Any]] | None = None,
    jobs: list[dict[str, Any]] | None = None,
    subscriptions: list[dict[str, Any]] | None = None,
):
    """A :class:`gnssiw.store.DetectStore` over five fake tables."""
    from gnssiw.store import DetectStore

    return DetectStore(
        regions=FakeTable("regionId", items=regions),
        daily_counts=FakeTable("pk", "date", items=counts),
        anomalies=FakeTable("date", "sk", items=anomalies),
        jobs=FakeTable("jobId", items=jobs),
        subscriptions=FakeTable("subscriptionId", items=subscriptions),
    )


class FakeTextStore:
    """Object store with ``get_text`` / ``put_text``, for the GPSJam cache."""

    def __init__(self, objects: dict[str, str] | None = None) -> None:
        self.objects = dict(objects or {})
        self.puts: list[str] = []

    def get_text(self, key: str) -> str | None:
        return self.objects.get(key)

    def put_text(self, key: str, text: str) -> None:
        self.puts.append(key)
        self.objects[key] = text


class FakeSns:
    """Records ``publish`` and ``subscribe`` calls and returns stable ids."""

    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []
        self.subscriptions: list[dict[str, Any]] = []

    def publish(self, **kwargs: Any) -> dict[str, str]:
        self.published.append(kwargs)
        return {"MessageId": f"msg-{len(self.published)}"}

    def subscribe(self, **kwargs: Any) -> dict[str, str]:
        self.subscriptions.append(kwargs)
        return {"SubscriptionArn": "PendingConfirmation"}


class FakeBedrock:
    """``converse`` either returns ``text`` or raises ``error``."""

    def __init__(self, text: str | None = None, error: Exception | None = None) -> None:
        self.text = text
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def converse(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return {"output": {"message": {"content": [{"text": self.text or ""}]}}}


class RecordingPlanner:
    """Stand-in for ``invoke_planner``: records payloads instead of invoking."""

    def __init__(self, *, fail: bool = False) -> None:
        self.payloads: list[dict[str, Any]] = []
        self.fail = fail

    def __call__(self, payloads: Any) -> int:
        batch = list(payloads)
        if self.fail:
            raise RuntimeError("planner unavailable")
        self.payloads.extend(batch)
        return len(batch)
